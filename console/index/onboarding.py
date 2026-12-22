"""§9.8 onboarding cost (console-policy.md §2.6, §9.8). Target 0.

For every component that entered the registry in the trailing N days, the
number of edits to the console that were required to make it appear.

**Unknown until the rows declare when they were onboarded.** No registry row
says when its component was onboarded, and git history does not record it
either: dating a row by when its file was added misreads renames, copies,
symlinks, moved folders and gathered files, and the deployed registry is a
published copy with no history at all. So §9.8 publishes unknown with one
fixed reason rather than a date the producer never declared. The follow-up is
a declared onboarding date in the shared component schema.

The registry reads are already passed in, so that the declared-date version
measures over exactly the rows the index served: a failed read is unknown
for its own reason, never a figure over the folders that survived.
"""
from __future__ import annotations

import dataclasses
from collections.abc import Sequence

from ..model.envelope import AdapterResult, AdapterStatus

#: The one reason §9.8 is unknown while no row declares its onboarding date.
UNDECLARED_REASON = "registry rows declare no onboarding date"


@dataclasses.dataclass(frozen=True)
class RegistryRead:
    """One `yaml-directory` source's read this pass, as `build_index` made it.

    §9.8 measures over exactly these rows and this status. It never reads the
    folders again: a second read can see a different set and publish a figure
    over part of it.
    """

    name: str
    folders: tuple[str, ...]
    result: AdapterResult


def compute_onboarding_cost(reads: Sequence[RegistryRead]) -> dict[str, object]:
    """§9.8's published number: unknown, with the reason it is unknown."""
    if not reads:
        return {
            "count": None, "of": 0, "computable": False,
            "reason": "no yaml-directory registry is configured, so no "
                      "component can have entered one",
        }
    failed = [r.name for r in reads if r.result.status is not AdapterStatus.OK]
    if failed:
        return {
            "count": None, "of": 0, "computable": False,
            "reason": (
                f"registry source(s) {', '.join(failed)} failed this pass; "
                "§9.8 is not measured over part of the registry"
            ),
        }
    return {"count": None, "of": 0, "computable": False, "reason": UNDECLARED_REASON}
