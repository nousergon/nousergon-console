"""Print what the console's saved index holds, largest first.

Run on the box by deploy-on-merge.sh against the warm-start pickle
(alpha-engine-config-I15010): the console's working set is mostly this index,
so naming its biggest sources and attributes is what tells us what to cut.
Read-only. Sizes are pickled bytes, a stable proxy for resident size.
"""

from __future__ import annotations

import collections
import pickle
import sys
from typing import cast

from .index.graph import Index
from .model.entity import Entity


def _size(obj: object) -> int:
    try:
        return len(pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL))
    except Exception:  # noqa: BLE001 - a report line, never a failure
        return -1


def report(index: Index) -> list[str]:
    """The report lines for one index object."""
    fields: dict[str, object] = dict(vars(index))
    attrs = sorted(((name, _size(value)) for name, value in fields.items()),
                   key=lambda kv: kv[1], reverse=True)
    lines = ["attrs: " + " ".join(f"{n}={s}" for n, s in attrs[:8])]
    entities = cast("dict[str, Entity]", fields.get("_entities") or {})
    claims = cast("dict[str, list[object]]", fields.get("_claims") or {})
    lines.append(f"entities={len(entities)} claim_lists={len(claims)} "
                 f"claims={sum(len(c) for c in claims.values())}")
    lines.append("sizes: serialized-size proxy (pickled bytes), not resident bytes")

    by_source: dict[str, list[Entity]] = collections.defaultdict(list)
    for ent in entities.values():
        by_source[ent.provenance.source].append(ent)
    claims_by_source: dict[str, list[object]] = collections.defaultdict(list)
    by_adapter: dict[str, list[object]] = collections.defaultdict(list)
    by_adapter_entities: dict[str, list[Entity]] = collections.defaultdict(list)
    for claim_list in claims.values():
        for claim in claim_list:
            name = str(getattr(claim, "adapter", "?"))
            ent = getattr(claim, "entity", None)
            if isinstance(ent, Entity):
                by_adapter[name].append(claim)
                by_adapter_entities[name].append(ent)
                claims_by_source[ent.provenance.source].append(claim)

    # Distinct provenance object counts per source (shared objects have same id()).
    prov_ids_by_source: dict[str, set[int]] = collections.defaultdict(set)
    for ent in entities.values():
        prov_ids_by_source[ent.provenance.source].add(id(ent.provenance))

    source_rows: list[tuple[str, int, int, int, int, int]] = []
    for src in set(by_source) | set(claims_by_source):
        src_entities = by_source[src]
        src_claims = claims_by_source[src]
        distinct_prov = len(prov_ids_by_source[src])
        source_rows.append((src, len(src_entities), _size(src_entities),
                            len(src_claims), _size(src_claims), distinct_prov))
    source_rows.sort(key=lambda r: r[2] + r[4], reverse=True)
    lines.append("source rows: entity-size entity-count claim-size claim-count"
                 " distinct-provenance source")
    for src, ent_count, ent_size, claim_count, claim_size, distinct_prov in source_rows[:15]:
        lines.append(f"  {ent_size:>10} B {ent_count:>6} entities "
                     f"{claim_size:>10} B {claim_count:>6} claims "
                     f"{distinct_prov:>6} distinct-prov  {src}")

    adapter_rows: list[tuple[str, int, int, int, int]] = []
    for adapter in by_adapter:
        adapter_claims = by_adapter[adapter]
        adapter_entities = by_adapter_entities[adapter]
        adapter_rows.append((adapter, len(adapter_claims), _size(adapter_claims),
                             len(adapter_entities), _size(adapter_entities)))
    adapter_rows.sort(key=lambda r: r[2] + r[4], reverse=True)
    for adapter, claim_count, claim_size, ent_count, ent_size in adapter_rows[:25]:
        lines.append(f"  adapter {claim_size:>10} B {claim_count:>6} claims "
                     f"{ent_size:>10} B {ent_count:>6} entities  {adapter}")
    return lines


def main(path: str) -> int:
    with open(path, "rb") as fh:
        saved = cast("dict[str, object] | Index", pickle.load(fh))
    index = cast("Index", saved["index"]) if isinstance(saved, dict) else saved
    for line in report(index):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
