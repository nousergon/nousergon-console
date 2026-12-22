"""Build-time namespace uniqueness (§3.6).

**This is not the same check as `merge.NamespaceCollision`, and the difference
is the whole point of the module.**

`merge.py` resolves what happens when several *sources* describe one identifier
at refresh time: normally a merge, and — on a `kind` disagreement — a raise,
because no precedence rule can honestly resolve "two things, one name". That
behaviour is correct and this module does not touch it.

What it cannot do is see a collision *before* it is served. Two registry rows
declaring the same `component_id` with the same kind merge silently, so the
second row shadows the first: its owner, its authority tier and its declared
lifecycle quietly lose, and nothing anywhere says so. §3.6 forbids exactly that
— *"slug uniqueness asserted at build time, with a collision failing the build
rather than shadowing"*.

The split that makes this checkable:

- The **declared** namespace — registry rows, their descriptors, the generated
  page slug for each registry — is knowable from committed files alone. An
  identifier appearing twice there is an authoring mistake, always, and can be
  caught on the pull request that introduces it.
- The **observed** namespace is not knowable in advance, which is why the
  runtime path stays as it is.

So this module reads declaration sources off disk and returns collisions. It
runs in CI (`python -m console check-namespace`) and in the test suite; it is
deliberately NOT wired into `build_index`, because a serving index that refuses
to build over a shadowed row would convert an authoring mistake into an outage
— the failure mode `merge.py`'s own docstring was written against.

`alpha-engine-config-I5880` is the same clause's other half, on the incumbent
dashboard's 74 numeric-prefixed view slugs. Different repo, different fix.
"""
from __future__ import annotations

import dataclasses
from typing import Any

from ..adapters import yaml_directory
from ..config import (construct, registry_blocks, registry_errors, registry_folder_collisions,
                      yaml_directory_sources)
from ..model.envelope import AdapterStatus
from ..refusal import describe as describe_refusal


@dataclasses.dataclass(frozen=True)
class Collision:
    """One identifier declared more than once, with every place it came from."""

    identifier: str
    scope: str
    sources: tuple[str, ...]

    def render(self) -> str:
        return "{} {!r} declared {} times: {}".format(
            self.scope, self.identifier, len(self.sources), ", ".join(self.sources)
        )


@dataclasses.dataclass(frozen=True)
class RegistryProblem:
    """One line from the shared component-registry loader, which refused the
    configured registry folders read together (an id or alias declared twice,
    a stray file, an unreadable row). The line names files, never values."""

    line: str
    scope: str = "component"

    def render(self) -> str:
        return f"{self.scope}: {self.line}"


class DeclaredNamespaceCollision(Exception):
    """Raised by `assert_unique`. Carries every collision, not just the first —
    a build error that reports one of four duplicates gets fixed four times."""

    def __init__(self, collisions: list[RegistryProblem]) -> None:
        self.collisions = collisions
        super().__init__(
            "declared namespace is not unique (console-policy.md §3.6):\n  "
            + "\n  ".join(c.render() for c in collisions)
        )


def unreadable(config: dict[str, Any]) -> list[str]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Every row or document of a registry other than `yaml-directory` this
    check could not read, naming the file. A `yaml-directory` registry's read
    problems are `check`'s own findings, so they are not reported twice."""
    return [error for reg in registry_blocks(config) if reg.get("path")
            and reg.get("adapter") != "yaml-directory"
            for error in registry_errors(str(reg.get("adapter")), str(reg["path"]))]


def check(config: dict[str, Any]) -> list[RegistryProblem]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Every declared-namespace collision this configuration would serve.

    Read off the build's own construction (`config.construct`), so the check
    sees exactly the sources the index builds:

    - `config` — a configuration the build refuses outright, such as two
      sources under one name (`config.repeated_names`, the one home for that
      rule): their generated pages and index rows would share one slot.
    - `registry folder` — one folder declared by two `yaml-directory` sources
      (or twice in one). Each source would load it alone and pass, and the
      index would serve every row twice.
    - `component` — one id or alias declared twice across ALL `yaml-directory`
      sources, not per directory: two registries each declaring one component
      is the case that shadows hardest. The rule is the shared loader's
      (`nousergon_lib.component_registry.load`), read through the adapter over
      every folder at once, so this check and the served read cannot
      disagree. Every line the read is refused with is reported, a stray or
      unreadable file included.
    """
    try:
        plan = construct(config)
    except Exception as exc:  # noqa: BLE001 - whatever construction raises, the build raises
        return [RegistryProblem(describe_refusal(exc), scope="config")]
    found = [RegistryProblem(line, scope="registry folder")
             for line in registry_folder_collisions(plan)]
    paths = [f for source in yaml_directory_sources(plan) for f in yaml_directory.folders(source.cfg)]
    if paths:
        read = yaml_directory.fetch({"path": paths})
        if read.status is not AdapterStatus.OK:
            found.extend(RegistryProblem(line) for line in read.unavailable)
    return found


def assert_unique(config: dict[str, Any]) -> None:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Raise `DeclaredNamespaceCollision` if this configuration declares any
    identifier twice. The build-failing half of §3.6."""
    collisions = check(config)
    if collisions:
        raise DeclaredNamespaceCollision(collisions)
