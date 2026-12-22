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
from pathlib import Path
from typing import Any

from nousergon_lib.component_registry import RegistryError, load

from ..adapters import yaml_directory
from ..config import ADAPTERS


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

    def __init__(self, collisions: list[Collision | RegistryProblem]) -> None:
        self.collisions = collisions
        super().__init__(
            "declared namespace is not unique (console-policy.md §3.6):\n  "
            + "\n  ".join(c.render() for c in collisions)
        )


def _registry_entries(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Every configured registry, in `build_index`'s own order.

    Mirrors `config.build_index` rather than reimplementing it loosely: a check
    reading a different set of registries than the index does is a check that
    passes for the wrong reason.
    """
    entries = [config["registry"]] if config.get("registry") else []
    entries.extend(config.get("registries") or [])
    return entries


def check(config: dict[str, Any]) -> list[Collision | RegistryProblem]:
    """Every declared-namespace collision this configuration would serve.

    Two scopes, checked separately because they fail differently:

    - `component` — one id or alias declared twice across ALL configured
      `yaml-directory` registries, not per directory: two registries each
      declaring one component is the case that shadows hardest, since the
      losing row's whole declaration is invisible. The rule is the shared
      loader's (`nousergon_lib.component_registry.load`), run over every
      registry folder at once, so this check and the adapter cannot disagree.
      Every line the loader refuses the folders with is reported, a stray or
      unreadable file included: it is what the adapter would fail on.
    - `registry` — two registries configured under one name. Their generated
      index pages (§7) would share a slug, so one page renders and the other
      silently does not exist.
    """
    collisions: list[Collision | RegistryProblem] = []

    paths = list(dict.fromkeys(
        folder
        for reg in _registry_entries(config)
        if ADAPTERS.get(str(reg.get("adapter"))) is yaml_directory
        for folder in yaml_directory.folders(reg)
    ))
    if paths:
        try:
            _ = load(*(Path(folder) for folder in paths))
        except RegistryError as error:
            collisions.extend(RegistryProblem(line) for line in error.problems)

    names: dict[str, int] = {}
    for ordinal, reg in enumerate(_registry_entries(config), start=1):
        names[reg.get("name", f"registry-{ordinal}")] = names.get(
            reg.get("name", f"registry-{ordinal}"), 0
        ) + 1
    for name, count in sorted(names.items()):
        if count > 1:
            collisions.append(
                Collision(identifier=name, scope="registry",
                          sources=tuple([name] * count))
            )

    return collisions


def assert_unique(config: dict[str, Any]) -> None:
    """Raise `DeclaredNamespaceCollision` if this configuration declares any
    identifier twice. The build-failing half of §3.6."""
    collisions = check(config)
    if collisions:
        raise DeclaredNamespaceCollision(collisions)
