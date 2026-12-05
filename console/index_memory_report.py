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
from .index.merge import Claim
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
    claims = cast("dict[str, list[Claim]]", fields.get("_claims") or {})
    lines.append(f"entities={len(entities)} claim_lists={len(claims)} "
                 f"claims={sum(len(c) for c in claims.values())}")
    by_source: dict[str, list[Entity]] = collections.defaultdict(list)
    for ent in entities.values():
        by_source[ent.provenance.source].append(ent)
    rows = sorted(((src, len(ents), _size(ents)) for src, ents in by_source.items()),
                  key=lambda r: r[2], reverse=True)
    for src, count, size in rows[:15]:
        lines.append(f"  {size:>10} B {count:>6} entities  {src}")
    claims_by_source: dict[str, list[Claim]] = collections.defaultdict(list)
    for claim_list in claims.values():
        for claim in claim_list:
            claims_by_source[claim.entity.provenance.source].append(claim)
    for src in sorted(set(by_source) | set(claims_by_source)):
        ents = by_source.get(src, [])
        source_claims = claims_by_source.get(src, [])
        provenances = {id(ent.provenance) for ent in ents}
        provenances.update(id(claim.entity.provenance) for claim in source_claims)
        lines.append(f"  source {src}: entities={len(ents)} entity_bytes={_size(ents)} "
                     f"claims={len(source_claims)} claim_bytes={_size(source_claims)} "
                     f"provenance_objects={len(provenances)}")
    by_adapter: dict[str, list[Entity]] = collections.defaultdict(list)
    for claim_list in claims.values():
        for claim in claim_list:
            name = str(getattr(claim, "adapter", "?"))
            ent = getattr(claim, "entity", None)
            if isinstance(ent, Entity):
                by_adapter[name].append(ent)
    adapters = sorted(((n, len(e), _size(e)) for n, e in by_adapter.items()),
                      key=lambda r: r[2], reverse=True)
    for adapter, count, size in adapters[:25]:
        lines.append(f"  adapter {size:>10} B {count:>6} entities  {adapter}")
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
