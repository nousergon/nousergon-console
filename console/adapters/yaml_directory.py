"""yaml-directory adapter — the registry adapter.

Reads a component registry — one or more folders of one-YAML-file-per-
component (the fleet's observability registry shape) — and emits one Component
entity per row. This is the denominator adapter (`console-policy.md` §2.4): the
set it returns is what the console reports completeness *against*, and the
difference between it and what the telemetry adapters can see is the
transparency-gap count.

The folders are read by `nousergon_lib.component_registry.load`, the one
loader every reader of a component registry shares. It owns the rules about
what a registry folder may hold: only `.yaml`/`.yml` files, each a mapping with
a `component_id`, and no id or alias declared twice across all the folders.
This module only maps the rows it returns onto the console's records. When the
loader refuses the folders, this source is FAILED and its `unavailable` lists
the loader's problems, one line each; no row is served from it, because a
reader holding part of a registry takes the missing components for undeclared.

Config (matches `config.example.yaml`'s `registry:` block):

    path:  one folder, or a list of folders read together as one registry
           (for example a fleet-wide registry beside a product's own). Give
           every folder of the registry here, so that a component declared in
           two of them is refused rather than silently merged.

Rows use the loader's field names: `component_id`, and `alias_ids` for a list
of alias ids. An alias is the same substrate process publishing under a second
name — not a second component (`observability-policy.md` §2.2) — so each alias
mints its own DECLARATION claim carrying the parent row's facets/lifecycle/
cadence plus `detail.alias_of: <component_id>`, and an `alias-of` edge back to
the parent. Without this, an alias the substrate emits under has no
declaration at all and its observation claim merges as UNREGISTERED.

Binding keys such as `metrics` (§2.6) are console fields that the loader's
schema does not have; they pass through the loader untouched and are parsed
here into descriptors.
"""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from collections.abc import Mapping

from nousergon_lib.component_registry import RegistryError, load

from .. import calendar_cadence
from ..model.entity import Edge, Entity, Provenance
from ..index.build import now_iso
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass
from ..model.descriptor import Descriptor, parse as parse_descriptor
from ..model.kinds import DECLARED_LIFECYCLE_STATES, Kind, State
from ..trading_calendar import TradingDayChecker

#: A registry directory is a DECLARATION (§2.5): it says what EXISTS and what
#: its declared lifecycle, owner and authority tier are. It does not say how
#: anything is doing — that is an observation's job, and _state_rank encodes it.
CLAIM_CLASS = ClaimClass.DECLARATION

#: Config keys naming the registry this adapter reads, as paths into its
#: config; `load_config` resolves a relative one against the config's own
#: directory (`config.resolve_local_paths`), and `config check` reads it as
#: this adapter does (`registry_errors`).
REGISTRY_PATHS: tuple[tuple[str, ...], ...] = (("path",),)
#: `path` may be a list of folders, read together as one registry.
PATH_LISTS = True

name = "registry"
produces = ("component",)

#: Config keys this adapter read before the shared loader fixed the field
#: names. `config.validate_config` refuses them; `fetch` ignores them.
RETIRED_KEYS = ("id_field", "alias_field")


def registry_errors(path: str | list[str]) -> list[str]:
    """Why the registry at `path` cannot be read, by the read `fetch` makes
    (the shared loader over all its folders at once); `config check` calls it
    (`config.registry_errors`). A folder that does not exist is left out: a
    missing source is the serving build's FAILED source, a runtime fact."""
    present = [Path(f) for f in folders({"path": path}) if os.path.exists(f)]
    if not present:
        return []
    try:
        _ = load(*present)
    except RegistryError as error:
        return list(error.problems)
    return []


def folders(config: Mapping[str, object]) -> list[str]:
    """The registry folders one source declares: `path`, a string or a list."""
    raw = config.get("path")
    if isinstance(raw, list):
        return [str(item) for item in cast(list[object], raw) if item]
    return [str(raw)] if raw else []


def fetch(
    config: dict[str, Any],
    now: datetime | None = None,
    trading_day_checker: TradingDayChecker | None = None,
) -> AdapterResult:
    paths = folders(config)
    try:
        rows = load(*(Path(folder) for folder in paths))
    except RegistryError as error:
        # The whole source fails, with the loader's own lines: no partial rows
        # (§2.3). A missing or empty folder is one of those lines too.
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=config.get("_name", name),
            status=AdapterStatus.FAILED,
            unavailable=tuple(error.problems),
        )
    entities: list[Entity] = []
    # Descriptors are handed back on the result so the resolver can walk their
    # bindings (§2.6). They are NOT read here: §2.3 says an adapter reads one
    # source and nothing else knows that source at all, and an adapter that
    # followed its own rows' bindings would become a reader of every source in
    # the fleet.
    descriptors: list[Descriptor] = []
    alias_edges: list[Edge] = []
    known = config.get("known_drivers")
    for cid, (row, path) in sorted(rows.items()):
        # The file the loader read this row from — carried, never rebuilt from
        # the id: a gathered row may be named `<repo>__<id>.yaml`.
        source = str(path)
        state = _state_from_row(row)
        detail = _detail(row, now=now, trading_day_checker=trading_day_checker)
        provenance = Provenance(source=source, as_of=_as_of(row), evidence=f"file://{source}")
        entities.append(
            Entity(
                kind=Kind.COMPONENT, id=cid, state=state, provenance=provenance,
                facets=_facets(row), detail=detail,
            )
        )
        descriptors.append(
            parse_descriptor(row, cid, source_file=source, known_drivers=known)
        )
        for alias_id in _aliases(row):
            entities.append(
                Entity(
                    kind=Kind.COMPONENT, id=alias_id, state=state,
                    provenance=provenance, facets=_facets(row),
                    detail={**detail, "alias_of": cid},
                )
            )
            alias_edges.append(Edge(source=alias_id, rel="alias-of", target=cid))
    return AdapterResult(
        claim_class=CLAIM_CLASS,
        fetched_at=now_iso(),
        name=config.get("_name", name),
        status=AdapterStatus.OK,
        entities=tuple(entities),
        edges=tuple(_lineage_edges(descriptors)) + tuple(alias_edges),
        descriptors=tuple(descriptors),
    )


def _aliases(row: dict[str, Any]) -> list[str]:
    """The row's declared `alias_ids`, as strings, in file order.

    A scalar is accepted alongside a list, as the loader accepts it, but never
    expands a string into its characters, and a blank or absent field yields
    no aliases.
    """
    raw = row.get("alias_ids")
    if not raw:
        return []
    if isinstance(raw, (str, bytes)):
        raw = [raw]
    return [str(a) for a in raw if a]


def _lineage_edges(descriptors: list[Descriptor]) -> list[Edge]:
    """`produces` / `consumes` a descriptor declared (§6).

    Lineage is not a binding — nothing is read to satisfy it. It is the
    component stating its own edges, and `consumes` is the direction that
    exists nowhere unless somebody states it: the forward edge is a property of
    the producer and is usually written down, while "who breaks if this is
    stale" is not.
    """
    edges: list[Edge] = []
    for d in descriptors:
        for key in d.produces:
            edges.append(Edge(source=d.component_id, rel="produces", target=key))
        for key in d.consumes:
            edges.append(Edge(source=key, rel="consumed-by", target=d.component_id))
    return edges


def _detail(
    row: dict[str, Any],
    *,
    now: datetime | None = None,
    trading_day_checker: TradingDayChecker | None = None,
) -> dict[str, Any]:
    """What the declaration supplies beyond identity and lifecycle.

    `cadence_minutes` is here because §2.5's table names **cadence** as a thing
    a DECLARATION supplies and an observation does not — a substrate counter
    can say when something last ran, never when it was supposed to. Carrying it
    on the entity is what lets `index/cadence_state.py` separate `DISABLED`
    from `MISSED` at the merge, and what gives §9.6 a row it can audit at all:
    before this, `staleness_honesty`'s denominator could only ever contain
    entities from sources that happened to carry their own cadence, so a
    registry row's declared expectation was written down and never read.

    Absent, blank or non-positive values are omitted rather than passed
    through as `None`/`0` — a key present with an unusable value reads as
    declared and is not (§2.2's blank-required-field rule, one level down).
    """
    detail: dict[str, Any] = {
        "produces": list(row.get("produces") or []),
        "consumes": list(row.get("consumes") or []),
    }
    cadence = row.get("cadence_minutes")
    try:
        minutes = float(cadence)
    except (TypeError, ValueError):
        minutes = 0.0
    if minutes > 0:
        detail["cadence_minutes"] = minutes
    # A component row may declare its cadence as a calendar SYMBOL instead of
    # a literal minute count — the same grammar `declared-registry` already
    # accepts, read through the one shared translator
    # (`console/calendar_cadence.py`, alpha-engine-config-I7050/I7060). It is
    # the only honest declaration available to a component whose real trigger
    # is a trading-day pipeline stage: a flat 1440 on a `weekday_sf` Lambda
    # false-flags MISSED every weekend, so before this the row's only options
    # were a lie and silence — and silence is the transparency gap.
    # A literal `cadence_minutes` above wins its own field and is never
    # overridden; an untranslatable symbol adds nothing at all.
    calendar_cadence.apply_declared_cadence(
        detail, row, now=now, trading_day_checker=trading_day_checker,
    )
    # `cadence: event_driven` translates to no `cadence_minutes` at all
    # (calendar_cadence.py: "unauditable, never assume fresh") — correct for
    # staleness_honesty, but it left `index/event_trigger.py` with nothing to
    # read: a row genuinely declaring itself event-driven and an ordinary
    # in-service row with no cadence at all were indistinguishable in detail.
    # Carried through here, curated rather than passed verbatim (unlike
    # `declared-registry`'s generic `_detail`, alpha-engine-config-I7116),
    # alongside the trigger anchor — the id of the separately-observed entity
    # whose own state stands in for "the wiring that would fire this
    # component still exists". No anchor declared is a row that stays
    # UNREPORTED exactly as it did before this state existed (§8.3: ARMED is
    # never granted from the bare declaration).
    raw_cadence = row.get("cadence")
    if isinstance(raw_cadence, str) and raw_cadence.strip().lower() == calendar_cadence.EVENT_DRIVEN:
        detail["cadence"] = calendar_cadence.EVENT_DRIVEN
        anchor = row.get("event_trigger_anchor")
        if isinstance(anchor, str) and anchor.strip():
            detail["event_trigger_anchor"] = anchor.strip()
    # `duty_anchor` (alpha-engine-config-I12940): the component whose own
    # heartbeat proves this row's substrate is powered and on duty. Carried
    # verbatim; `index/duty_window.py` is the only reader, and it can only
    # ever move a MISSED row to OFF_DUTY when that anchor is itself MISSED.
    duty_anchor = row.get("duty_anchor")
    if isinstance(duty_anchor, str) and duty_anchor.strip():
        detail["duty_anchor"] = duty_anchor.strip()
    return detail


def _facets(row: dict[str, Any]) -> dict[str, str]:
    """Map registry identity fields onto §2.2 facets, where present."""
    out: dict[str, str] = {}
    for field_name, facet in (
        ("owner", "owner"),
        ("substrate", "substrate"),
        ("owning_repo", "repo"),
        ("lifecycle", "lifecycle"),
        ("authority_tier", "authority_tier"),
        ("pipeline", "pipeline"),
    ):
        val = row.get(field_name)
        if isinstance(val, str) and val and val != "unknown":
            out[facet] = val
    return out


def _as_of(row: dict[str, Any]) -> str | None:
    """A registry file has no freshness stamp of its own; declare the absence
    (§2.3) rather than inventing one. The mtime is a file property, not the
    fact's as-of, so we return None and let the renderer mark it unverifiable."""
    return None


def _state_from_row(row: dict[str, Any]) -> State:
    """A registry row is a DECLARATION claim (§2.5), never an observation.

    Two halves, and observability-policy.md §8.3 fixes both:

    - A declared `lifecycle` of disabled/deprecated/retired maps to the
      matching state and NOTHING else may produce those three — "declared in
      the registry, never inferred". This is the `DISABLED` vs `MISSED` pair:
      a decision and a defect are indistinguishable from telemetry alone, so
      only the declaration can tell them apart.
    - An in-service row with no observation is `UNREPORTED` — "registered, in
      service, emitting nothing", which is the transparency-gap count itself.
      It is emphatically NOT `ABSENT` (the registry expects it and the
      substrate lacks it — a different finding, produced by the reconciler),
      and never a fall-through: a declaration claim losing to an observation
      claim at merge (§2.5) is how a row becomes HEALTHY.
    """
    lifecycle = str(row.get("lifecycle") or "in-service").strip().lower()
    declared = DECLARED_LIFECYCLE_STATES.get(lifecycle)
    if declared is not None:
        return declared
    return State.UNREPORTED
