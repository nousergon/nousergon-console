"""§9.8 onboarding cost (console-policy.md §2.6, §9.8). Target 0.

For every component that entered the registry in the trailing N days, the
number of edits to `console/` and to the console's configuration shape
(`config.example.yaml`) that were required to make it appear. This is §2.6's
"onboarding a component is writing one file" test, run as a standing number
rather than asserted once at review time.

**Mirrors the discover-then-compare SHAPE of
`nous-ergon-ops/scripts/authority_surface.py`** (per the issue's own gotcha):
discover the population from an artifact that already carries the fact
(here, git history of the registry directory) rather than a hand-maintained
list, then compare against what changed. It does NOT mirror that script's
harness — `authority_surface.py` clones the whole fleet and is time-dependent,
which is exactly the shape to avoid copying; this needs only the one repo's
own git log.

**Uncomputable, honestly, when there is nothing to discover from**: no git
history for the registry path (not a repo, or the path was never committed),
or no registry configured at all. The real fleet registry does not exist yet
(alpha-engine-config-I6115) — this module works against whatever registry
config.py hands it, fixture included, and says so when it cannot.

**Known edge case, measured against this repo's own example registry**: a
row added in the SAME commit that scaffolded the console package itself (this
repo's genesis commit, `c903602`) reports every file that bootstrapping
commit touched as its "onboarding cost" — correct as a same-commit measure,
uninformative as a signal, because nothing was onboarded onto an EXISTING
surface. This is a one-time artifact of a repo's first commit, not a defect
in the measure; it resolves itself once 90 days pass the genesis commit, and
does not recur for any component added afterward (§9.8's real target case).
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, cast

from ..model.descriptor import Descriptor
from ..model.envelope import AdapterResult, AdapterStatus


@dataclasses.dataclass(frozen=True)
class RegistryRead:
    """One `yaml-directory` source's read this pass, as `build_index` made it.

    §9.8 measures over exactly these rows and this status. It never reads the
    folders again: a second read can see a different set (a folder the
    adapter refused, skipped here) and publish a figure over part of it.
    """

    name: str
    folders: tuple[str, ...]
    result: AdapterResult

#: What counts as "an edit to the console" for this number (§2.6's test).
#: The registry directory itself is deliberately NOT in this list — adding a
#: registry row is the one required edit, not a cost being measured.
EDIT_PATHS: tuple[str, ...] = ("console", "config.example.yaml")

_GIT_TIMEOUT_SECONDS = 10


def _git(repo_root: str, args: list[str]) -> str | None:
    """Run one git command; None on any failure (no git, not a repo, …).

    An adapter declares what it cannot supply rather than raising (§2.3) —
    this is that rule applied to a git subprocess instead of an HTTP call.

    Every path is a literal (``GIT_LITERAL_PATHSPECS=1``): a registry file
    named ``a[b].yaml`` or ``_*.yaml`` is that file, never a pattern that
    matches others.
    """
    try:
        result = subprocess.run(
            ["git", *args], cwd=repo_root, capture_output=True, text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def _tracked_entry(top: str, source_file: str) -> str | None:
    """The loader's path as an entry of the repository at ``top``, or None.

    The path is taken exactly as the loader returned it and made relative to
    ``top`` lexically (``os.path.abspath`` and ``os.path.relpath`` follow no
    link). Resolving it would date a row enrolled through a tracked symlink by
    its target's older history. None — so §9.8 is unknown, never a date —
    when the path is outside ``top`` or git does not track it as that entry,
    including a path under a symlinked folder, which git refuses as "beyond a
    symbolic link". Also None when the path has a ``..`` segment: ``abspath``
    collapses ``<symlink>/..`` before the link would be followed, so the
    lexical entry could name a different file than the one the loader read.
    """
    if os.pardir in source_file.split(os.sep):
        return None
    entry = os.path.relpath(os.path.abspath(source_file), top)
    if entry == os.pardir or entry.startswith(os.pardir + os.sep):
        return None
    if _git(top, ["ls-files", "--error-unmatch", "--", entry]) is None:
        return None
    return entry


def discover_recent_additions_detail(
    repo_root: str,
    reads: Sequence[RegistryRead],
    since_days: int = 90,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """``discover_recent_additions`` plus the two census counts that decide
    whether an empty result is a finding or a fact.

    ``{"additions": …, "rows_seen": int, "rows_unfiled": int,
    "rows_with_history": int}``, or ``None`` when git history is unavailable
    at all. The rows are the reads' own (one per descriptor), each with the
    file the loader read it from (``Descriptor.source_file``); a row the read
    carries no file for is counted in ``rows_unfiled``.

    **Why the counts exist.** An empty ``additions`` has two indistinguishable
    causes, and only one of them is "nothing was onboarded recently". The
    other is that the registry rows are not in this repository's history at
    all — the fleet's own deployment is exactly that shape: the console runs
    from a checkout whose ``registry.d/`` is delivered out of band and is
    untracked (``git status --porcelain`` → ``?? registry.d/``), so all 291
    rows produce no ``git log`` line and §9.8 reported
    ``{computable: true, count: 0, of: 0}`` — an aggregate over an empty
    population rendered indistinguishably from the target being met. That is
    the shape `Index.broken_registries` already guards §9.1 and §9.6 against
    (`alpha-engine-config-I7126`); this is the same guard on §9.8.
    """
    if _git(repo_root, ["rev-parse", "--is-inside-work-tree"]) is None:
        return None
    # A shallow clone (`actions/checkout`'s default, and any `git clone
    # --depth`) truncates history at the fetch boundary: `git log`
    # on a file added before that boundary finds nothing and would silently
    # misattribute the addition to whatever commit happens to be the shallow
    # tip. Degrading honestly here is what makes `.github/workflows/test.yml`
    # needing `fetch-depth: 0` a real requirement rather than an optional
    # nicety — this repo's own CI runs this exact code against its own
    # history (config.example.yaml's registry) on every PR.
    shallow = _git(repo_root, ["rev-parse", "--is-shallow-repository"])
    if shallow is not None and shallow.strip() == "true":
        return None
    top = _git(repo_root, ["rev-parse", "--show-toplevel"])
    if top is None:
        return None
    top = top.strip()
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=since_days)
    additions: dict[str, dict[str, str]] = {}
    rows_seen = 0
    rows_with_history = 0
    rows_unfiled = 0
    for read in reads:
        descriptors = cast(tuple[Descriptor, ...], read.result.descriptors)
        for descriptor in descriptors:
            cid = descriptor.component_id
            rows_seen += 1
            if descriptor.source_file is None:
                rows_unfiled += 1
                continue
            entry = _tracked_entry(top, descriptor.source_file)
            if entry is None:
                continue  # not provably a tracked entry here — counted unknown
            # The entry's own add, with no rename or copy detection: with it,
            # git dates a new row by an older, similar file (`C083 keep.yaml
            # -> new.yaml`). A file moved with `git mv` is dated by the move.
            log = _git(top, [
                "log", "--no-renames", "--diff-filter=A", "--format=%H%x09%aI", "--", entry,
            ])
            lines = [l for l in (log or "").strip().splitlines() if l]
            if not lines:
                continue  # never committed — nothing to discover from
            rows_with_history += 1
            # `git log` is newest-first: the first add is the one that put
            # the current entry there (an earlier add was deleted since).
            commit, _, added_at = lines[0].partition("\t")
            try:
                ts = datetime.fromisoformat(added_at)
            except ValueError:
                continue
            if ts >= cutoff:
                additions[cid] = {"added_at": added_at, "commit": commit}
    return {
        "additions": additions,
        "rows_seen": rows_seen,
        "rows_unfiled": rows_unfiled,
        "rows_with_history": rows_with_history,
    }


def count_edits_in_commit(
    repo_root: str, commit: str, edit_paths: tuple[str, ...] = EDIT_PATHS
) -> int | None:
    """Files under ``edit_paths`` touched by the ONE commit that added the
    registry row (`discover_recent_additions`'s ``commit``).

    Deliberately scoped to that single commit rather than "anything touching
    `console/` since the addition date" — the naive open-ended version was
    measured against this repo's own history to over-count by two orders of
    magnitude, attributing unrelated LATER feature work (every subsequent PR)
    to a component that needed none of it. `console-policy.md` §9.8 asks what
    onboarding COST, not what happened afterward.

    This assumes an onboarding PR lands as one commit on the default branch —
    true for this fleet, which squash-merges (`pull-request-policy.md`). A
    genuine follow-up fix landed as a SEPARATE later commit is undercounted
    rather than a normal repo's ongoing development being overcounted — the
    safer direction when the target is 0 and the number is meant to catch a
    real cost, not manufacture false ones.
    """
    out = _git(repo_root, ["diff-tree", "--no-commit-id", "--name-only", "-r", commit])
    if out is None:
        return None
    changed = [line for line in out.strip().splitlines() if line]
    edit_dirs = tuple(p.rstrip("/") + "/" for p in edit_paths if not p.endswith((".py", ".yaml", ".yml")))
    edit_files = tuple(p for p in edit_paths if p.endswith((".py", ".yaml", ".yml")))
    count = 0
    for path in changed:
        if path in edit_files or any(path.startswith(d) for d in edit_dirs):
            count += 1
    return count


def compute_onboarding_cost(
    repo_root: str,
    reads: Sequence[RegistryRead],
    since_days: int = 90,
    now: datetime | None = None,
) -> dict[str, Any]:
    """§9.8's published number.

    ``computable: False`` (never the reserved N/A-NOT-IMPL token — that is
    §11's carve-out and this number is not exempt from needing a reason) in
    each of the three ways there is nothing to discover from: no git history
    at repo_root at all, no registry rows under the configured path(s), and
    rows present but none of them git-tracked. The third is the one the
    fleet's own deployment hits, and it previously fell through to
    ``{count: 0, of: 0, computable: true}`` — §5.3's forbidden aggregate over
    an empty population, reading exactly like the target being met.
    """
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
    detail = discover_recent_additions_detail(repo_root, reads, since_days, now)
    if detail is None:
        return {
            "count": None, "of": 0, "computable": False,
            "reason": (
                "no git history available for the configured registry "
                "path(s) — §9.8 needs registry-row addition dates, which "
                "only a git-tracked registry can supply"
            ),
        }
    if detail["rows_unfiled"]:
        return {
            "count": None, "of": 0, "computable": False,
            "reason": (
                f"{detail['rows_unfiled']} of {detail['rows_seen']} registry "
                "row(s) came with no source file from the registry read, so "
                "their addition date cannot be found"
            ),
        }
    untracked = detail["rows_seen"] - detail["rows_with_history"]
    if untracked:
        # Any row without history makes the number unknown, not just "none":
        # a figure over the tracked rows alone would read as the whole
        # registry. The box's published copy is untracked, so it lands here.
        folders = sorted(f for r in reads for f in r.folders)
        return {
            "count": None, "of": 0, "computable": False,
            "reason": (
                f"{untracked} of {detail['rows_seen']} registry row(s) read "
                f"under {folders!r} have no git history at {repo_root!r}, "
                "where the console reads them (untracked, outside the "
                "repository, or behind a symlinked folder) — so their addition date is "
                "unknown and §9.8 would measure part of the registry. Point "
                "`repo_root` at the repository the registry is committed to, "
                "or accept the number as uncomputable here"
            ),
        }
    additions = detail["additions"]
    components = []
    total_edits = 0
    for cid, info in sorted(additions.items()):
        edits = count_edits_in_commit(repo_root, info["commit"])
        edits = edits or 0
        total_edits += edits
        components.append({
            "component_id": cid, "added_at": info["added_at"],
            "commit": info["commit"], "edits": edits,
        })
    return {
        "count": total_edits, "of": len(components), "computable": True,
        "since_days": since_days, "components": components,
    }
