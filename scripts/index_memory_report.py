"""Print what the console's saved index holds, largest first.

Run on the box by deploy-on-merge.sh against the warm-start pickle
(alpha-engine-config-I15010): the console's working set is mostly this index,
so naming its biggest sources and attributes is what tells us what to cut.
Read-only. Sizes are pickled bytes, a stable proxy for resident size.
"""
from __future__ import annotations

import collections
import os
import pickle
import sys

# The pickle names console classes; import them from this checkout.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _size(obj: object) -> int:
    try:
        return len(pickle.dumps(obj, protocol=pickle.HIGHEST_PROTOCOL))
    except Exception:  # noqa: BLE001 - a report line, never a failure
        return -1


def main(path: str) -> int:
    with open(path, "rb") as fh:
        saved = pickle.load(fh)
    index = saved["index"] if isinstance(saved, dict) else saved
    attrs = sorted(((name, _size(value)) for name, value in vars(index).items()),
                   key=lambda kv: kv[1], reverse=True)
    print("attrs: " + " ".join(f"{n}={s}" for n, s in attrs[:8]))
    entities = getattr(index, "_entities", {})
    claims = getattr(index, "_claims", {})
    print(f"entities={len(entities)} claim_lists={len(claims)} "
          f"claims={sum(len(c) for c in claims.values())}")
    by_source: dict[str, list[object]] = collections.defaultdict(list)
    for ent in entities.values():
        by_source[getattr(ent.provenance, "source", "?")].append(ent)
    rows = sorted(((src, len(ents), _size(ents)) for src, ents in by_source.items()),
                  key=lambda r: r[2], reverse=True)
    for src, count, size in rows[:15]:
        print(f"  {size:>10} B {count:>6} entities  {src}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
