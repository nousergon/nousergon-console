"""yaml-directory adapter — the registry adapter.

Reads a directory of one-YAML-file-per-component (the fleet's observability
registry shape) and emits one Component entity per file. This is the
denominator adapter (`console-policy.md` §2.4): the set it returns is what the
console reports completeness *against*, and the difference between it and what
the telemetry adapters can see is the transparency-gap count.

It is generic — it knows "a directory of YAML files with a configurable id
field", nothing about any fleet's registry schema. Every literal (the path,
the id field) comes from configuration (§2.3).

Config (matches `config.example.yaml`'s `registry:` block):

    path:        directory of .yaml/.yml files, one per component
    id_field:    the key in each file holding the component id (e.g. component_id)
    alias_field: the key holding a list of alias ids for the row (default
                 `alias_ids`). An alias is the same substrate process
                 publishing under a second name — not a second component
                 (`observability-policy.md` §2.2, alpha-engine-config-I7926) —
                 so each alias mints its own DECLARATION claim carrying the
                 parent row's facets/lifecycle/cadence plus
                 `detail.alias_of: <component_id>`, and an `alias-of` edge
                 back to the parent. Without this, an alias the substrate
                 emits under has no declaration at all and its observation
                 claim merges as UNREGISTERED (alpha-engine-config-I8779: five
                 live components, `nous-ergon-ops/governance/observability.d/`
                 rows already carry `alias_ids:` and the fleet reconciler
                 `scripts/observability_registry.py` already honours it — only
                 this console adapter did not).
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any, cast

from .. import calendar_cadence, registry_document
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

#: Config keys naming a registry this adapter reads (`registry_document`), as
#: paths into its config; `load_config` resolves a relative one against the
#: config's own directory (`config.resolve_local_paths`), and `config check`
#: reads it as this adapter does.
REGISTRY_PATHS: tuple[tuple[str, ...], ...] = (("path",),)
#: Why a registry at one of `REGISTRY_PATHS` cannot be read, by the reader
#: `fetch` uses; `config check` calls it (`config.registry_errors`).
registry_errors = registry_document.row_directory_errors

name = "registry"
produces = ("component",)


def fetch(
    config: dict[str, Any],
    now: datetime | None = None,
    trading_day_checker: TradingDayChecker | None = None,
) -> AdapterResult:
    path = config.get("path")
    id_field = config.get("id_field", "component_id")
    alias_field = config.get("alias_field", "alias_ids")
    if not path or not os.path.isdir(path):
        # A missing registry is a FAILED adapter state, not an empty surface
        # and not an exception (§2.3). With no rows we cannot even name the
        # known components, so the entity list is empty and the status carries
        # the finding.
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=config.get("_name", name),
            status=AdapterStatus.FAILED,
            unavailable=("all",),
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
    # A row that cannot be read fails THIS source, naming the file; the rows
    # that read still render (as UNREPORTED, the FAILED-source rule), and the
    # rest of the build goes on (§2.3). It used to raise out of the whole build.
    rows, unreadable = registry_document.read_rows(path)
    for fname, raw_row in rows:
        fpath = os.path.join(path, fname)
        row = cast("dict[str, Any]", raw_row)  # pyright: ignore[reportExplicitAny] - raw YAML
        cid = row.get(id_field)
        if not cid:
            # A file with no id is a discovery problem, not a component — skip
            # loudly by surfacing it as an UNREGISTERED entity keyed by file.
            cid = f"__unregistered__/{fname}"
            state = State.UNREGISTERED
        else:
            state = _state_from_row(row)
        entities.append(
            Entity(
                kind=Kind.COMPONENT,
                id=str(cid),
                state=state,
                provenance=Provenance(
                    source=fpath,
                    as_of=_as_of(row),
                    evidence=f"file://{fpath}",
                ),
                facets=_facets(row),
                detail=_detail(
                    row, fname, now=now, trading_day_checker=trading_day_checker,
                ),
            )
        )
        if row.get(id_field):
            descriptors.append(
                parse_descriptor(row, str(cid), source_file=fpath,
                                 known_drivers=known)
            )
            for alias_id in _aliases(row, alias_field):
                entities.append(
                    Entity(
                        kind=Kind.COMPONENT,
                        id=alias_id,
                        state=state,
                        provenance=Provenance(
                            source=fpath,
                            as_of=_as_of(row),
                            evidence=f"file://{fpath}",
                        ),
                        facets=_facets(row),
                        detail={
                            **_detail(
                                row, fname, now=now,
                                trading_day_checker=trading_day_checker,
                            ),
                            "alias_of": str(cid),
                        },
                    )
                )
                alias_edges.append(
                    Edge(source=alias_id, rel="alias-of", target=str(cid))
                )
    return AdapterResult(
        claim_class=CLAIM_CLASS,
        fetched_at=now_iso(),
        name=config.get("_name", name),
        status=AdapterStatus.FAILED if unreadable else AdapterStatus.OK,
        unavailable=tuple(unreadable),
        entities=tuple(entities),
        edges=tuple(_lineage_edges(descriptors)) + tuple(alias_edges),
        descriptors=tuple(descriptors),
    )


def _aliases(row: dict[str, Any], alias_field: str) -> list[str]:
    """The row's declared alias ids, as strings, in file order.

    A scalar under `alias_field` is accepted alongside a list — the same
    tolerance the fleet's own `observability_registry.py` reconciler applies
    — but never expands a string into its characters, and a blank or absent
    field yields no aliases rather than raising (§2.3: a row missing this
    field simply declares none).
    """
    raw = row.get(alias_field)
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
    fname: str,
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
        "registry_file": fname,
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
