"""The entity index — one typed graph over every adapter's projection.

The index is the only place cross-source relations form (`console-policy.md`
§2.3): adapters return entities and forward edges keyed by identifier, and the
index derives reverse edges so every relation is navigable from both ends
(§3.3). It is in-memory and rebuilt from the adapters on each pass — nothing
is persisted (§5.6); deriving rather than storing is what makes §5.6
structural instead of a promise.

Two obligations are enforced here, not left to renderers:

- **One namespace (§3.6).** An id collision across the ingested set is a build
  error — ``NamespaceCollision`` — never a silent shadow.
- **No silently-truncated surface.** An adapter that FAILED contributes its
  entities as UNREPORTED rows; they are present and marked, never dropped
  (§2.3, §5.5).
"""
from __future__ import annotations

import dataclasses
import time
from datetime import datetime
from typing import TYPE_CHECKING, Iterable

from ..model.entity import RELATIONS, Edge, Entity
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass
from ..model.kinds import COMPONENT_STATE_KINDS, REPORTED_STATE_DETAIL, Kind, State
from .build import AdapterFetch, BuildInfo
from .cadence_state import resolve_cadence_state
from .event_trigger import resolve_event_trigger_state
from .duty_window import resolve_duty_window_state
from .merge import Claim, NamespaceCollision, _declared_facets, is_namesake, merge

if TYPE_CHECKING:
    from ..model.descriptor import Descriptor
    from .baseline import Baseline, TrendPoint
    from .landing import LandingModel

__all__ = ["Index", "NamespaceCollision", "DECISION_QUEUE_LABELS"]

#: The Decision Queue's own labels (`decision-queue-policy.md` §2) — the
#: escalation terminal and the ready-for-ruling state. A Decision entity is any
#: ruling, gate, queued reserved matter or open ASK (`console-policy.md`
#: §2.1); most of them are ordinary open backlog rather than something
#: reserved for Brian, so "what is waiting on Brian" (§4.3) is this narrower
#: set, not every open Decision.
DECISION_QUEUE_LABELS: frozenset[str] = frozenset({"gate:decision", "triage:session"})


def _effective_as_of(ent: Entity) -> str | None:
    """The as-of that actually won this entity's merge (§5.1), not
    necessarily `ent.provenance.as_of` — a merged row names its winning
    claim per field in `field_sources` (`index/merge.py`), and `as_of` is
    exactly the field alias inheritance needs to carry across."""
    return ent.field_sources.get("as_of", ent.provenance).as_of


def _is_inherited_alias(ent: Entity) -> bool:
    """alpha-engine-config-I8973 — an alias with no report of its own,
    rendering the PARENT's state rather than its own silence. Excluded from
    `transparency_gap` and `staleness_honesty`'s populations: it is a
    pointer to an already-counted component, not a second silent one."""
    return bool(ent.detail.get("alias_of")) and ent.detail.get("alias_state") == "inherited"


class Index:
    """The derived entity graph. Build once per pass from AdapterResults.

    Claims are collected as they arrive and resolved in `finalize()` (§2.5), so
    the result never depends on adapter ordering — a surface that renders
    differently because two adapters raced is a surface nobody can reason about.
    """

    def __init__(self) -> None:
        self._claims: dict[str, list[Claim]] = {}
        # §5.9: the index has an as-of, and it bounds every row's. `built_at`
        # is replaced by the supervisor when it stamps a completed build; the
        # empty default is what an un-stamped index honestly reports.
        self.build_info = BuildInfo(built_at="")
        self._saw_ok_discovery = False
        # The union of every OK discovery pass's declared scope, as (facet,
        # value) pairs. `_saw_fleetwide_discovery` is the separate flag for a
        # pass that declared no scope at all — it claims the whole population,
        # so it is not a member of this set and must not be modelled as one.
        self._discovery_scope: set[tuple[str, str]] = set()
        self._saw_fleetwide_discovery = False
        # The same two facts for passes with NO horizon (a true enumeration),
        # and the shortest horizon per scope for passes that only see what
        # was recently active (`AdapterResult.discovery_horizon_days`).
        self._unlimited_scope: set[tuple[str, str]] = set()
        self._saw_unlimited_fleetwide = False
        self._horizon_scope: dict[tuple[str, str], float] = {}
        self._horizon_fleetwide: float | None = None
        self._saw_ok_declaration = False
        # Descriptor-declared facet families: literal id prefix -> declared
        # parent component id (`Descriptor.facet_families`).
        self._facet_families: dict[str, str] = {}
        # §8.3's DISABLED/MISSED separation is a comparison between a declared
        # cadence and an observed silence, so it needs the same tolerance
        # `staleness_honesty` uses — one factor, set from configuration, never
        # two that can disagree. See `index/cadence_state.py`.
        self._staleness_factor = 1.5
        self._finalized = False
        # Summed wall time of every non-cached `finalize()` this instance ran
        # (alpha-engine-config-I13957). The build reports it as the NESTED
        # `graph_fold` stage: it overlaps whichever stage triggered the fold.
        self.fold_seconds = 0.0
        # Row id -> tracking issue (`index/triage.py`), set by build_index.
        self._triage: dict = {}
        self._entities: dict[str, Entity] = {}
        self._by_lower_id: dict[str, list[Entity]] = {}
        self._liveness_watcher: str | None = None
        self._by_kind: dict[Kind, list[Entity]] = {k: [] for k in Kind}
        # Forward and reverse adjacency, keyed by entity id. Reverse edges are
        # derived at ingest from the forward declarations (§3.3).
        self._out: dict[str, list[Edge]] = {}
        self._in: dict[str, list[Edge]] = {}
        self._source_edges: dict[str, list[Edge]] = {}
        self._declared_registries: set[str] = set()
        self._rendered_registries: set[str] = set()
        # §7's fleet-declared registry set (alpha-engine-config-I10035): the
        # registries the FLEET holds, from the `registry_manifest:` config
        # block, independent of which ones an adapter is pointed at. Kept
        # apart from _declared_registries because that set is also §9.1/§9.6's
        # "configured and expected to be read this pass" population
        # (`broken_registries`), and an unwired registry is a missing PAGE,
        # not a failed read.
        self._manifest_registries: set[str] = set()
        # §9.1's per-registry row count, keyed by registry name — populated by
        # config.build_index right after each registry adapter runs. Separate
        # from _rendered_registries (§7's PAGE coverage): a registry can have
        # a generated page and still have failed to read this pass.
        self._registry_rows: dict[str, dict[str, object]] = {}
        # §9.4/§9.8 are computed once per build (a question-set run and a git
        # subprocess are both too costly to redo per request) and cached here
        # by config.build_index — see set_answer_latency/set_onboarding_cost.
        self._answer_latency: dict[str, object] = {
            "computable": False,
            "reason": "not computed for this build — built directly via Index() "
                      "rather than console.config.build_index",
        }
        self._onboarding_cost: dict[str, object] = {
            "count": None, "of": 0, "computable": False,
            "reason": "not computed for this build — built directly via Index() "
                      "rather than console.config.build_index",
        }
        # §4.3's landing view, computed ONCE per build rather than once per
        # request (alpha-engine-config-I10615): both `render.html.landing_page`
        # and `render.json.payload`'s landing view are pure functions of one
        # already-built `Index`, so recomputing the model per request bought
        # nothing but 2.3-6.8s of per-request latency that tripped
        # `box_health.sh`'s 3s probe whenever a rebuild held the GIL. `None`
        # here is "not computed yet" — `config.build_index` sets it once, at
        # the end of the real build, on the supervisor thread (warm; the
        # build already costs ~150s so a few more seconds is invisible there).
        # An `Index` built directly (tests, `console index --dump`) has no
        # such call, so `landing_model()` memoises lazily on first read
        # instead — still exactly one computation per `Index` instance.
        self._landing_model = None

    def __getstate__(self) -> dict[str, object]:
        """Persist the graph without its derived identifier postings."""
        return {key: value for key, value in self.__dict__.items() if key != "_by_lower_id"}

    def __setstate__(self, state: dict[str, object]) -> None:
        """Restore the graph and derive postings, including for old caches."""
        self.__dict__.update(state)
        self.__dict__.setdefault("_facet_families", {})
        self._build_lower_id_postings()

    def _build_lower_id_postings(self) -> None:
        self._by_lower_id = {}
        for ent in self._entities.values():
            self._by_lower_id.setdefault(ent.id.lower(), []).append(ent)

    def set_staleness_factor(self, factor: float) -> None:
        """The multiplier on a declared cadence before silence is a defect.

        Set by `config.build_index` from `console.staleness_factor`, the same
        value `staleness_honesty()` is called with — a merge that placed a row
        `HEALTHY` on one tolerance while §9.6 called it a violation on another
        would be two numbers disagreeing about one row.
        """
        self._staleness_factor = float(factor)
        self._finalized = False
        self._landing_model = None

    def declare_registry(self, name: str) -> None:
        """Record a configured registry even when its adapter cannot build it."""
        self._declared_registries.add(name)
        self._landing_model = None

    def declare_facet_families(self, descriptors: Iterable[Descriptor]) -> None:
        """Record each descriptor's declared facet-family prefixes.

        An observed component whose id starts with a declared prefix is a facet
        of that descriptor's component, so `_reconcile` does not mark it
        UNREGISTERED. Nothing is added to the registry: the denominator is
        unchanged. A prefix declared by two components keeps its first parent
        (descriptors arrive in sorted file order), deterministically.
        """
        for descriptor in descriptors:
            for prefix in descriptor.facet_families:
                self._facet_families.setdefault(prefix, descriptor.component_id)
        self._finalized = False
        self._landing_model = None

    def facet_family_parent(self, entity_id: str) -> str | None:
        """The declared parent of an observed id under a facet family, if any.

        The longest matching prefix wins so nested families resolve the same
        way on every build.
        """
        families: dict[str, str] = self._facet_families
        matches: list[str] = [p for p in families if entity_id.startswith(p)]
        return families[max(matches, key=len)] if matches else None

    def declare_manifest_registry(self, name: str) -> None:
        """Record a registry the fleet declares, wired to an adapter or not.

        Widens §7's page-coverage denominator only. Without it the
        denominator is "registries someone remembered to configure", which
        reads complete by construction (alpha-engine-config-I10035).
        """
        self._manifest_registries.add(name)
        self._landing_model = None

    def render_registry(self, name: str) -> None:
        self._rendered_registries.add(name)
        self._landing_model = None

    def record_registry_rows(self, name: str, count: int, ok: bool) -> None:
        """§9.1's per-registry denominator: how many rows this registry
        offered this pass, and whether the adapter could read it at all."""
        self._registry_rows[name] = {"count": count, "ok": ok}
        self._landing_model = None

    def set_answer_latency(self, value: dict[str, object]) -> None:
        self._answer_latency = value
        self._landing_model = None

    def answer_latency(self) -> dict[str, object]:
        """§9.4 — the last question-set run against this build."""
        return self._answer_latency

    def set_landing_model(self, model: LandingModel | None) -> None:
        """Record the §4.3 landing view's computed facts for this build
        (`console.config.build_index`, `console/index/landing.py::build`).

        Passing `None` clears the cached view so the next read derives it
        from the graph under the current code.
        """
        self._landing_model = model

    def landing_model(self) -> LandingModel:
        """The §4.3 landing view's facts, computed exactly once per `Index`
        instance (alpha-engine-config-I10615) — never once per request, and
        never carried across a rebuild: a fresh `Index` starts with
        `_landing_model = None` in `__init__`, so a caller holding a stale
        `Index` after a swap gets that index's own (still-cached) answer,
        and the new `Index` computes its own on first read.

        `config.build_index` calls `set_landing_model` once, on the
        supervisor thread, before the built index is ever exposed to a
        request — the normal path, under which this is a plain accessor. An
        `Index` built directly (every test, `console index --dump`) never
        gets that call, so this memoises lazily here instead: still one
        computation, just deferred to first read rather than paid at build
        time.
        """
        if self._landing_model is None:
            from .landing import build as _build_landing_model

            self._landing_model = _build_landing_model(self)
        return self._landing_model

    def set_liveness_watcher(self, component_id: str | None) -> None:
        """Declare which component watches this surface from outside it (§9.7).

        The id comes from configuration, never from a literal here: which
        component plays this role is a fleet fact, and §2.3 keeps fleet facts
        out of this repo.
        """
        self._liveness_watcher = component_id
        self._landing_model = None

    def surface_liveness(self) -> dict[str, object]:
        """§9.7 — is this surface up, according to something that is not it?

        The rule this discharges is that **a surface cannot notice its own
        absence**, so the console must never compute this from its own uptime.
        It does not: it RENDERS the verdict of an external watcher that reached
        the index like any other component, through an adapter, from a durable
        artifact the watcher wrote. If the console is dark, nothing here renders
        at all — which is exactly why the watcher's own alerting path, not this
        number, is what reaches a human. This number answers the different and
        also-necessary question: *is anything watching, and what did it last
        say?*

        Three outcomes, deliberately distinct (§5.5):

        - no watcher declared    → `N/A-NOT-IMPL`, naming what would fix it
        - declared but absent    → `UNREPORTED`, which is a finding: a declared
                                   watcher missing from the index means the
                                   watcher is not running, or its adapter is
                                   not configured, and both are worse than
                                   having declared nothing
        - present                → its state, as-of and evidence link
        """
        watcher = getattr(self, "_liveness_watcher", None)
        if not watcher:
            return {
                "state": "N/A-NOT-IMPL",
                "watcher": None,
                "reason": (
                    "no liveness watcher declared — set `console.liveness_watcher` "
                    "to the component id of a watcher that runs OFF this surface "
                    "(§9.7); a surface cannot notice its own absence"
                ),
            }
        entity = self.entity(watcher)
        if entity is None:
            return {
                "state": State.UNREPORTED.value,
                "watcher": watcher,
                "reason": (
                    f"{watcher!r} is declared as this surface's liveness watcher "
                    "but no adapter produced it — the watcher is not running, or "
                    "nothing is configured to read what it writes"
                ),
            }
        return {
            "state": entity.state.value,
            "watcher": watcher,
            "as_of": entity.provenance.as_of if entity.provenance else None,
            "source": entity.provenance.source if entity.provenance else None,
            "evidence": f"/component/{watcher}",
        }

    def set_onboarding_cost(self, value: dict[str, object]) -> None:
        self._onboarding_cost = value
        self._landing_model = None

    def onboarding_cost(self) -> dict[str, object]:
        """§9.8 — the last onboarding-cost computation for this build."""
        return self._onboarding_cost

    def registry_coverage(self) -> dict[str, object]:
        """The denominator-backed generated-page coverage required by §7.

        The denominator is every configured registry plus every registry the
        fleet's `registry_manifest:` declares, so an unwired registry is
        named in `missing` rather than absent from the count.
        """
        declared = self._declared_registries | self._manifest_registries
        missing = sorted(declared - self._rendered_registries)
        return {"count": len(self._rendered_registries & declared),
                "of": len(declared), "missing": missing}

    def registry_names(self) -> list[str]:
        return sorted(self._rendered_registries)

    def broken_registries(self) -> list[str]:
        """Declared registries this pass could not read, or never reached.

        Shared by §9.1 and §9.6 because both are aggregates over a population
        the registry defines: a declared registry that failed removes rows from
        the denominator invisibly, and §5.3 forbids an aggregate over
        incomplete input. §9.6 grew this guard after a live tick reported
        `{count: 0, of: 0}` — a count over an empty population, rendered
        indistinguishably from "all clear" (alpha-engine-config-I7126).
        """
        unread = self._declared_registries - set(self._registry_rows)
        failed = {n for n, info in self._registry_rows.items() if not info["ok"]}
        return sorted(unread | failed)

    # ---- ingest -----------------------------------------------------------

    def add_result(
        self,
        result: AdapterResult,
        elapsed_seconds: float | None = None,
    ) -> None:
        """Record one adapter's claims (§2.5). Resolution happens in finalize().

        A FAILED adapter still contributes its entities, rendered UNREPORTED —
        absence renders as itself (§5.5), never as a vanished row. That downgrade
        applies to **this adapter's claim only**: a merged entity three other
        sources can still see is not blanked because one source was unreachable.
        """
        # Any new claim invalidates a previous resolution — otherwise an
        # adapter added after a query silently never appears, which is the
        # quietest possible way to lose a source.
        self._finalized = False
        # ... and the same claim would leave a stale landing model attached to
        # an index that now carries a claim the model never saw.
        self._landing_model = None
        # Every source's read is recorded whether it worked or not — an
        # adapter that failed is a fact about the surface's completeness, and
        # dropping it here would make the failure invisible on the page.
        self.build_info = dataclasses.replace(
            self.build_info,
            adapters=self.build_info.adapters + (
                AdapterFetch.of(result, elapsed_seconds=elapsed_seconds),
            ),
        )
        if result.status is AdapterStatus.OK:
            if result.claim_class is ClaimClass.DISCOVERY:
                self._saw_ok_discovery = True
                if result.discovery_scope:
                    self._discovery_scope.update(result.discovery_scope)
                else:
                    self._saw_fleetwide_discovery = True
                self._note_discovery_horizon(result)
            elif result.claim_class is ClaimClass.DECLARATION:
                self._saw_ok_declaration = True
        for ent in result.entities:
            ent = _stamp_source_cadence(ent, result.declared_cadence_seconds)
            ent = ent if result.status is AdapterStatus.OK else _as_unreported(ent)
            self._claims.setdefault(ent.id, []).append(
                Claim(
                    entity=ent,
                    claim_class=result.claim_class,
                    adapter=result.name,
                    reachable=result.status is AdapterStatus.OK,
                    scope=(tuple(result.discovery_scope)
                           if result.claim_class is ClaimClass.DISCOVERY
                           else ()),
                )
            )
        for edge in result.edges:
            self._add_edge(edge)
            self._source_edges.setdefault(result.name, []).append(edge)

    def finalize(self) -> "Index":
        """Resolve every identifier's claims into one entity (§2.5).

        Idempotent, and called lazily by every query, so a caller that forgets
        it gets a correct index rather than an empty one — the failure mode of
        a two-phase build is a surface that renders nothing and says nothing.
        """
        if self._finalized:
            return self
        fold_started = time.monotonic()
        self._entities = {}
        self._by_kind = {k: [] for k in Kind}
        for entity_id, claims in self._claims.items():
            ent = merge(claims)
            ent = self._reconcile(ent, claims)
            self._entities[entity_id] = ent
        # OFF_DUTY (§8.3, alpha-engine-config-I12940): a comparison between a
        # MISSED row and its substrate's declared duty anchor, so it needs every
        # id's merged entity — and it runs BEFORE alias inheritance so an alias
        # of a folded component inherits OFF_DUTY rather than the raw MISSED.
        self._entities = resolve_duty_window_state(
            self._entities, staleness_factor=self._staleness_factor)
        self._apply_alias_inheritance()
        # ARMED (§8.3, alpha-engine-config-I7116): a comparison between an
        # event-driven row and its declared trigger anchor, so — like alias
        # inheritance just above — it can only run once every id's own
        # `_reconcile` has produced a merged entity to look up.
        self._entities = resolve_event_trigger_state(self._entities)
        self._apply_triage()
        for ent in self._entities.values():
            self._by_kind[ent.kind].append(ent)
        self._build_lower_id_postings()
        self._finalized = True
        self.fold_seconds += time.monotonic() - fold_started
        return self

    def set_exceptions_baseline(self, base: Baseline | None) -> None:
        """A previous day's exception list (`index/baseline.py`), or None."""
        self._exceptions_baseline = base

    def exceptions_baseline(self) -> Baseline | None:
        return getattr(self, "_exceptions_baseline", None)

    def set_exceptions_trend(self, points: list[TrendPoint] | None) -> None:
        """Day-by-day exception counts (`index/baseline.py::read_trend`), or None."""
        self._exceptions_trend = points

    def exceptions_trend(self) -> list[TrendPoint] | None:
        return getattr(self, "_exceptions_trend", None)

    def set_triage(self, marks: dict) -> None:
        """Which issue tracks each row (`index/triage.py`). Applied at finalize,
        after every state is resolved, so it can only add facets — it never
        changes what state a row is in."""
        self._triage = dict(marks)
        self._finalized = False

    def triage_counts(self) -> dict[str, int]:
        """How many map entries this build carried, and how many named a row."""
        self.finalize()
        marks = self._triage
        return {"entries": len(marks),
                "matched": sum(1 for k in marks if k in self._entities)}

    def _apply_triage(self) -> None:
        marks = self._triage
        if not marks:
            return
        from . import triage
        from .pages import _fields

        # A run row's id is `<check>@<as_of>`, so each new run of a daily check
        # is a new id and fell out of the map every morning (measured
        # 2026-11-05: account-registry, isolation-probe, root-activity-alert
        # re-read untriaged after every run). An exact entry still wins; a
        # bare `<check>` entry covers every run of that check.
        for row_id, ent in list(self._entities.items()):
            mark = marks.get(row_id)
            if mark is None and "@" in row_id:
                mark = marks.get(row_id.split("@", 1)[0])
            if mark is None:
                continue
            own = bool((ent.facets or {}).get("priority")) or "priority" in _fields(ent)
            self._entities[row_id] = dataclasses.replace(
                ent, facets=triage.stamp(ent.facets or {}, mark, own_priority=own))

    def _reconcile(self, ent: Entity, claims: list[Claim]) -> Entity:
        """The two states that exist only as a comparison BETWEEN claims (§8.3).

        Neither is computable by any adapter alone, which is the whole reason
        the merge had to exist before they could be rendered:

        - `UNREGISTERED` — something reported on it (a substrate enumeration
                           OR an emitted report — both are evidence it is
                           running) and no registry declared it. Requires a
                           *successful* declaration pass: with no registry
                           configured at all there is no denominator, so
                           "unregistered" is not a claim anyone can make, and
                           making it would paint an entire registry-less
                           surface red on a configuration choice.
        - `ABSENT`       — declared, and a discovery adapter that ran fine did
                           not find it. Requires a *successful* discovery pass:
                           without one, absence is unobserved rather than
                           established, and reporting it would be the
                           absence-of-evidence read §8.3 forbids.

        Both guards are the same shape, and it is the shape §8.3 asks for: a
        state whose meaning IS absence may only be asserted by a check that
        actually looked.

        Both are about a COMPONENT's *declaration* — whether the registry
        knows about it at all. A RUN (`checks_envelope`'s `<check_id>@<ran_at>`
        rows, among others) is never itself registered or discovered; it is
        an occurrence of an already-declared component and carries the state
        its own adapter assigned. Comparing a run's id against the component
        registry made every run of an unregistered component read
        `UNREGISTERED` once per run instead of the component reading it once
        (alpha-engine-config-I8766: 154 live runs). So the two reconciler
        branches below apply to `Kind.COMPONENT` only; `COMPONENT_STATE_KINDS`
        (Component ∪ Run) still gates entry to this method and the cadence
        branch after it, since both a component and a run carry a `State` and
        both are eligible for the MISSED/HEALTHY comparison.
        """
        if ent.kind not in COMPONENT_STATE_KINDS:
            return ent
        if ent.kind is Kind.COMPONENT:
            classes = {c.claim_class for c in claims}
            declared = ClaimClass.DECLARATION in classes
            # A scoped pass's NAMESAKE (`merge.is_namesake`) found a different
            # object sharing the name — an EventBridge rule, not the Lambda it
            # triggers — so it does not count as finding this one (codex
            # d00bf9ff6f07b1ce). The same exclusion `merge()` and
            # `_has_own_report` already apply.
            facets = _declared_facets(claims)
            discovered = any(c.claim_class is ClaimClass.DISCOVERY
                             and not is_namesake(c, facets) for c in claims)
            if not declared and self._saw_ok_declaration:
                parent = self.facet_family_parent(ent.id)
                if parent is not None and parent != ent.id:
                    return dataclasses.replace(
                        ent, detail={**ent.detail, "facet_family_of": parent})
                return _unregistered(ent)
            if declared and not discovered and self._saw_ok_discovery:
                if (ent.state is State.UNREPORTED
                        and self._within_discovery_scope(ent)
                        and not self._silence_outlives_horizon(ent)):
                    return dataclasses.replace(ent, state=State.ABSENT)
        # The third state that exists only as a comparison between claims:
        # `MISSED` (and the `HEALTHY` on its other side) for a component a
        # counter-reading source found SILENT and a registry row declares a
        # cadence for. Disjoint from the ABSENT branch above by construction —
        # that one requires no discovery claim, this one requires a claim that
        # actually read a window. See `index/cadence_state.py`.
        return resolve_cadence_state(ent, staleness_factor=self._staleness_factor)

    def _apply_alias_inheritance(self) -> None:
        """alpha-engine-config-I8973 — an alias's rendered state follows
        whichever of {alias, parent} actually received a report of its own;
        the other side INHERITS (`detail.alias_state: "inherited"`) rather
        than rendering a pointer as a silent component.

        Both #8779 and #8973 mint an alias entity carrying `detail.alias_of`
        (`adapters/yaml_directory.py::_aliases`). The two live shapes differ
        only in which of the two names the substrate actually reports under:

        - **The alias name is silent** — a RENAME alias (I6838 shape,
          `alias_ids: [old-name]` on a row now emitted under the new name).
          The alias carries only the DECLARATION `yaml-directory` mints for
          it, nothing ever reports under the old name, and `_reconcile`
          above already left it `UNREPORTED`. It inherits the PARENT's
          merged state and as-of instead: a pointer to a live component is
          not itself a silent one, and counting 23 of these inflated
          `transparency_gap` 14 -> 37 (#8973).
        - **The alias name is what the substrate emits** — the #8779 shape
          (`credential_liveness` -> `credential_health`). The alias DOES
          carry an OBSERVATION/DISCOVERY claim and keeps its own state
          exactly as PR115 left it. If the PARENT row then has no report of
          its own — nothing ever arrives under the declared name either —
          the parent inherits FROM the alias: the observation belongs to
          the running process, not to whichever of its two names happened
          to receive the registry row.

        Runs once, after every id's own `_reconcile` — this is a comparison
        BETWEEN two already-merged entities, the same reason §8.3's
        MISSED/ABSENT states could not be settled by any single claim
        either. `population_completeness().of` is untouched (§9.1, PR115's
        subtraction of every `alias_of` id from the denominator already
        covers both shapes); this only changes which STATE renders and who
        is counted in `transparency_gap`/`staleness_honesty`.
        """
        alias_pairs = [
            (alias_id, ent.detail.get("alias_of"))
            for alias_id, ent in self._entities.items()
            if ent.detail.get("alias_of")
        ]
        for alias_id, parent_id in alias_pairs:
            parent = self._entities.get(parent_id)
            if parent is None:
                continue
            alias = self._entities[alias_id]
            if self._has_own_report(alias_id):
                if not self._has_own_report(parent_id):
                    self._entities[parent_id] = dataclasses.replace(
                        parent,
                        state=alias.state,
                        provenance=dataclasses.replace(
                            parent.provenance, as_of=_effective_as_of(alias)
                        ),
                        detail={**parent.detail, "alias_state": "inherited"},
                    )
            else:
                self._entities[alias_id] = dataclasses.replace(
                    alias,
                    state=parent.state,
                    provenance=dataclasses.replace(
                        alias.provenance, as_of=_effective_as_of(parent)
                    ),
                    detail={**alias.detail, "alias_state": "inherited"},
                )

    def _has_own_report(self, entity_id: str) -> bool:
        """Did this identifier receive an OBSERVATION or DISCOVERY claim of
        its OWN — never mind which claim class won the merge (§2.5's
        precedence is irrelevant here; this only asks whether one arrived at
        all, as opposed to just the DECLARATION `yaml-directory` mints for
        every alias).

        Two claims arrive without being a report ON this entity, and neither
        counts (alpha-engine-config-I12722): an UNREACHABLE source's, which
        speaks only about itself (`_state_rank`, 4), and a scoped discovery
        pass's NAMESAKE (`merge.is_namesake`), which describes a different
        object sharing the name and contests no field. Counting the namesake
        kept `alpha-engine-box-power-sensor-{state-change,api-call,selftest}`
        (declared `substrate: lambda` through the parent row) UNREPORTED while
        the AWS/Events pass, superseded on them, read their rules HEALTHY and
        the parent Lambda read HEALTHY: no field came from any report, yet the
        alias was treated as reported and never inherited."""
        claims = self._claims.get(entity_id, [])
        declared = _declared_facets(claims)
        return any(
            c.claim_class in (ClaimClass.OBSERVATION, ClaimClass.DISCOVERY)
            and c.reachable
            and not is_namesake(c, declared)
            for c in claims
        )

    def _note_discovery_horizon(self, result: AdapterResult) -> None:
        horizon = result.discovery_horizon_days
        if horizon is None:
            if result.discovery_scope:
                self._unlimited_scope.update(result.discovery_scope)
            else:
                self._saw_unlimited_fleetwide = True
            return
        horizon = float(horizon)
        if not result.discovery_scope:
            self._horizon_fleetwide = (horizon if self._horizon_fleetwide is None
                                       else min(self._horizon_fleetwide, horizon))
            return
        for pair in result.discovery_scope:
            known = self._horizon_scope.get(pair)
            self._horizon_scope[pair] = horizon if known is None else min(known, horizon)

    def _silence_outlives_horizon(self, ent: Entity) -> bool:
        """Whether every discovery pass that could have found this entity sees
        only RECENT activity, and the entity's own declaration says it may be
        silent for longer than that (alpha-engine-config-I12856).

        The fourth guard on `ABSENT`. CloudWatch `ListMetrics` forgets a
        metric two weeks after its last datapoint, so a Lambda declared
        `cadence: event_driven` (or with a declared cadence longer than the
        horizon) that has simply not fired lately is not in the namespace —
        and reading that as "not there" is the absence-of-evidence read §8.3
        forbids. Measured 2026-10-30: `alpha-engine-vcpu-runaway-responder`
        and `alpha-engine-arctic-migration-dispatcher` both `Active`, both
        rendered ABSENT. Such a row stays UNREPORTED, where an event-trigger
        anchor can still move it (`index/event_trigger.py`).

        A true enumeration covering the entity always wins, and a row with no
        declared silence (no cadence, or one shorter than the horizon) is
        still ABSENT when unseen — there the absence is a real finding.
        """
        if self._saw_unlimited_fleetwide or any(
            ent.facets.get(facet) == value for facet, value in self._unlimited_scope
        ):
            return False
        horizons = [h for (facet, value), h in self._horizon_scope.items()
                    if ent.facets.get(facet) == value]
        if self._horizon_fleetwide is not None:
            horizons.append(self._horizon_fleetwide)
        if not horizons:
            return False
        horizon_minutes = min(horizons) * 1440.0
        if str(ent.detail.get("cadence") or "").strip().lower() == "event_driven":
            return True
        try:
            cadence_minutes = float(ent.detail.get("cadence_minutes") or 0)
        except (TypeError, ValueError):
            return False
        return cadence_minutes > horizon_minutes

    def _within_discovery_scope(self, ent: Entity) -> bool:
        """Could any successful discovery pass have found this entity?

        The third guard on `ABSENT`, alongside "a registry declared it" and "a
        discovery adapter ran fine". A pass that enumerated one substrate
        (`AdapterResult.discovery_scope`) speaks only for entities in that
        substrate; everything else it simply did not look at, and "I did not
        look" must not render as "it is not there". Without this, the FIRST
        substrate-scoped discovery adapter flips every unobserved row in the
        fleet — other substrates included — from `UNREPORTED` to `ABSENT`,
        replacing a true transparency gap with a false absence claim.

        A pass declaring no scope claims the whole population, which is the
        behaviour every existing discovery adapter already has.
        """
        if self._saw_fleetwide_discovery:
            return True
        return any(
            ent.facets.get(facet) == value
            for facet, value in self._discovery_scope
        )

    def conflicts(self) -> list[Entity]:
        """§9.9 — entities carrying an unresolved equal-rank disagreement.

        Published rather than suppressed: a conflict is two sources disagreeing
        about the fleet, which is a fact about the fleet and not a rendering
        problem.
        """
        return [e for e in self.finalize()._entities.values() if e.conflicts]

    def decision_queue(self) -> list[Entity]:
        """§4.3 — what is waiting on Brian.

        Filtered to `DECISION_QUEUE_LABELS`, not every open Decision: a
        Decision entity is any ruling, gate, queued reserved matter or open
        ASK (§2.1), and most open issues on a tracker are ordinary backlog
        rather than something reserved for Brian's ruling. Only the two
        canonical `decision-queue-policy.md` §2 labels mean the latter.
        """
        return [
            e for e in self.finalize()._by_kind[Kind.DECISION]
            if DECISION_QUEUE_LABELS & set(e.detail.get("labels") or ())
        ]

    # ---- §9.1 / §9.2 completeness ------------------------------------------

    def population_completeness(self) -> dict[str, object]:
        """§9.1 — registry rows RENDERED ÷ registry rows, plus the separate
        UNREGISTERED count (`observability-policy.md` §8.4).

        "Registry rows" is every identifier that received a DECLARATION claim
        for a Component (§2.4 — the registry is the denominator, never a
        second console-side list). "Rendered" is how many of those
        identifiers are actually present in the finalized index: the merge
        never drops a claimed id today (`NamespaceCollision` aside), so this
        is a real set comparison rather than an assertion, and it is what
        would catch a future merge path that DOES drop one.

        Uncomputable — `of`/`ratio` both `None`, never the reserved
        `N/A-NOT-IMPL` token; §11's carve-out does not cover §9.1 — with no
        successful declaration pass at all, OR when any registry that WAS
        declared could not be read this pass: a ratio computed only over the
        registries that happened to work would silently pretend the broken
        ones do not exist (§5.3 — no aggregate over incomplete input). The
        second case is the narrower one this method adds on top of the
        original "no registry configured" check: `_saw_ok_declaration` alone
        goes true the moment ONE of several configured registries succeeds,
        which would otherwise report a ratio as if a second, failed registry
        did not exist.

        Both counts publish their members — `unregistered_ids` beside
        `unregistered`, `unrendered_ids` beside `rendered`/`of` — so the number
        is actionable from the surface rather than re-derived by hand on the
        box (alpha-engine-config-I7107; the same treatment §9.6's `violations`
        received in `nousergon-console-PR86`). The lists are always present,
        empty when the count is 0: a key that appears only on failure makes
        every consumer write the absent-key branch, and a consumer that skips
        it reads a healthy surface as a schema error.
        """
        self.finalize()
        # §2.4 / alpha-engine-config-I6970: the registry declares COMPONENT
        # rows only, never RUN rows — a checks-envelope adapter mints a run's
        # id as `f"{check_id}@{ran_at}"` (console/adapters/checks_envelope.py),
        # which never matches its own component's registry row and would
        # otherwise be counted UNREGISTERED once per run instead of zero times
        # ever. Comparing every RUN-kind entity against the registry inflated
        # this count 8.5x (15 of 17) against the live fleet registry: the 15
        # were runs of already-declared components, not registry gaps.
        # Both counts NAME their members (§5.1's evidence field, §3.1's three
        # reachability paths), for the reason `render/json.py::_named_members`
        # gives for §9.6: a count whose population cannot be enumerated reports
        # a defect nobody can locate. Measured cost of not doing it here:
        # `unregistered` moved 0 -> 1 on the live surface between 19:45Z and
        # 21:45Z on 2026-08-12 and four separate probes over SSM could not name
        # the row (alpha-engine-config-I7107). `unrendered` is the same defect
        # on the other count — a declared id the merge dropped is by
        # construction absent from every view, so the ratio would be the only
        # trace it ever existed.
        unregistered_ids = sorted(
            e.id for e in self._entities.values()
            if e.state is State.UNREGISTERED and e.kind is Kind.COMPONENT
        )
        unregistered = len(unregistered_ids)
        broken = self.broken_registries()
        if not self._saw_ok_declaration or broken:
            return {"rendered": 0, "of": None, "ratio": None,
                    "unregistered": unregistered,
                    "unregistered_ids": unregistered_ids,
                    "unrendered_ids": []}
        declared_ids = {
            entity_id for entity_id, claims in self._claims.items()
            if any(
                c.claim_class is ClaimClass.DECLARATION
                and c.entity.kind is Kind.COMPONENT
                for c in claims
            )
        }
        # An alias (`detail.alias_of` set, alpha-engine-config-I8779) is the
        # SAME substrate process the parent row already counts, publishing
        # under a second name — not a second registry row. Counting it here
        # would inflate `of` by one per alias every time a component grows a
        # second name, so it is subtracted from the denominator even though
        # it carries its own DECLARATION claim and its own rendered entity.
        alias_ids = {
            eid for eid in declared_ids
            if eid in self._entities and self._entities[eid].detail.get("alias_of")
        }
        declared_ids -= alias_ids
        unrendered_ids = sorted(eid for eid in declared_ids if eid not in self._entities)
        rendered = len(declared_ids) - len(unrendered_ids)
        of = len(declared_ids)
        return {
            "rendered": rendered, "of": of,
            "ratio": round(rendered / of, 4) if of else None,
            "unregistered": unregistered,
            "unregistered_ids": unregistered_ids,
            "unrendered_ids": unrendered_ids,
        }

    def transparency_gap(self) -> dict[str, object]:
        """§9.2 — components in UNREPORTED, over the population that could
        BE `UNREPORTED` (Component/Run), never every entity kind (§9's
        original defect: an Artifact or Decision is never a transparency-gap
        candidate, and folding it into the denominator only dilutes it).

        An alias with no report of its own (`detail.alias_state: "inherited"`,
        alpha-engine-config-I8973) is excluded from BOTH the count and the
        denominator: `_apply_alias_inheritance` has already given it the
        parent's state rather than `UNREPORTED`, but it is still a pointer to
        an already-counted component, not a second population member — 23
        such rows inflated this number 14 -> 37 before the exclusion existed.
        An alias that DID receive its own report is counted normally (the
        #8779 shape).

        Refuses (§5.3), matching `artifact_observation_coverage` and
        `staleness_honesty`, when that population is empty — including the
        fallback build path (`console/index/build.py::_blank_stale`) that
        seeds a raw, adapter-less `Index()` while a real build is pending or
        failed. `{"count": 0, "of": 0}` there reads exactly like a perfectly
        clean fleet, which is the §5.3 shape those two neighbours already
        refuse (alpha-engine-config-I9052).
        """
        from .numbers import _refused

        self.finalize()
        population = [
            e for e in self._entities.values()
            if e.kind in COMPONENT_STATE_KINDS and not _is_inherited_alias(e)
        ]
        if not population:
            return _refused(
                "no Component/Run rows in the index — an empty population "
                "renders `0 of 0`, which reads exactly like a clean "
                "transparency gap (§5.3)"
            )
        unreported = [e for e in population if e.state is State.UNREPORTED]
        unreported_ids = sorted(e.id for e in unreported)
        return {"count": len(unreported_ids), "of": len(population),
                "unreported_ids": unreported_ids}

    # ---- §9.5 / §9.6 --------------------------------------------------------

    def orphan_counts(self) -> dict[str, object]:
        """§9.5 — panes with no kind, and kinds with no pane."""
        from .numbers import orphan_counts as _orphan_counts

        return _orphan_counts(self)

    def staleness_honesty(
        self, now: datetime | None = None, staleness_factor: float = 1.5,
    ) -> dict[str, object]:
        """§9.6 — rows older than their own declared cadence with no marker."""
        from .numbers import staleness_honesty as _staleness_honesty

        return _staleness_honesty(self, now=now, staleness_factor=staleness_factor)

    def remove_source(self, name: str) -> None:
        """Drop every contribution one source made to this index.

        Claims other sources make about the same entity identifiers are
        untouched, so shared identifiers keep the surviving contributions.
        """
        for entity_id, claims in list(self._claims.items()):
            kept = [claim for claim in claims if claim.adapter != name]
            if kept:
                self._claims[entity_id] = kept
            else:
                del self._claims[entity_id]
        if self._source_edges.pop(name, None) is not None:
            self._rebuild_edges()
        self.build_info = dataclasses.replace(
            self.build_info,
            adapters=tuple(
                fetch for fetch in self.build_info.adapters if fetch.name != name
            ),
        )
        self._finalized = False
        self._landing_model = None

    def replace_source(
        self, result: AdapterResult, elapsed_seconds: float | None = None
    ) -> None:
        """Replace one source's contributions with a fresh pass over it."""
        self.remove_source(result.name)
        self.add_result(result, elapsed_seconds=elapsed_seconds)

    def _rebuild_edges(self) -> None:
        """Re-derive adjacency from the edges the remaining sources still own."""
        self._out = {}
        self._in = {}
        for edges in self._source_edges.values():
            for edge in edges:
                self._add_edge(edge)

    def _add_edge(self, edge: Edge) -> None:
        if edge.rel not in RELATIONS:
            raise ValueError(f"unknown relation predicate {edge.rel!r} (§3.3)")
        self._out.setdefault(edge.source, []).append(edge)
        # The reverse edge is derived here, once, from the forward declaration.
        reverse = Edge(source=edge.target, rel=RELATIONS[edge.rel], target=edge.source)
        self._in.setdefault(edge.target, []).append(reverse)

    # ---- queries ----------------------------------------------------------

    def claims_for(self, entity_id: str) -> list[Claim]:
        """Every claim made about this identifier, resolved or not (§3.9).

        Exposed for `doctor`: diagnosing an absence needs what the sources
        SAID, which the merged entity has already collapsed. An identifier with
        claims and no entity is a different finding from one with neither, and
        they have different fixes.
        """
        return list(self._claims.get(entity_id, []))

    def claimed_by(self, adapter: str) -> list[Entity]:
        """The resolved rows one source made a claim about, in ingest order.

        A registry page lists these (alpha-engine-config-I11805): the rows a
        registry declares, each as the index resolved it. A merged row another
        source also claims is still this registry's row, and shows the merged
        state, because that is the row every other page shows.
        """
        entities = self.finalize()._entities
        return [entities[eid] for eid, claims in self._claims.items()
                if eid in entities and any(c.adapter == adapter for c in claims)]

    def entity(self, entity_id: str) -> Entity | None:
        return self.finalize()._entities.get(entity_id)

    def entities_by_lower_id(self, lower_id: str) -> tuple[Entity, ...]:
        """Return every entity with this lower-cased identifier, in index order."""
        matches = self.finalize()._by_lower_id.get(lower_id)
        return tuple(matches) if matches is not None else ()

    def of_kind(self, kind: Kind) -> list[Entity]:
        return list(self.finalize()._by_kind[kind])

    def all(self) -> list[Entity]:
        return list(self.finalize()._entities.values())

    def edges(self) -> list[Edge]:
        """Every forward edge declared across the ingested set (§3.3).

        The reverse edges are derived and never stored; this returns the
        forward declarations only, in ingest order — the projection a dump
        or consumer needs to reproduce the relation graph.
        """
        return [e for out in self._out.values() for e in out]

    def inbound(self, entity_id: str) -> list[Edge]:
        """The DERIVED reverse edges at this entity — "what points at me".

        Distinct from `related()`, which mixes both directions: relation-
        reachability (§3.1, §9.3) is specifically about being pointed AT, since
        an entity that only points outward is still findable only by someone
        who already knows it exists.
        """
        return list(self._in.get(entity_id, []))

    def related(self, entity_id: str) -> list[Edge]:
        """Every edge touching this entity, both directions (§3.3).

        The reverse direction is the load-bearing one: "who breaks if this is
        stale" is answered from ``_in`` and exists nowhere unless the index
        derives it.
        """
        return list(self._out.get(entity_id, [])) + list(self._in.get(entity_id, []))

    # ---- §9.3 reachability ------------------------------------------------

    def reachability(self) -> dict[str, object]:
        """§9.3 — execute all three §3.1 paths and publish each denominator."""
        from .reachability import measure

        return measure(self)


def _stamp_source_cadence(ent: Entity, cadence_seconds: float | None) -> Entity:
    """Carry the SOURCE's own poll cadence onto the claim's provenance.

    Done here, once, for every adapter, rather than at each adapter's call
    site: `AdapterResult.declared_cadence_seconds` is already the one place a
    source states how often it is re-read (§5.9 uses it for the whole
    surface's as-of), and a second per-entity spelling of the same number is a
    second thing to keep in step.

    Why any consumer needs it: an `as_of` is when the source last SAW the
    fact, so its age carries the observer's polling lag as well as the
    subject's own. Comparing that age against a declared cadence without the
    observer's term measures the phase offset between two schedules — which is
    exactly what made §9.6 flap 0<->2 on the live surface with nothing
    changing (alpha-engine-config-I7126).

    An adapter that already stated a cadence on its own provenance keeps it —
    nothing here overwrites a more specific claim.
    """
    if cadence_seconds is None or ent.provenance.cadence_seconds is not None:
        return ent
    return dataclasses.replace(
        ent, provenance=dataclasses.replace(
            ent.provenance, cadence_seconds=float(cadence_seconds)),
    )


def _as_unreported(ent: Entity) -> Entity:
    """Render a claim from a FAILED adapter as UNREPORTED (§2.3, §5.5).

    Applied to the CLAIM, before merge — so an unreachable source contributes
    an honest "I could not see this" rather than blanking an entity that three
    other sources reported on fine.
    """
    if ent.kind in COMPONENT_STATE_KINDS:
        return dataclasses.replace(ent, state=State.UNREPORTED)
    return dataclasses.replace(ent, state="unreported-by-source")


def _unregistered(ent: Entity) -> Entity:
    """Mark a component UNREGISTERED without discarding what its source said.

    `UNREGISTERED` is a comparison between claims and it REPLACES the state
    the reporting adapter assigned. When that state was itself a disclosure —
    a checks envelope past its cadence reads `MISSED` — replacing it erased the
    row's only staleness marker, and §9.6 then counted a row whose source had
    disclosed its age as one that had not (alpha-engine-config-I12729: two
    unregistered laptop-hosted checks held a milestone clause UNMET every
    night the laptop slept). The adapter's state is kept in
    `detail`, where it renders and where §9.6 reads it. `state` stays
    UNREGISTERED, so §9.1's count (`unregistered`) is unchanged.
    """
    reported = ent.state
    if not isinstance(reported, State) or reported is State.UNREGISTERED:
        return dataclasses.replace(ent, state=State.UNREGISTERED)
    return dataclasses.replace(
        ent, state=State.UNREGISTERED,
        detail={**ent.detail, REPORTED_STATE_DETAIL: reported.value},
    )

