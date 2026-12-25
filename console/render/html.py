"""Server-side HTML rendering — the four-field row contract (§5.1).

Every rendered fact carries state · source · as-of · evidence link. A dot that
cannot say how it knows is not yet trustworthy, so the row renderer takes an
Entity (whose provenance is required at construction) and always emits all
four fields. Server-side rendering is what makes §3.2's identity-is-the-URL
structural: the HTML for a URL is a pure function of the resolved request and
the index, with no client state to reconstruct.

Rendering rules honoured here:
- Absence renders as itself (§5.5): UNREPORTED, NEVER_RAN, MISSED and
  ABSENT are four different facts and render as four different things, never
  drawn as green and never as nothing.
- A number without a baseline is telemetry, not a verdict (§5.4): states are
  labelled, not colour-coded by quality.
- The exception list is the default (§4.3): the landing view leads with what
  is not HEALTHY, with owner and age, then the transparency-gap count.
"""
from __future__ import annotations

import hashlib
import html
import re
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Mapping
from typing import TYPE_CHECKING, cast

from .. import calendar_cadence
from ..freshness import NO_CADENCE, STALE
from ..index import citations
from ..index.citations import Citations
from ..index.graph import Index, _is_inherited_alias
from ..model.entity import DOCUMENT_DETAIL, DOCUMENT_MARKDOWN, LABEL_DETAIL, Entity
from ..model.fields import (
    Field,
    Render,
    format_value,
    parse as parse_fields,
    part_of_whole,
    series_points,
)
from ..index.numbers import artifact_observation_coverage
from ..model.kinds import (
    DECLARED_LIFECYCLE_STATES,
    EXCEPTION_VALUES,
    REPORTED_STATE_DETAIL,
    STATE_FILTER,
    UNOBSERVED_VALUE,
    Kind,
    State,
)
from ..server.router import path_for_entity, path_for_list

if TYPE_CHECKING:
    from ..index.build import BuildInfo
    from collections.abc import Iterable, Sequence
    from datetime import date

    from ..demo import Demo
    from ..index import board as board_types
    from ..index.actions import Action, Listing
    from ..index.actions import Declaration as ActionsDeclaration
    from ..index.baseline import TrendPoint
    from ..index.landing import LandingModel
    from .json import Listing as JsonListing

#: Component states that mean "look at me" on the exception-first landing view
#: (§4.3). The three DECLARED states are deliberately absent: DISABLED,
#: DEPRECATED and RETIRED are decisions already taken, and paging someone about
#: a decision is what observability-policy.md §8.3's DISABLED/MISSED pair
#: exists to prevent. NEVER_RAN IS here — a component that has never executed
#: has never been tested, and its first failure is still ahead of it.
EXCEPTION_STATES = frozenset({
    State.FAILED, State.STALLED, State.MISSED, State.DEGRADED,
    State.UNREPORTED, State.ABSENT, State.UNREGISTERED, State.NEVER_RAN,
})


def is_exception(ent: Entity) -> bool:
    """Whether this row belongs on the exception-first landing view (§4.3).

    Handles both halves of §5.1: a component state is checked against the
    thirteen, and a raw value (an Artifact's freshness, a tracker's open/closed)
    against the small set of values that mean the same thing. An open decision
    is NOT an exception — it is the "waiting on Brian" half of the same view.
    """
    if isinstance(ent.state, State):
        return ent.state in EXCEPTION_STATES
    return str(ent.state).strip().lower() in EXCEPTION_VALUES


def _is_component_echo(ent: Entity, index: Index) -> bool:
    """Whether a RUN row says nothing the landing view doesn't already say.

    A check envelope mints one Component and one Run from the same publish
    (`adapters/checks_envelope.py`), and when the component's state was
    derived from this exact run (§4.3, alpha-engine-config-I8979) the run adds
    no information — same verdict, same `ran_at`, reachable from the
    component by the `belongs-to` relation already. A run that disagrees with
    its component — a transient failure under an otherwise HEALTHY component
    — is a DIFFERENT fact and still lists.
    """
    if ent.kind is not Kind.RUN:
        return False
    for edge in index.related(ent.id):
        if edge.source != ent.id or edge.rel != "belongs-to":
            continue
        component = index.entity(edge.target)
        if (
            component is not None
            and component.kind is Kind.COMPONENT
            and component.state == ent.state
            and component.provenance.as_of == ent.provenance.as_of
        ):
            return True
    return False


#: The three declared lifecycle dispositions (§8.3). A component in one of
#: them is a decision already taken — the reason it is absent from
#: `EXCEPTION_STATES` — and the same decision covers what it emitted.
_DECIDED_STATES = frozenset(DECLARED_LIFECYCLE_STATES.values())


def _producers(ent: Entity, index: Index) -> list[Entity]:
    """The Component entities that produce an ARTIFACT row, read in either
    edge spelling (the index stores an adapter's `produces` edge both ways)."""
    owners = [
        edge.target if edge.source == ent.id else edge.source
        for edge in index.related(ent.id)
        if (edge.source == ent.id and edge.rel == "produced-by")
        or (edge.target == ent.id and edge.rel == "produces")
    ]
    components = [index.entity(o) for o in owners]
    return [c for c in components if c is not None and c.kind is Kind.COMPONENT]


def _is_decided_residue(ent: Entity, index: Index) -> bool:
    """Whether a RUN or ARTIFACT row is the leftover of a component whose
    declared lifecycle is DISABLED, DEPRECATED or RETIRED.

    A check envelope mints a Component, a Run and an Artifact from one publish
    (`adapters/checks_envelope.py`). When the registry later declares that
    component off, the component leaves the exception view — but its last run
    (`belongs-to` it) and its envelope artifact (which it `produces`) kept
    listing as DEGRADED/FAILED/stale, forever, because nothing will write
    either again. Measured 2026-10-30 on the exceptions snapshot: 17 such rows
    (alpha-engine-config-I12830), every one of them work nobody can do.

    Both halves are strict. A run counts only when the component it belongs to
    is itself in a declared state. An artifact counts only when it has at least
    one producer and EVERY producer is in a declared state — an artifact still
    written by one in-service component is that component's fact and lists.
    The rows stay in the index and on their own pages; only the exception VIEW
    drops them (§4.3), exactly as `_is_component_echo` does.
    """
    if ent.kind is Kind.RUN:
        owners = [edge.target for edge in index.related(ent.id)
                  if edge.source == ent.id and edge.rel == "belongs-to"]
        components = [index.entity(o) for o in owners]
        components = [c for c in components
                      if c is not None and c.kind is Kind.COMPONENT]
    elif ent.kind is Kind.ARTIFACT:
        components = _producers(ent, index)
    else:
        return False
    if not components:
        return False
    return all(c.state in _DECIDED_STATES for c in components)


def _is_event_driven_envelope(ent: Entity, index: Index) -> bool:
    """Whether an ARTIFACT reads `no-cadence-declared` only because every
    component producing it is DECLARED event-driven (alpha-engine-config-I12858).

    A check envelope's artifact is graded against the envelope's own
    `cadence_minutes`. A producer that runs only on an event (a merge, a
    dispatch) has no cadence to stamp, and its registry row says so
    (`cadence: event_driven`), so `no-cadence-declared` here is the declared
    answer, not a missing declaration — the same reading `object_store` gives
    a declared event-driven key (`not-expected`, alpha-engine-config-I8780).
    Measured 2026-10-30: two such rows on the exceptions snapshot
    (`overseer-arctic-migration`, `nousergon-data-run-arctic-migrations`),
    neither one work anybody can do.

    Strict like `_is_decided_residue`: only that one value, at least one
    producer, and EVERY producer declared event-driven. An envelope with an
    undeclared producer still lists, because there the fix is a declaration.
    The row stays in the index and on its own page; only the view drops it.
    """
    if ent.kind is not Kind.ARTIFACT:
        return False
    if str(ent.state).strip().lower() != NO_CADENCE:
        return False
    components = _producers(ent, index)
    if not components:
        return False
    return all(
        str(c.detail.get("cadence") or "").strip().lower() == calendar_cadence.EVENT_DRIVEN
        for c in components
    )


def _is_missed_envelope_echo(ent: Entity, index: Index) -> bool:
    """Whether a RUN or ARTIFACT row only repeats that its check went MISSED
    (alpha-engine-config-I13097).

    A check envelope mints a Component, a Run and an Artifact from one publish
    (`adapters/checks_envelope.py`). When the check stops publishing, the
    component goes MISSED, and the same staleness turns the envelope artifact
    `stale` while the last run keeps its old verdict. The exception view then
    showed one dead producer as three rows. The component carries the run's
    status, summary and findings in its own detail, so it says all of it.

    Strict: the component must be MISSED, the run must share its as-of (it IS
    the component's latest report), and the artifact must be the envelope the
    component produces, graded `stale`. A run from an earlier publish, or a
    component MISSED for another reason, does not match. The rows stay in the
    index and on their own pages; only the view drops them (§4.3).
    """
    if ent.kind is Kind.RUN:
        for edge in index.related(ent.id):
            if edge.source != ent.id or edge.rel != "belongs-to":
                continue
            component = index.entity(edge.target)
            if (component is not None and component.kind is Kind.COMPONENT
                    and component.state is State.MISSED
                    and component.provenance.as_of == ent.provenance.as_of):
                return True
        return False
    if ent.kind is Kind.ARTIFACT and str(ent.state).strip().lower() == STALE:
        check_id = ent.detail.get("check_id")
        return any(c.id == check_id and c.state is State.MISSED
                   for c in _producers(ent, index))
    return False


def _is_alias_of_listed_parent(ent: Entity, index: Index) -> bool:
    """Whether a row is an alias that only repeats its parent's verdict
    (alpha-engine-config-I13097).

    An alias with no report of its own renders the PARENT's merged state and
    as-of (`detail.alias_state: "inherited"`, `index/graph.py::
    _apply_alias_inheritance`, alpha-engine-config-I8973). On the exception
    view that made one problem two rows — the parent and its pointer, same
    state, same as-of. Measured on the 2026-11-02 00:59Z snapshot: 9 of 103
    rows, each a second copy of a row already listed. `transparency_gap` and
    `staleness_honesty` already drop the same entities for the same reason.

    Strict: only the inherited shape, and only when the parent is a COMPONENT
    in the index and is itself an exception, so the problem still lists once.
    An alias that received its own report (the #8779 shape) keeps its own
    state and lists as before. The row stays in the index and on its own page;
    only the view drops it (§4.3), as `_is_component_echo` does.
    """
    if ent.kind is not Kind.COMPONENT or not _is_inherited_alias(ent):
        return False
    parent = index.entity(str(ent.detail.get("alias_of")))
    return (parent is not None and parent.kind is Kind.COMPONENT
            and is_exception(parent))


def landing_exceptions(index: Index) -> list[Entity]:
    """The §4.3 exception list: every non-HEALTHY row, minus a run that only
    echoes the component derived from it (alpha-engine-config-I8979), minus
    a run or artifact left behind by a component whose lifecycle is declared
    off (alpha-engine-config-I12830), minus an alias that only repeats a
    listed parent, and minus the last run and stale envelope of a MISSED check
    (both alpha-engine-config-I13097). The component row stays; its runs,
    artifacts and aliases are reachable from it by relation."""
    return [
        e for e in index.all()
        if is_exception(e)
        and not _is_component_echo(e, index)
        and not _is_decided_residue(e, index)
        and not _is_event_driven_envelope(e, index)
        and not _is_alias_of_listed_parent(e, index)
        and not _is_missed_envelope_echo(e, index)
    ]


def esc(s: object) -> str:
    return html.escape(str(s), quote=True)


def row(ent: Entity, columns: list[str] | None = None, label: str | None = None,
        links: Citations | None = None) -> str:
    """One row: id, state, then any declared field columns, then the rest of
    §5.1's four fields (source · as-of · evidence).

    ``columns`` names the declared fields a filtered list such as a dashboard
    shows, one column each, so its rows read without a click per row. Values
    are rendered by `format_value` alone, the same path as the entity page
    (§5.8): nothing here knows who emitted a field. ``links`` is the declared
    `citations:` block, so a cited issue in a text column is a link.
    """
    p = ent.provenance
    as_of = as_of_html(p.as_of)
    evidence = (
        f'<a href="{esc(p.evidence)}">evidence</a>' if p.evidence
        else '<em class="absent">no link</em>'
    )
    return (
        f'<tr class="state-{esc(ent.state_value)}">'
        f'<td><a href="{esc(path_for_entity(ent.kind, ent.id))}">{esc(label or ent.id)}</a></td>'
        f'<td><span class="chip">{esc(state_text(ent))}</span></td>'
        + "".join(f"<td>{cell}</td>" for cell in _field_cells(ent, columns or [], links))
        + f"<td>{esc(p.source)}</td>"
        f"<td>{as_of}</td>"
        f"<td>{evidence}</td>"
        "</tr>"
    )


def state_text(ent: Entity) -> str:
    """The state cell's text: the state, plus what the row's own source
    reported when a cross-claim comparison replaced it.

    `UNREGISTERED` replaces the reporting adapter's state, and that state can
    be the row's only staleness marker (a checks envelope past its cadence
    reads `MISSED`). Rendering it here is what lets §9.6 count the row as
    disclosed (alpha-engine-config-I12729): the marker is on the row, not only
    in the data.
    """
    reported = ent.detail.get(REPORTED_STATE_DETAIL)
    if isinstance(reported, str) and reported and reported != ent.state_value:
        return f"{ent.state_value} · reported {reported}"
    return ent.state_value


def render_now() -> datetime:
    """The instant a page is rendered; an as-of's age is measured from it.

    One function rather than `datetime.now` at each call site, so a test pins
    the clock in one place and every age on a page is read against one now.
    """
    return datetime.now(timezone.utc)


def _age_text(seconds: float) -> str:
    """How long ago, in the largest unit that still reads exactly enough."""
    if seconds < 60:
        return "under a minute ago"
    if seconds < 3600:
        return f"{int(seconds // 60)}m ago"
    if seconds < 48 * 3600:
        return f"{int(seconds // 3600)}h ago"
    return f"{int(seconds // 86400)}d ago"


def as_of_html(as_of: str | None, now: datetime | None = None) -> str:
    """An as-of a reader can take in at a glance (alpha-engine-config-I11805).

    A row's as-of used to print the source's raw stamp, for example
    `2026-10-27T03:55:12.481203+00:00`, so telling a fresh row from a
    week-old one meant doing date arithmetic per row. An instant that carries
    its offset now reads as UTC to the minute plus its age at render time:
    `2026-10-27 03:55Z · 7h ago`. The stamp exactly as the source wrote it
    stays in the `<time>` element's `datetime` and hover title, and the JSON
    representation carries it unchanged (§3.8), so nothing is lost.

    A stamp with no offset, a bare date, or anything unparseable renders
    verbatim: converting it would mean guessing a timezone (§2.3). A stamp
    after the render clock says so rather than reading as negative age. No
    stamp at all stays the declared absence it always was.
    """
    if not as_of:
        return '<em class="absent">no freshness stamp</em>'
    raw = str(as_of)
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        return esc(raw)
    if when.tzinfo is None:
        return esc(raw)
    utc = when.astimezone(timezone.utc)
    seconds = ((now or render_now()) - utc).total_seconds()
    if seconds < -60:
        age = f"{_age_text(-seconds).removesuffix(' ago')} ahead of now"
    else:
        age = _age_text(max(seconds, 0.0))
    return (f'<time datetime="{esc(raw)}" title="{esc(raw)}">'
            f'{utc:%Y-%m-%d %H:%M}Z · <span class="age">{esc(age)}</span></time>')


def _field_cells(ent: Entity, columns: list[str],
                 links: Citations | None = None) -> list[str]:
    by_name = {f.name: f for f in parse_fields(ent.detail.get("fields"))}
    out = []
    for name in columns:
        f = by_name.get(name)
        if f is None:
            out.append('<em class="absent">—</em>')
        else:
            out.append(_value_html(f, by_name, links=links))
    return out


def _value_html(f: Field, by_name: dict[str, Field], with_unit: bool = True,
                links: Citations | None = None) -> str:
    """A field's rendered value; a part-of-whole field adds a bar (I11805).

    The bar is a native `<progress>` capped at the whole, with the numbers and
    percentage beside it in text, so nothing is carried by length alone
    (§5.7). It is uncoloured: `of` declares a relation, not a baseline, and
    §5.4 colours only a declared baseline.

    Everything else is text a reader should be able to click through
    (alpha-engine-config-I11805): a `render: link` field is one link, read as
    its citation when it points at a declared repository's issue or pull
    request, and any other value links its bare URLs and declared citations
    (``repo-I12``, ``repo#12``, ``repo-PR34``). Numbers never match either.
    """
    from . import markdown

    unit = f" {esc(f.unit)}" if f.unit and with_unit else ""
    if f.render is Render.TIMESERIES:
        chart = _timeseries_html(f, by_name.get(f.of or ""))
        if chart is not None:
            return chart
    pair = part_of_whole(f, by_name.get(f.of or ""))
    if pair is None:
        if f.render is Render.LINK and isinstance(f.value, str):
            return markdown.link_value(f.value, links) + unit
        return markdown.link_text(format_value(f), links) + unit
    value, whole = pair
    whole_txt = esc(format_value(by_name[f.of]))  # type: ignore[index]
    if whole <= 0:
        pct_txt = "no budget" if value <= 0 else "over a zero budget"
        bar_value, bar_max = (1, 1) if value > 0 else (0, 1)
    else:
        pct = value / whole
        pct_txt = f"{pct:.0%}" + (" — over" if pct > 1 else "")
        bar_value, bar_max = min(value, whole), whole
    return (f'<progress value="{bar_value:g}" max="{bar_max:g}"></progress> '
            f"{esc(format_value(f))} / {whole_txt}{unit} ({esc(pct_txt)})")


#: Inline chart geometry (viewBox units; the SVG scales with its CSS width).
_CHART_W, _CHART_H, _CHART_PAD = 240.0, 64.0, 2.0


def _num(v: float) -> str:
    return f"{v:.4g}"


def _chart_data(key: str, labels: list[str], series: list[dict], unit: str) -> str:
    """The `data-chart` attribute an inline chart SVG carries for `/charts.js`
    (alpha-engine-config-I12783, plan §3): the same points the SVG draws, at
    full precision, so the interactive layer reads exact values from the page
    itself rather than re-parsing the 4-significant-figure `<title>`s.

    Each series is ``{"label", "kind": "bar" | "line" | "trace" | "inset",
    "values"}`` (a trace is one line of an overlay, in its own colour token;
    an inset is a part of the bars before it, drawn inside them) with one
    value per label; ``None`` is a gap (not measured), never zero, exactly as
    the SVG leaves it out. A ``"sparse": true`` series holds only its own
    points, so its ``None`` means "another series' point", not a gap. A
    non-finite number is a gap too, because JSON cannot carry it. The page reads completely without this: it is consumed
    only by script, and the SVG and its summary text stay the fallback.
    """
    import math

    from . import json as render_json

    def finite(v: object) -> float | None:
        return v if isinstance(v, (int, float)) and math.isfinite(v) else None

    payload = {"key": key, "unit": unit, "labels": labels,
               "series": [{**s, "values": [finite(v) for v in s["values"]]}
                          for s in series]}
    return f' data-chart="{esc(render_json.dumps(payload))}"'


def _timeseries_html(f: Field, whole: Field | None,
                     marks: tuple[tuple[int, str], ...] = ()) -> str | None:
    """A `timeseries` field as an inline SVG bar chart, or None for no shape.

    Generic over the field's shape (`series_points`), never over who emitted
    it (§5.8). A field declared `of` a numeric sibling draws that sibling as a
    dashed reference line across the chart — the same relation `of` declares
    for a scalar (spend `of` budget), drawn as a line because each point is
    measured against it.

    Uncoloured on purpose, like the part-of-whole bar: `of` is a relation, not
    a declared baseline, so it earns no verdict colour (§5.4). Nothing is
    carried by length alone (§5.7): the SVG has a `<title>` per bar and the
    span, latest, peak and reference value are printed beside it in text,
    with how many points sit above the reference.

    ``marks`` are (point index, title) event marks — a declared chart
    annotation (alpha-engine-config-I12784) — drawn as a thin vertical line
    through that point's slot, uncoloured for the same reason. The caller
    lists every mark in text under the chart; the line is only where it is.
    """
    points = series_points(f.value)
    if not points:
        return None
    ys = [y for _, y in points if y is not None]
    ref = None
    if whole is not None and isinstance(whole.value, (int, float)) \
            and not isinstance(whole.value, bool):
        ref = float(whole.value)
    unit = f" {f.unit}" if f.unit else ""
    lo = min([0.0, *ys, *([ref] if ref is not None else [])])
    hi = max([0.0, *ys, *([ref] if ref is not None else [])])
    span = (hi - lo) or 1.0
    inner_h = _CHART_H - 2 * _CHART_PAD

    def y_at(v: float) -> float:
        return _CHART_PAD + (hi - v) / span * inner_h

    slot = (_CHART_W - 2 * _CHART_PAD) / len(points)
    bar_w = max(slot * 0.8, 0.5)
    zero = y_at(0.0)
    bars = []
    for i, (label, y) in enumerate(points):
        if y is None:
            continue  # a gap: the point was not measured, which is not zero
        x = _CHART_PAD + i * slot + (slot - bar_w) / 2
        top, bottom = sorted((y_at(y), zero))
        bars.append(
            f'<rect x="{x:.2f}" y="{top:.2f}" width="{bar_w:.2f}" '
            f'height="{max(bottom - top, 0.5):.2f}">'
            f"<title>{esc(label)}: {esc(_num(y))}{esc(unit)}</title></rect>"
        )
    line = ""
    if ref is not None:
        ry = y_at(ref)
        line = (f'<line class="ts-ref" x1="0" x2="{_CHART_W:g}" y1="{ry:.2f}" '
                f'y2="{ry:.2f}"><title>{esc(whole.name)}: '  # type: ignore[union-attr]
                f"{esc(_num(ref))}{esc(unit)}</title></line>")
    summary = [f"{len(points)} points, {points[0][0]} – {points[-1][0]}"]
    if ys:
        latest = next(y for _, y in reversed(points) if y is not None)
        summary += [f"latest {_num(latest)}{unit}", f"peak {_num(max(ys))}{unit}"]
    else:
        summary.append("no measured point")
    if ref is not None:
        above = sum(1 for y in ys if y > ref)
        summary.append(f"{whole.name} {_num(ref)}{unit} "  # type: ignore[union-attr]
                       f"({above} of {len(ys)} above)")
    ticks = _mark_ticks(marks, len(points))
    if ticks:
        summary.append(f"{len(ticks)} event mark{'s' if len(ticks) != 1 else ''}")
    text = " · ".join(summary)
    data = _chart_data(f.name, [label for label, _ in points], [
        {"label": f.name, "kind": "bar", "values": [y for _, y in points]},
        *([{"label": whole.name, "kind": "line",  # type: ignore[union-attr]
            "values": [ref] * len(points)}] if ref is not None else []),
    ], f.unit or "")
    return (
        f'<svg class="ts-chart"{data} viewBox="0 0 {_CHART_W:g} {_CHART_H:g}" '
        f'preserveAspectRatio="none" role="img" aria-label="{esc(text)}">'
        f"<title>{esc(f.name)}: {esc(text)}</title>"
        + "".join(bars) + line + "".join(ticks)
        + f'</svg><br><small class="ts-summary">{esc(text)}</small>'
    )


def _mark_ticks(marks: tuple[tuple[int, str], ...], n: int) -> list[str]:
    """Event marks as thin vertical lines through their point's slot, one per
    mark inside the chart's ``n`` points (alpha-engine-config-I12784)."""
    slot = (_CHART_W - 2 * _CHART_PAD) / max(n, 1)
    ticks = []
    for i, title in marks:
        if 0 <= i < n:
            mx = _CHART_PAD + i * slot + slot / 2
            ticks.append(
                f'<line class="ts-mark" x1="{mx:.2f}" x2="{mx:.2f}" y1="0" '
                f'y2="{_CHART_H:g}" stroke="currentColor" stroke-width="0.6" '
                f'stroke-dasharray="1 2">'
                f"<title>{esc(title)}</title></line>")
    return ticks


def _overlay_html(labels: list[str], series: list[dict], unit: str | None,
                  key: str, marks: tuple[tuple[int, str], ...] = ()) -> str:
    """Several series of one row on one axis, each a line in its own colour
    token (alpha-engine-config-I12798: a return beside its benchmarks).

    A ``None`` value is a gap: the line breaks there and is never bridged, and
    a point with no neighbour is drawn as a short tick so it is not lost. Each
    series' latest value is printed in the legend beside its colour, so
    nothing is carried by colour or position alone (§5.7). A horizontal rule
    marks zero when the values cross it. Uncoloured as a verdict: the colours
    tell series apart and say nothing about good or bad (§5.4)."""
    n = len(labels)
    u = f" {unit}" if unit else ""
    ys = [v for s in series for v in s["values"] if v is not None]
    lo, hi = min([0.0, *ys]), max([0.0, *ys])
    span = (hi - lo) or 1.0
    inner_h = _CHART_H - 2 * _CHART_PAD
    slot = (_CHART_W - 2 * _CHART_PAD) / max(n, 1)

    def x_at(i: int) -> float:
        return _CHART_PAD + i * slot + slot / 2

    def y_at(v: float) -> float:
        return _CHART_PAD + (hi - v) / span * inner_h

    paths, legend, summary = [], [], [f"{n} points, {labels[0]} – {labels[-1]}"]
    for k, s in enumerate(series, start=1):
        runs: list[list[tuple[float, float]]] = [[]]
        for i, v in enumerate(s["values"]):
            if v is None:
                if runs[-1]:
                    runs.append([])
                continue
            runs[-1].append((x_at(i), y_at(v)))
        d = []
        for run in (r for r in runs if r):
            if len(run) == 1:
                (x, y), half = run[0], max(slot * 0.3, 0.5)
                d.append(f"M{x - half:.2f} {y:.2f}L{x + half:.2f} {y:.2f}")
            else:
                d.append("M" + "L".join(f"{x:.2f} {y:.2f}" for x, y in run))
        measured = [(labels[i], v) for i, v in enumerate(s["values"]) if v is not None]
        if measured:
            at, latest = measured[-1]
            said = f"{s['field']} {_num(latest)}{u} at {at}"
        else:
            said = f"{s['field']}: no measured point"
        summary.append(said)
        if d:
            paths.append(f'<path class="ts-trace ts-trace-{k}" d="{"".join(d)}">'
                         f"<title>{esc(said)}</title></path>")
        legend.append(f'<li><span class="ts-swatch ts-trace-{k}" aria-hidden="true"></span>'
                      f"{esc(said)}</li>")
    zero = ""
    if lo < 0 < hi:
        zy = y_at(0.0)
        zero = (f'<line class="ts-zero" x1="0" x2="{_CHART_W:g}" y1="{zy:.2f}" '
                f'y2="{zy:.2f}"><title>0{esc(u)}</title></line>')
    ticks = _mark_ticks(marks, n)
    if ticks:
        summary.append(f"{len(ticks)} event mark{'s' if len(ticks) != 1 else ''}")
    text = " · ".join(summary)
    data = _chart_data(key, list(labels), [
        {"label": s["field"], "kind": "trace", "values": s["values"]} for s in series
    ], unit or "")
    return (
        f'<svg class="ts-chart ts-overlay"{data} viewBox="0 0 {_CHART_W:g} {_CHART_H:g}" '
        f'preserveAspectRatio="none" role="img" aria-label="{esc(text)}">'
        f"<title>{esc(text)}</title>"
        + zero + "".join(paths) + "".join(ticks)
        + f'</svg><ul class="ts-legend">{"".join(legend)}</ul>'
    )


def _field_columns(entities: list[Entity]) -> list[str]:
    """The declared fields a list shows as columns, in DECLARATION order.

    Declaration order is the author's priority (a SEV and a summary first, the
    detail after), so the union of every row's names keeps first-seen order
    rather than the alphabetical order `parse` keeps for the entity page.
    `question` is the pane's own question, the same on every row, so it stays
    on the entity page rather than taking a column.
    """
    seen: dict[str, None] = {}
    for e in entities:
        raw = e.detail.get("fields")
        if isinstance(raw, dict):
            for n in raw:
                if str(n) != "question":
                    seen.setdefault(str(n), None)
    return list(seen)


def _table(entities: list[Entity], with_fields: bool = False,
           labels: dict[str, str] | None = None,
           links: Citations | None = None, empty: str | None = None) -> str:
    if not entities:
        # Absence renders as itself — an empty state is a rendered fact, not
        # a blank region (§5.5). `empty` names WHY it is empty when the caller
        # knows (a filter, a window, a page past the end): "the source
        # reported none" is only true when the source did (I11805).
        return f'<p class="absent">{esc(empty or EMPTY_SOURCE)}</p>'
    columns = _field_columns(entities) if with_fields else []
    labels = labels or {}
    rows = "".join(row(e, columns, labels.get(e.id), links) for e in entities)
    return (
        "<table><thead><tr>"
        "<th>id</th><th>state</th>"
        + "".join(f"<th>{esc(c)}</th>" for c in columns)
        + "<th>source</th><th>as-of</th><th>evidence</th>"
        + f"</tr></thead><tbody>{rows}</tbody></table>"
    )


def _grouped_tables(entities: list[Entity],
                    labels: dict[str, str] | None = None,
                    links: Citations | None = None,
                    empty: str | None = None) -> str:
    """One table per source when the rows come from more than one (I11805).

    A dashboard is a pane filter, so it can gather rows from several sources
    that declare different fields (spend per provider, CI minutes, the Claude
    plan). One table over all of them is the union of every source's columns,
    and most cells read "—". A table per source shows only that source's own
    fields. Order is kept: groups follow the first row of each, and the list is
    already not-healthy first, so the group needing attention leads.
    """
    if not any(e.detail.get("fields") for e in entities):
        return _table(entities, labels=labels, empty=empty)
    groups: dict[str, list[Entity]] = {}
    for e in entities:
        groups.setdefault(e.provenance.source or "", []).append(e)
    if len(groups) == 1:
        return _table(entities, with_fields=True, labels=labels, links=links)
    parts = []
    for source, rows in groups.items():
        not_healthy = sum(1 for e in rows if is_exception(e))
        note = f" · {not_healthy} not healthy" if not_healthy else ""
        heading = _group_question(rows) or source or "no source"
        parts.append(
            f'<h2 class="list-group">{esc(heading)}</h2>'
            f'<p class="list-summary">{len(rows)} rows{note} · {esc(source)}</p>'
            + _table(rows, with_fields=any(e.detail.get("fields") for e in rows),
                     labels=labels, links=links)
        )
    return "\n".join(parts)


def _group_question(rows: list[Entity]) -> str | None:
    """The question a group's rows answer, when they all declare the same one.

    A pane fragment stamps its question on every row it emits (§4.4), so a
    group from one fragment can be headed by what it answers rather than by an
    artifact path.
    """
    questions = set()
    for e in rows:
        raw = e.detail.get("fields")
        q = raw.get("question") if isinstance(raw, dict) else None
        if isinstance(q, dict):
            q = q.get("value")
        questions.add(q if isinstance(q, str) and q else None)
    return questions.pop() if len(questions) == 1 else None


def fields_section(ent: Entity, links: Citations | None = None) -> str:
    """A module's own data, rendered from its descriptors alone (§5.8).

    Nothing below branches on WHO emitted the field. That is the whole claim:
    the console renders data from a module it has never heard of, and the moment
    this function grows a check for a component id, a repo or a domain it has
    become the per-module rendering path §5.8 forbids.
    """
    declared = parse_fields(ent.detail.get("fields"))
    if not declared:
        return ""
    undeclared = [f for f in declared if not f.declared]
    by_name = {f.name: f for f in declared}
    rows = "".join(_field_row(f, by_name, links) for f in declared)
    # §5.8: an undeclared field renders opaque and is COUNTED. A dropped field
    # is a fact the emitter believes is on the surface and is not, and it fails
    # on their side of a boundary they cannot see.
    note = (
        f'<p class="absent">{len(undeclared)} of {len(declared)} fields are not '
        "fully declared — rendered opaque rather than dropped (§5.8)</p>"
        if undeclared else ""
    )
    return (
        "<h2>declared fields</h2>"
        f"{note}"
        "<table><thead><tr><th>field</th><th>value</th><th>unit</th>"
        "<th>baseline</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _field_row(f: Field, by_name: dict[str, Field] | None = None,
               links: Citations | None = None) -> str:
    """One field. Colour appears only where a baseline was declared (§5.4)."""
    unit = esc(f.unit) if f.unit else '<em class="absent">no unit</em>'
    if f.comparable:
        baseline = esc(f.baseline)
        css = "field-comparable"
    elif f.baseline_declared:
        # An explicitly declared absence of baseline. §5.4: the number is
        # telemetry, not a verdict — plain, uncoloured, unlabelled by quality.
        baseline = '<em class="absent">none declared — rendered as telemetry</em>'
        css = "field-telemetry"
    else:
        baseline = '<em class="absent">not stated</em>'
        css = "field-telemetry"
    defect = (
        f'<br><small class="absent">{esc(f.defect)}</small>' if f.defect else ""
    )
    return (
        f'<tr class="{css} render-{esc(f.render.value)}">'
        f"<td>{esc(f.name)}{defect}</td>"
        f"<td>{_value_html(f, by_name or {}, with_unit=False, links=links)}</td>"
        f"<td>{unit}</td><td>{baseline}</td></tr>"
    )


def _claims_section(ent: Entity) -> str:
    """What several sources said about this entity, and who won (§2.5).

    Both halves are rendered on purpose. The winners answer §5.1's "how does
    this row know what it claims", per field rather than once. The losers are
    the half a merge normally destroys — "systemd says this unit is masked" is
    worth reading next to "the registry says it is in service", and a surface
    that shows only the verdict cannot be checked by the person reading it.
    """
    if not ent.field_sources and not ent.superseded and not ent.conflicts:
        return ""
    won = "".join(
        f"<tr><td>{esc(f)}</td><td>{esc(p.source)}</td>"
        f'<td>{esc(p.as_of) if p.as_of else "<em>no stamp</em>"}</td></tr>'
        for f, p in sorted(ent.field_sources.items())
    )
    lost = "".join(
        f"<li>{esc(f)} = <code>{esc(_value_of(v))}</code> "
        f"<small>from {esc(p.source)}</small></li>"
        for f, v, p in ent.superseded
    ) or '<li class="absent">nothing superseded — one source supplied this row</li>'
    conflict = (
        f'<p class="state-DEGRADED">unresolved disagreement on: '
        f'{esc(", ".join(ent.conflicts))} — two sources of equal standing '
        f"disagree, and neither is authoritative over the other (§2.5)</p>"
        if ent.conflicts else ""
    )
    return (
        "<h2>claims</h2>"
        f"{conflict}"
        "<table><thead><tr><th>field</th><th>source</th><th>as-of</th></tr></thead>"
        f"<tbody>{won}</tbody></table>"
        f"<h3>superseded</h3><ul>{lost}</ul>"
    )


#: The finding columns that carry a row's own state, in the order one is
#: chosen when a row has several. Rows are ordered worst first only on these.
_FINDING_STATE_COLUMNS = ("state", "status", "severity")


def _finding_columns(rows: list[dict]) -> list[str]:
    """Every column any row carries: `key` first, then its state column, then
    the rest in the order the emitter first wrote them."""
    seen: list[str] = []
    for r in rows:
        for k in r:
            if k not in seen:
                seen.append(k)
    lead = [c for c in ("key",) if c in seen]
    state = [c for c in _FINDING_STATE_COLUMNS if c in seen][:1]
    return lead + state + [c for c in seen if c not in lead + state]


def _finding_rank(row: dict, column: str | None) -> tuple:
    """Worst first on a declared state column (`state_rank`, I11805); a row
    without one keeps the emitter's order, after the rows that have one."""
    value = row.get(column) if column else None
    if value is None or value == "":
        return (5, 0, "")
    text = str(value)
    if text.upper() in _STATE_VALUES:
        return state_rank(text.upper())
    # An envelope-vocabulary word ranks by the state the adapter maps it to
    # (`error` the worst, `ok` the healthy end), so an emitter's own words
    # sort honestly; any other word sorts by `state_rank`'s own rule.
    return state_rank(_ENVELOPE_WORDS.get(text.lower(), text))


_STATE_VALUES = frozenset(s.value for s in State)
_ENVELOPE_WORDS = {"error": State.FAILED.value, "attention": State.DEGRADED.value,
                   "ok": State.HEALTHY.value}


def _cell_text(value: object) -> str:
    """A finding cell as one line: a list joins, a mapping reads `k=v`."""
    if isinstance(value, dict):
        return ", ".join(f"{k}={_cell_text(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return ", ".join(_cell_text(v) for v in value) or "(none)"
    return str(value)


def findings_section(ent: Entity) -> str:
    """The rows behind a check's finding count (alpha-engine-config-I12535).

    Rendered from the rows alone, like `fields_section`: nothing below knows
    which check wrote them, so an account registry's one row per account and
    any other check's rows read the same way. A cell the emitter did not write
    renders as not stated, never blank and never guessed. The count line names
    every row: shown here, plus any the adapter did not carry.
    """
    if "findings" not in ent.detail:
        return ""
    rows = [r for r in ent.detail.get("findings") or [] if isinstance(r, dict)]
    total = ent.detail.get("findings_count")
    total = total if isinstance(total, int) and total >= len(rows) else len(rows)
    if total == 0:
        return ('<h2>findings</h2><p class="absent">No findings — the check '
                "reported none.</p>")
    columns = _finding_columns(rows)
    state_col = next((c for c in _FINDING_STATE_COLUMNS if c in columns), None)
    ordered = sorted(rows, key=lambda r: _finding_rank(r, state_col))
    parts = [f"showing {len(rows)} of {total} findings"]
    if total > len(rows):
        parts.append(f"{total - len(rows)} not carried into the index — "
                     "the check's own output lists them")
    counts = ""
    if state_col:
        tally: dict[str, int] = {}
        for r in rows:
            v = r.get(state_col)
            key = "not stated" if v in (None, "") else str(v)
            tally[key] = tally.get(key, 0) + 1
        order = sorted(tally, key=lambda k: _finding_rank({state_col: k}, state_col))
        counts = " · " + " · ".join(
            f'<span class="state-{esc(k)}">{tally[k]} {esc(k)}</span>' for k in order)
    head = "".join(f"<th>{esc(c)}</th>" for c in columns)
    body = "".join(
        "<tr>" + "".join(
            '<td><em class="absent">not stated</em></td>'
            if r.get(c) is None or r.get(c) == ""
            else (f'<td class="state-{esc(r[c])}">{esc(r[c])}</td>'
                  if c == state_col else f"<td>{esc(_cell_text(r[c]))}</td>")
            for c in columns
        ) + "</tr>"
        for r in ordered
    )
    return (
        "<h2>findings</h2>"
        f'<p class="list-shown">{esc(" · ".join(parts))}{counts}</p>'
        f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
    )


def _source_findings_section(ent: Entity) -> str:
    """Render a driver's named unavailable result rather than hiding it in detail."""
    findings = [
        (name, value) for name, value in ent.detail.items()
        if name.endswith("_source") and isinstance(value, dict)
    ]
    if not findings:
        return ""
    items = "".join(
        f"<li>{esc(name)}: {esc(value.get('condition', 'unavailable'))}</li>"
        for name, value in findings
    )
    return f"<h2>source findings</h2><ul>{items}</ul>"


def _value_of(value: object) -> str:
    return value.value if isinstance(value, State) else str(value)


def entity_page(index: Index, ent: Entity, all_runs: bool = False) -> str:
    """Everything known about one thing, including its relations (§4.1)."""
    # A declared label heads the page; the id stays in the breadcrumb and the
    # row below it, so the identifier is never hidden by the name.
    label = ent.detail.get(LABEL_DETAIL)
    heading = label if isinstance(label, str) and label else ent.id
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{esc(heading)} · {esc(ent.kind.value)}</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; <a href="/{esc(ent.kind.route)}">{esc(ent.kind.value)}</a> &rsaquo; {esc(ent.id)}</nav>
<h1>{esc(heading)}</h1>
{index_freshness(index)}
<p class="state-{esc(ent.state_value)}">state: {esc(state_text(ent))}</p>
{_entity_links(ent)}
{_table([ent])}
{document_section(ent, citations.declared(index))}
{relations_section(index, ent, all_runs)}
{fields_section(ent, citations.declared(index))}
{findings_section(ent)}
{_source_findings_section(ent)}
{_claims_section(ent)}
</body></html>"""


def _entity_links(ent: Entity) -> str:
    """Where to go from an entity page: its history, and why it is here (§3.9).

    History is offered only where a source declares retained history; offering
    a link that always answers "unavailable" would be a dead end. The doctor
    link is always there: it is the question a reader asks of any row.
    """
    links = []
    if ent.detail.get("history_retention_hours"):
        links.append(f'<a href="/history/{esc(ent.kind.route)}/{esc(ent.id)}">history</a>')
    links.append(f'<a href="/doctor/{esc(ent.id)}">doctor: why is this here?</a>')
    return '<p class="entity-links">' + " · ".join(links) + "</p>"


def relations_section(index: Index, ent: Entity, all_runs: bool = False) -> str:
    """An entity's relations, one table per predicate (I11805).

    Each related row shows its state, source and as-of, and is named by its
    job or declared label rather than its id. A group opens with a count by
    state, rows that are not healthy come first, and a job's runs fold to its
    newest run per state unless the URL says `runs=all`: a component's page
    used to list every run it ever had as a bare `job@timestamp` link, with no
    state, so the one failure among a hundred healthy runs could not be seen.
    The fold is declared on the page and the link to every run sits beside
    it. The rows come from `render.json.relation_groups`, which the JSON
    representation reads too (§3.8).
    """
    from ..server.router import RUNS_PARAM
    from .json import relation_groups

    groups = relation_groups(index, ent, all_runs=all_runs)
    if not groups:
        return '<h2>relations</h2><p class="absent">no relations</p>'
    here = path_for_entity(ent.kind, ent.id)
    toggle = ""
    if all_runs:
        toggle = (f'<p>every related run · <a href="{esc(here)}">'
                  "show newest run per job and state</a></p>")
    elif any(len(g.rows) < g.related for g in groups):
        toggle = (f'<p>newest run per job and state · <a href="'
                  f'{esc(here)}?{RUNS_PARAM}=all">show every run</a></p>')
    parts = []
    for g in groups:
        counts = " · ".join(
            f'<span class="state-{esc(state)}">{n} {esc(state)}</span>'
            for state, n in g.summary.items()
        ) or '<span class="absent">no rows in the index</span>'
        folded = f" (from {g.related} related)" if len(g.rows) < g.related else ""
        missing = ""
        if g.unresolved:
            items = "".join(f"<li>{esc(i)}</li>" for i in g.unresolved)
            missing = (f'<p class="absent">{len(g.unresolved)} not in the index:</p>'
                       f"<ul>{items}</ul>")
        table = _table(g.rows, labels=_with_run_counts(g.labels, g.runs)) if g.rows else ""
        parts.append(
            f'<h3 class="list-group">{esc(g.rel)}</h3>'
            f'<p class="list-summary">{len(g.rows)} rows{folded} · {counts}</p>'
            f"{table}{missing}"
        )
    return "<h2>relations</h2>" + toggle + "".join(parts)


def _with_run_counts(labels: dict[str, str], runs: dict[str, int]) -> dict[str, str]:
    """Labels with how many runs a folded row stands for, e.g. `job (3 runs)`."""
    out = dict(labels)
    for rid, n in runs.items():
        if n > 1:
            out[rid] = f"{out.get(rid, rid)} ({n} runs)"
    return out


#: The windows the history page offers as links; the URL carries the choice
#: (`?window_hours=N`, §3.2), so a pasted link reproduces the view cold.
HISTORY_WINDOWS: tuple[tuple[int, str], ...] = ((24, "24h"), (168, "7d"), (720, "30d"))


def _entity_heading(ent: Entity) -> str:
    """The name a page shows for an entity: its declared label, else its id."""
    label = ent.detail.get(LABEL_DETAIL)
    return label if isinstance(label, str) and label else ent.id


def _history_cell(value: object, column: str = "",
                  now: datetime | None = None) -> str:
    if value in (None, ""):
        return '<td><em class="absent">none</em></td>'
    if column == "as_of":
        # The same reading as every row's as-of cell: UTC to the minute and
        # its age, with the source's stamp kept in the hover title (I11805).
        return f"<td>{as_of_html(str(value), now)}</td>"
    return f"<td>{esc(value)}</td>"


def _history_table(points: list[dict], now: datetime | None = None) -> str:
    """Retained observations as a table, oldest first, not a dict per line.

    `as_of` leads; every other key a source retained is a column, in the order
    first seen, so nothing a source recorded is dropped (§5.8: this path knows
    nothing about who emitted the point).
    """
    columns = ["as_of"]
    for point in points:
        for key in point:
            if key not in columns:
                columns.append(key)
    head = "".join(f"<th>{esc(c)}</th>" for c in columns)
    body = "".join(
        "<tr>" + "".join(_history_cell(p.get(c), c, now) for c in columns) + "</tr>"
        for p in points
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def history_page(index: Index, ent: Entity, window_hours: int,
                 now: datetime | None = None) -> str:
    """What a source retained about one entity over a window.

    Reads like the entity page it hangs off (alpha-engine-config-I11805): a
    breadcrumb back to the list and the entity, the entity's declared name, its
    current state, and each retained observation as a table row. The window
    choices are links, so the view needs no client state (§3.2).
    """
    from ..history import query as history_query
    result = history_query(ent, window_hours, now=now)
    here = f"/history/{ent.kind.route}/{ent.id}"
    entity_href = path_for_entity(ent.kind, ent.id)
    windows = " · ".join(
        f"<strong>{esc(name)}</strong>" if hours == window_hours
        else f'<a href="{esc(here)}?window_hours={hours}">{esc(name)}</a>'
        for hours, name in HISTORY_WINDOWS
    )
    if not result["available"]:
        body = f'<p class="absent">history unavailable — {esc(result["reason"])}</p>'
    else:
        bound = (f' requested {result["requested_hours"]}h, bounded to {result["effective_hours"]}h by source retention'
                 if result["bounded"] else f' {result["effective_hours"]}h retained window')
        # history.query() returns a free-form result dict (dict[str, object]); "points" is its list of observation dicts.
        points = cast("list[dict[str, object]]", result["points"])
        count = len(points)
        table = (_history_table(points, now) if count
                 else '<p class="absent">no observations in this retained window</p>')
        body = (f'<p>history window:{esc(bound)} · {count} observation{"" if count == 1 else "s"}'
                f'</p><p>window: {windows}</p>{table}')
    heading = _entity_heading(ent)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>history · {esc(heading)}</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; <a href="/{esc(ent.kind.route)}">{esc(ent.kind.value)}</a> &rsaquo; <a href="{esc(entity_href)}">{esc(ent.id)}</a> &rsaquo; history</nav>
<h1>history: {esc(heading)}</h1>
<p class="state-{esc(ent.state_value)}">state now: {esc(ent.state_value)} · <a href="{esc(entity_href)}">back to {esc(ent.kind.value)}</a></p>
{index_freshness(index)}{body}
</body></html>"""

def list_page(index: Index, kind: Kind, facets: dict[str, str], page: int = 1,
              all_runs: bool = False, days: int | None = None,
              days_all: bool = False) -> str:
    """A filtered list — the facets are in the URL, so this reproduces cold (§3.4)."""
    # One filter-collapse-order implementation, shared with the JSON
    # representation (§3.8: the same query, both renderings) —
    # `render.json.list_rows`, alpha-engine-config-I7107 / I11805.
    from ..server.router import ALL_DAYS, DAYS_PARAM, RUNS_PARAM, Resolved
    from .json import list_rows

    listing = list_rows(index, Resolved(view="list", kind=kind, facets=facets,
                                        page=page, all_runs=all_runs,
                                        days=days, days_all=days_all))
    entities = listing.rows
    start = (page - 1) * PAGE_SIZE
    visible = entities[start:start + PAGE_SIZE]
    shown = _shown_line(kind, facets, listing, page, len(visible))
    summary = _state_counts(listing.summary)
    noun = "jobs" if listing.collapsed else f"{kind.value}s"
    summary_line = f'<p class="list-summary">{len(entities)} {noun} · {summary}</p>'
    toggle = ""
    url_state = dict(facets)
    if listing.dated:
        toggle = _window_line(kind, facets, listing)
        if days_all:
            url_state[DAYS_PARAM] = ALL_DAYS
        elif days:
            url_state[DAYS_PARAM] = str(days)
    elif kind is Kind.RUN:
        if listing.collapsed:
            toggle = (f'<p>newest run per job — {len(entities)} jobs from '
                      f'{listing.filtered_runs} runs · <a href="'
                      f'{esc(path_for_list(kind, {**facets, RUNS_PARAM: "all"}))}">'
                      "show every run</a></p>")
        else:
            url_state[RUNS_PARAM] = "all"
            toggle = (f'<p>every run · <a href="{esc(path_for_list(kind, facets))}">'
                      "show newest run per job</a></p>")
    title = f"{kind.value}s"
    table = _grouped_tables(visible, labels=listing.labels,
                            links=citations.declared(index),
                            empty=_empty_line(kind, facets, listing, page))
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{esc(title)}</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; {esc(title)}</nav>
<h1>{esc(title)}</h1>
{index_freshness(index)}{summary_line}{toggle}{_pane_planner(index, facets)}{shown}
{table}
{_pager(kind, url_state, page, len(entities))}
</body></html>"""


#: Rows per list page, the same slice the JSON representation takes.
PAGE_SIZE = 50

#: The empty state when nothing narrowed the list: the sources reported no row.
EMPTY_SOURCE = "No entities — the source reported none."


def _filter_text(facets: dict[str, str]) -> str:
    """The filter as the URL states it, so the line names what was applied."""
    return ", ".join(f"{k}={v}" for k, v in facets.items())


def _shown_line(kind: Kind, facets: dict[str, str], listing: "JsonListing", page: int,
                visible: int) -> str:
    """What this page shows, out of what, and where the rest went (I11805).

    The parts add up to the denominator, which is every row of the kind (the
    JSON `of`, §3.8): the rows on this page, the rows the filter hid, the runs
    folded into their job's newest, the rows outside a dated window, and the
    rows on other pages. A reader can check the line against itself.
    """
    rows = len(listing.rows)
    pages = max(1, -(-rows // PAGE_SIZE))
    parts = [f"showing {visible} of {listing.total} {kind.value}s"]
    if facets:
        parts.append(f"{listing.total - listing.filtered_runs} hidden by filter "
                     f"{_filter_text(facets)}")
    if listing.collapsed and listing.filtered_runs > rows:
        parts.append(f"{listing.filtered_runs - rows} older runs folded into their job")
    if listing.dated and listing.outside:
        parts.append(f"{listing.outside} outside the window")
    if rows > visible:
        parts.append(f"{rows - visible} on other pages")
    parts.append(f"page {page} of {pages}")
    return f'<p class="list-shown">{esc(" · ".join(parts))}</p>'


def _empty_line(kind: Kind, facets: dict[str, str], listing: "JsonListing", page: int) -> str:
    """Why a list page has no rows — the source, the filter, the window or
    the page number — so an empty filter never reads as an empty source."""
    noun = f"{kind.value}s"
    if listing.total == 0:
        return EMPTY_SOURCE
    if facets and listing.filtered_runs == 0:
        return (f"No {noun} match the filter {_filter_text(facets)} — it matched "
                f"none of the {listing.total} {noun} the sources reported.")
    if not listing.rows:
        return (f"No {noun} in this window — the {listing.filtered_runs} that "
                "match are older or undated; the archive link above lists them.")
    pages = max(1, -(-len(listing.rows) // PAGE_SIZE))
    return (f"No rows on page {page} — this list has {len(listing.rows)} rows "
            f"on {pages} page{'' if pages == 1 else 's'}.")


def _window_line(kind: Kind, facets: dict[str, str], listing: "JsonListing") -> str:
    """What a dated list shows, and the one link to the other view (§3.4).

    The window view links to the archive of every row; the archive links back
    to the window the rows declare. Both are plain URLs, so either can be
    pasted into an issue and reproduces cold (§3.2).
    """
    from ..server.router import ALL_DAYS, DAYS_PARAM

    noun = f"{kind.value}s"
    if listing.window_days is not None:
        archive = path_for_list(kind, {**facets, DAYS_PARAM: ALL_DAYS})
        outside = (f" · {listing.outside} older or undated not shown"
                   if listing.outside else "")
        return (f'<p class="list-window">past {listing.window_days} days, newest first'
                f' — {len(listing.rows)} of {listing.filtered_runs} {esc(noun)}{outside}'
                f' · <a href="{esc(archive)}">archive: every {esc(kind.value)} '
                f'({listing.filtered_runs})</a></p>')
    back = path_for_list(kind, facets)
    back_text = (f"past {listing.declared_window} days" if listing.declared_window
                 else "default view")
    return (f'<p class="list-window">archive: every {esc(kind.value)}, newest first'
            f' — {len(listing.rows)} {esc(noun)} · <a href="{esc(back)}">'
            f'{esc(back_text)}</a></p>')


def _pager(kind: Kind, url_state: dict[str, str], page: int, rows: int) -> str:
    """Previous/next links when a list runs past one page, so every row is
    reachable by following links rather than by editing `?page=` by hand."""
    pages = max(1, -(-rows // PAGE_SIZE))
    if pages == 1:
        return ""
    links = []
    if page > 1:
        prev_url = path_for_list(kind, {**url_state, "page": str(page - 1)})
        links.append(f'<a href="{esc(prev_url)}">previous page</a>')
    if page < pages:
        next_url = path_for_list(kind, {**url_state, "page": str(page + 1)})
        links.append(f'<a href="{esc(next_url)}">next page</a>')
    return f'<p class="pager">page {page} of {pages} · ' + " · ".join(links) + "</p>"


def document_section(ent: Entity, links: Citations | None = None) -> str:
    """A source object's own text, shown where it is listed (`detail["document"]`).

    A plain-text document is preformatted and escaped: the console shows it as
    text and never interprets it, so a report cannot inject markup into the
    page. A document the source declares as markdown (`"format": "markdown"`)
    is rendered by `render.markdown`, which has raw HTML off and refuses every
    link scheme but http(s); without a renderer installed it falls back to the
    escaped text and says so. A cut document says so, and how large the whole
    object is.
    """
    doc = ent.detail.get(DOCUMENT_DETAIL)
    if not isinstance(doc, dict) or not isinstance(doc.get("text"), str):
        return ""
    return "<h2>document</h2>" + document_body(doc, links)


def document_body(doc: dict, links: Citations | None = None) -> str:
    """One carried document as HTML: markdown rendered with raw HTML off and
    only http(s)/relative links, anything else escaped and preformatted. The
    one rendering path for a document, shared by its entity page and a report
    feed, so the two can never treat the same text differently. `links` is
    the declared `citations:` block: references it names become links."""
    from . import markdown

    note = ""
    if doc.get("truncated"):
        note = (f'<p class="absent">document cut — showing the first part of '
                f'{esc(doc.get("bytes"))} bytes; the whole object is at the evidence link</p>')
    if doc.get("format") == DOCUMENT_MARKDOWN:
        rendered = markdown.render(doc["text"], links)
        if rendered is not None:
            return f'{note}<div class="document markdown">{rendered}</div>'
        note += ('<p class="absent">markdown renderer unavailable — '
                 'showing the document as text</p>')
    return f'{note}<pre class="document">{esc(doc["text"])}</pre>'


def index_freshness(index: Index, now: datetime | None = None, detail: bool = False) -> str:
    """The index's own as-of, rendered (§5.9).

    It is one fact about one index, so it renders at surface level rather than
    row by row — and it renders on EVERY page, because a reader who arrived on
    an entity page deep-linked from an alert is exactly the reader who must not
    assume what they are seeing is current.
    """
    info = index.build_info
    now = now or datetime.now(timezone.utc)
    if not info.built_at:
        return ('<p class="absent">index build time unknown — this surface '
                "cannot say how current it is (§5.9)</p>")
    if not detail:
        return _freshness_line(info, now)
    sources = ", ".join(
        f"{a.name} {a.status}" for a in info.adapters
    ) or "no sources"
    cadence = (
        f"rebuilds every {info.refresh_seconds:g}s"
        if info.refresh_seconds else "no rebuild cadence declared"
    )
    if info.build_seconds is not None:
        cadence = f"{cadence}; last build {info.build_seconds:.1f}s"
        if info.cadence_overrun:
            cadence = f"{cadence} (exceeds cadence)"
    # The build time reads like every other as-of on the page: UTC minute and
    # age, with the stamp as written kept in the <time> element (I11805).
    built = as_of_html(info.built_at, now)
    if info.is_stale(now):
        # The whole surface, not row by row. Every row below is at most as
        # current as this, and rows that look internally consistent with each
        # other are exactly how a frozen surface passes for a live one.
        return (
            f'<p class="state-MISSED">SURFACE STALE — index built '
            f"{built}, {esc(info.staleness_basis())}"
            + (f", {esc(info.last_error)}" if info.last_error else "")
            + (" (bootstrap window)" if info.bootstrap else "")
            + f". {esc(cadence)}. sources: {esc(sources)}</p>"
        )
    return (
        f'<p class="index-fresh">index built {built} · '
        f"{esc(cadence)} · {esc(info.staleness_basis())} · "
        f"sources: {esc(sources)}</p>"
    )


def _freshness_line(info: "BuildInfo", now: datetime) -> str:
    """The one-line form every page carries (Brian 2026-11-04: the full
    paragraph, every source and its status, was "essentially wasted space").
    It says how old the data is, why when it is stale, and names only the
    sources that failed; the full read of every source is on `/health`."""
    built = as_of_html(info.built_at, now)
    failed = sorted(a.name for a in info.adapters
                    if str(a.status).upper().endswith("FAILED"))
    failed_txt = (f' · {len(failed)} source{"s" if len(failed) != 1 else ""} '
                  f'failed: {esc(", ".join(failed))}' if failed else "")
    more = ' · <a href="/health">details</a>'
    if not info.is_stale(now):
        # "Not measured" never reads as fresh (principles.md §2.7).
        unknown = (" · freshness not computable (no source declared a cadence)"
                   if info.shortest_cadence_seconds is None else "")
        return f'<p class="index-fresh">index built {built}{unknown}{failed_txt}{more}</p>'
    if info.warm_start_from:
        why = (f"the console restarted and is reloading, which takes about "
               f"{max(1, round((info.build_seconds or 300) / 60))} min")
    elif info.bootstrap:
        why = "the console is starting up"
    elif info.stale_since:
        why = "the last refresh failed"
    else:
        why = "it has not refreshed on time"
    return (f'<p class="state-MISSED">SURFACE STALE — index built {built}; '
            f'{why}{failed_txt}{more}</p>')


#: The order the landing view's exception groups render in: the states that
#: mean something broke first, then the ones that mean nobody can tell (I11805).
_SEVERITY_ORDER = (
    State.FAILED, State.STALLED, State.MISSED, State.NEVER_RAN,
    State.DEGRADED, State.UNREPORTED, State.ABSENT, State.UNREGISTERED,
)
def state_rank(value: str) -> tuple:
    """Where a state sorts when a page lists or counts by state (I11805).

    Worst first: the §5.1 exception states in `_SEVERITY_ORDER`, then any other
    value that means the same thing (a raw `EXCEPTION_VALUES` word), then every
    other value alphabetically, and HEALTHY last. One order for the counts and
    the rows under them, so a summary reads in the order its table does.
    """
    known = [s.value for s in _SEVERITY_ORDER]
    if value in known:
        return (0, known.index(value), "")
    if str(value).strip().lower() in EXCEPTION_VALUES:
        return (1, 0, str(value))
    if value == State.HEALTHY.value:
        return (3, 0, "")
    return (2, 0, str(value))


def ordered_summary(summary: dict[str, int]) -> dict[str, int]:
    """A count-by-state, worst state first (`state_rank`)."""
    return {k: summary[k] for k in sorted(summary, key=state_rank)}


def attention_order(ent: Entity) -> tuple:
    """Sort key: not-healthy rows first, worst state first among them.

    Healthy rows keep their source order (the sort is stable and they share
    one key), so only the rows a reader must act on are reordered.
    """
    return state_rank(ent.state_value) if is_exception(ent) else (4, 0, "")


def dashboard_links(dashboards: list[dict]) -> str:
    """One line of links to every dashboard, at the top of the landing view.

    Navigation, not tiles (§4.3): the landing view stays the exception list,
    and this line saves the reader a click to /dashboards for the one they
    came for. Generated from the same `pane` facets as /dashboards (§3.5).
    """
    if not dashboards:
        return ""
    links = " · ".join(
        f'<a href="{esc(d["url"])}">{esc(d["pane"])}</a>'
        + (f' <span class="state-DEGRADED">({d["not_healthy"]} not healthy)</span>'
           if d["not_healthy"] else "")
        for d in dashboards
    )
    return f'<p class="dashboard-links">dashboards: {links} · <a href="/dashboards">all</a></p>'


def registry_link_items(links: list[dict]) -> str:
    """The registry links on home and `/dashboards`, each saying what its page
    holds (alpha-engine-config-I11805): the read's status as a word in its
    colour (§5.7), the rows the page lists, and how many are not healthy, the
    way a dashboard link already reads. From `LandingModel.registry_links`, so
    both pages and both representations read one computation (§3.8)."""
    if not links:
        return '<li class="absent">none declared</li>'
    items = []
    for r in links:
        if r["status"] is None:
            read = '<span class="state-UNREPORTED">no read this pass</span>'
        else:
            cls = "state-HEALTHY" if r["status"] == "ok" else "state-FAILED"
            read = f'<span class="{cls}">source {esc(r["status"])}</span>'
        folded = f' (from {r["declared"]} declared)' if r["rows"] < r["declared"] else ""
        health = (f'<span class="state-DEGRADED">{r["not_healthy"]} not healthy</span>'
                  if r["not_healthy"] else ("all healthy" if r["rows"] else "no rows"))
        items.append(f'<li><a href="{esc(r["url"])}">{esc(r["name"])}</a> · {read} · '
                     f'{_rows(r["rows"])}{folded} · {health}</li>')
    return "".join(items)


def landing_page(index: Index) -> str:
    """Home: one screen that answers what Brian asks (Brian 2026-11-04, "the
    current home screen is extremely uninformative").

    In order (Brian's 2026-10-28 ruling): whether the data is current, in
    plain words; the declared notes ("things to know", Brian 2026-11-04);
    one health tile per area; the exception counts by priority;
    then the declared headline groups, each a question ("trading today"). Everything else the console
    measures about itself (registries, completeness, the transparency gap,
    every source's read) is on `/health`, linked at the foot.
    """
    from ..index import home

    model = index.landing_model()
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>Nous Ergon console</title></head><body>
<h1>Nous Ergon console</h1>
{home_status(index)}
{home_notes(home.notes(index))}
{health_strip(home.health(index, model.exceptions))}
{exception_summary(model, index.exceptions_trend(), brief=True)}
{headline_groups(home.headline_groups(index))}
{headline_tiles(home.headline(index))}
<form action="/search" method="get"><label for="global-search">search</label> <input id="global-search" name="q" accesskey="/" autocomplete="off"><button type="submit">search</button></form>
<p class="list-summary"><a href="/index">every page</a> · <a href="/health">system health details</a> (sources, registries, completeness)</p>
</body></html>"""


def _minutes(seconds: float | None) -> str:
    if not seconds:
        return "a few minutes"
    m = max(1, round(seconds / 60))
    return f"about {m} minute{'s' if m != 1 else ''}"


def home_status(index: Index, now: datetime | None = None) -> str:
    """Whether home's numbers are current, in one plain sentence."""
    info = index.build_info
    now = now or datetime.now(timezone.utc)
    failed = sorted(a.name for a in info.adapters
                    if str(a.status).upper().endswith("FAILED"))
    failed_txt = (f' {len(failed)} source{"s" if len(failed) != 1 else ""} did not load: '
                  f'{esc(", ".join(failed))}.' if failed else "")
    if info.warm_start_from:
        return (f'<p class="state-MISSED">Restarted {as_of_html(info.stale_since, now)}. '
                f'Showing the data from {as_of_html(info.warm_start_from, now)}, from before '
                f'the restart, while it reloads ({_minutes(info.build_seconds)}).</p>')
    if info.bootstrap:
        return ('<p class="state-MISSED">Starting up: the console is loading its data, '
                'which takes a few minutes. Reload this page shortly.</p>')
    if not info.built_at:
        return '<p class="absent">The console cannot say how current this data is.</p>'
    if info.stale_since:
        return (f'<p class="state-MISSED">Data from {as_of_html(info.built_at, now)}. '
                f'The last refresh failed ({esc(info.last_error or "no reason given")}); '
                f'see <a href="/health">system health</a>.{failed_txt}</p>')
    if info.is_stale(now):
        return (f'<p class="state-MISSED">Data from {as_of_html(info.built_at, now)}, '
                f'older than it should be; see <a href="/health">system health</a>.'
                f'{failed_txt}</p>')
    every = (f", refreshed every {_minutes(info.refresh_seconds)[6:]}"
             if info.refresh_seconds else "")
    return (f'<p class="index-fresh">Data as of {as_of_html(info.built_at, now)}{every}.'
            f'{failed_txt}</p>')


_SEVERITY_CLASS = {"critical": "FAILED", "warning": "DEGRADED", "watch": "STALLED",
                   "info": "HEALTHY"}


def home_notes(doc: dict | None) -> str:
    """The declared notes list ("things to know"), dated, with its staleness."""
    if doc is None:
        return ""
    when = as_of_html(doc["as_of"]) if doc["as_of"] else ""
    head = f'<h2>{esc(doc["title"])}</h2>'
    if not doc["rows"]:
        return (f'<section class="page-section home-notes">{head}'
                f'<p class="absent">{esc(doc["empty"])}</p></section>')
    stale = (f' <span class="state-MISSED">not refreshed in the last '
             f'{doc["stale_hours"]:g} hours</span>' if doc["stale"] else "")
    items = []
    for r in doc["rows"]:
        f = r["fields"]
        sev = f.get(doc["severity_field"]) if doc["severity_field"] else None
        chip = (f'<span class="chip state-{_SEVERITY_CLASS.get(str(sev).lower(), "UNREPORTED")}">'
                f'{esc(sev)}</span> ' if sev else "")
        link = f.get(doc["link_field"]) if doc["link_field"] else None
        href = link if isinstance(link, str) and link.startswith("/") else r["url"]
        lines = "".join(
            f'<div class="tile-meta"><strong>{esc(label)}:</strong> {esc(f.get(name))}</div>'
            for name, label in doc["labels"].items() if f.get(name) not in (None, ""))
        items.append(f'<li>{chip}<a href="{esc(href)}">{esc(r["label"])}</a>{lines}</li>')
    more = (f'<p class="list-summary">{doc["total"] - len(doc["rows"])} more not shown</p>'
            if doc["total"] > len(doc["rows"]) else "")
    return (f'<section class="page-section home-notes">{head}'
            f'<p class="list-summary">written {when}{stale}</p>'
            f'<ol>{"".join(items)}</ol>{more}</section>')


def headline_groups(groups: list[dict]) -> str:
    """The declared headline groups, each a titled row of tiles."""
    out = []
    for g in groups:
        title = (f'<a href="{esc(g["link"])}">{esc(g["title"])}</a>' if g.get("link")
                 else esc(g["title"]))
        out.append(f'<section class="page-section"><h2>{title}</h2><div class="tiles">'
                   + "".join(_page_tile(t) for t in g["tiles"]) + "</div></section>")
    return "".join(out)


def health_page(index: Index) -> str:
    """The exception-first default view (§4.3): what is not HEALTHY, with
    state and age · the transparency-gap count · what is waiting on Brian
    (the decision queue) · the completeness ratio. No aggregate green light.

    Above the exception table, and only when configuration declares one, §4.4's
    milestone pane: the declared exit predicate, clause by clause. It sits
    there because "is the thing we are building finished" is the question a
    reader brings to this page second, immediately after "is anything on fire",
    and it was previously answerable only by hand off five other surfaces.

    Every fact rendered below is read from `index.landing_model()` — computed
    once per `Index`, never recomputed here (alpha-engine-config-I10615). The
    JSON representation of this same URL (`render.json._landing`) reads the
    identical model, so the two representations cannot disagree about what
    they were computed from, only about how they render it.
    """
    from ..index import home

    model = index.landing_model()
    exceptions = model.exceptions
    conflicts = model.conflicts
    reach = model.reachability
    ratio = reach["ratio"]
    ratio_txt = (
        f'{reach["reachable_all_three"]} / {reach["total"]}'
        if ratio is not None else "no entities yet"
    )
    registries = model.registries
    registry_txt = f'{registries["count"]} / {registries["of"]}'
    missing = (f' · missing: {esc(", ".join(registries["missing"]))}'
               if registries["missing"] else "")
    queue = model.queue
    completeness = model.completeness
    completeness_txt = (
        f'{completeness["rendered"]} / {completeness["of"]} '
        f'({completeness["ratio"]:.0%})'
        if completeness["ratio"] is not None
        else "unknown — no registry configured, or a declared registry could "
             "not be read (§9.1)"
    )
    # The members, LINKED — §3.1's structure path. `_format_number` can only
    # emit names (its output is escaped by `_number_row`), so the one place a
    # reader can click through from §9.1's count to the rows behind it is here
    # (alpha-engine-config-I7107).
    unregistered_links = _member_links(
        Kind.COMPONENT, State.UNREGISTERED.value,
        cast("Iterable[str]", completeness.get("unregistered_ids") or ()))
    gap = model.gap
    gap_txt = (
        f'{gap["count"]} / {gap["of"]} unreported (transparency gap, §9.2)'
        if gap.get("computable", True) is not False
        else f'transparency gap not computable — '
             f'{esc(gap.get("reason", "no reason given"))}'
    )
    n = model.numbers
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>system health</title></head><body>
<h1>system health</h1>
<p class="list-summary">The detail behind <a href="/">home</a>: where the console's data comes from, how complete it is, and what it cannot see. Area health, exception counts and the decision queue are on home; every row is on <a href="/exceptions">exceptions</a>; every page is on the <a href="/index">site index</a>.</p>
{index_freshness(index, detail=True)}
<h2>registries</h2><ul>{registry_link_items(model.registry_links)}</ul>
<p>registry pages {esc(registry_txt)}{missing} · {len(exceptions)} not healthy · {gap_txt} · {len(conflicts)} claim conflicts · index reachability {esc(ratio_txt)} · <a href="/exceptions">every exception, by priority</a></p>
{_collapsed_milestones(model)}
<p>population completeness {esc(completeness_txt)} · {completeness["unregistered"]} unregistered (§9.1){unregistered_links}</p>
{observation_coverage_line(index)}
{numbers_section(index, exceptions, conflicts, gap, n)}
</body></html>"""


#: The question the dashboards pane answers, rendered on it (§4.4) and held
#: beside the renderer so the registry entry and the heading cannot drift.
_DASHBOARDS_PANE_QUESTION = (
    "which dashboards and lists exist, and what state is each in"
)


#: The console's own pages, which exist whatever the config declares. Each
#: is (title, url, what it answers). Listed first on the site index.
_BUILT_IN_PAGES = (
    ("home", "/", "is the fleet healthy, in one screen"),
    ("system health", "/health", "where the console's data comes from, and what it cannot see"),
    ("exceptions", "/exceptions", "every row that is not healthy, by priority"),
    ("planner", "/planner", "milestones and projects on a calendar"),
    ("reports", "/reports", "the daily, weekly and other report feeds"),
    ("cost", "/run?pane=cost", "spend against budget, GitHub Actions minutes and the Claude plan"),
    ("search", "/search", "find any component, run, file or decision by name"),
)


def _index_entry(title: str, url: str, about: str, extra: str = "") -> tuple[str, str]:
    """One site-index line, and the text a filter matches against."""
    html = (f'<li><a href="{esc(url)}">{esc(title)}</a>'
            + (f' · {esc(about)}' if about else "") + extra + "</li>")
    return html, f"{title} {about} {url}".lower()


def dashboards_page(index: Index, query: str | None = None) -> str:
    """The site index (`/index`, formerly `/dashboards`): a table of contents
    of every page in the console, grouped, with a filter.

    console-policy.md §3.1 requires a navigation path to every entity; a
    page reachable only by typing its URL is §3.1's hidden URL. Brian
    2026-11-04: the console will hold every persistent dashboard and archive,
    so one place must link them all and stay usable as it grows. Nothing here
    is hand-listed except the console's own routes (`_BUILT_IN_PAGES`):
    declared pages group by their `section:`, report feeds, panes,
    milestones, registries and kinds are all derived from the index on each
    build (§3.5), so a new one appears here with no edit to the console.
    `?q=` narrows every group to entries whose title, question or URL
    contain the words; the URL carries it, so a filtered index is a link.
    """
    from ..index import pages as declared_pages
    from ..index import products as declared_products
    from ..index import reports as declared_reports

    model = index.landing_model()
    groups: list[tuple[str, str, list[tuple[str, str]], str]] = []

    def group(gid: str, title: str, entries: list[tuple[str, str]], empty: str) -> None:
        groups.append((gid, title, entries, empty))

    group("start", "start here",
          [_index_entry(t, u, a) for t, u, a in _BUILT_IN_PAGES], "")

    def dashboard_entry(d: dict) -> tuple[str, str]:
        return _index_entry(d["pane"], d["url"], f'{d["rows"]} {d["kind"]} rows',
                            " · " + (f'<span class="state-DEGRADED">{d["not_healthy"]} '
                                     "not healthy</span>" if d["not_healthy"]
                                     else "all healthy"))

    # Brian 2026-11-05: each product's pages and dashboards together, then
    # the org-wide ones. A product lists its outside links, its pages (by
    # section) and its dashboards, in that order.
    products = declared_products.declared(index)
    owner = declared_products.pane_owner(products)
    all_pages = declared_pages.declared(index)
    for prod in products:
        mine = sorted((p for p in all_pages if p.product == prod.id),
                      key=lambda p: (p.section == "other", p.section))
        entries = [_index_entry(t, u, "outside the console") for t, u in prod.links]
        entries += [_index_entry(p.title, p.url, f"{p.section} · {p.question}") for p in mine]
        entries += [dashboard_entry(d) for d in model.dashboards
                    if owner.get(d["pane"]) == prod.id]
        group(f"product-{prod.id}", prod.title + (f" — {prod.about}" if prod.about else ""),
              entries, "nothing declared yet for this product")
    org = declared_products.ORG_WIDE_TITLE if products else "pages"
    by_section: dict[str, list] = {}
    for p in all_pages:
        if not (products and p.product):
            by_section.setdefault(p.section, []).append(p)
    for section in sorted(by_section, key=lambda x: (x == "other", x)):
        group(f"pages-{section}", f"{org} · {section}",
              [_index_entry(p.title, p.url, p.question) for p in by_section[section]], "")
    if not all_pages:
        group("pages", "pages", [],
              "none declared — the `pages:` config block is empty")
    group("reports", "reports & archives",
          [_index_entry(f.title, f.url, f"report feed · {f.archive}" if f.archive
                        else "report feed")
           for f in declared_reports.declared(index)],
          "none declared — the `reports:` config block is empty")
    group("dashboards", f"{org} · dashboards" if products else "dashboards",
          [dashboard_entry(d) for d in model.dashboards if d["pane"] not in owner],
          "every dashboard belongs to a product above" if model.dashboards
          else "none declared — no row carries a pane facet")
    group("milestones", "milestones",
          [_index_entry(m["id"], f'/#milestone-{m["id"]}',
                        f'{m["met"]} of {m["of"]} clauses met',
                        (f' · <span class="state-UNREPORTED">{m["unreported"]} '
                         "UNREPORTED</span>") if m.get("unreported") else "")
           for m in model.milestones], "none declared")
    group("lists", "all lists",
          [_index_entry(f"{k.value}s", f"/{k.route}", f"{len(index.of_kind(k))} rows")
           for k in Kind], "")

    words = [w for w in (query or "").lower().split() if w]
    total = sum(len(g[2]) for g in groups)
    shown = 0
    body = []
    toc_items = []
    # Registries render their own status lines, after milestones; a filter
    # matches them by name and URL like any other entry, rather than hiding
    # every one of them (I13239, codex 2ecd5dda519d6286).
    regs = [r for r in model.registry_links
            if all(w in f'registries {r["name"]} {r["url"]}'.lower() for w in words)]
    for gid, title, entries, empty in groups:
        kept = [h for h, text in entries if all(w in text for w in words)]
        shown += len(kept)
        if not words or kept:
            items = "".join(kept) or (f'<li class="absent">{esc(empty)}</li>' if empty else "")
            body.append(f'<h2 id="{esc(gid)}">{esc(title)}</h2><ul>{items}</ul>')
            toc_items.append((gid, title))
        if gid == "milestones" and (not words or regs):
            body.append('<h2 id="registries">registries</h2>'
                        f'<ul>{registry_link_items(regs)}</ul>')
            toc_items.append(("registries", "registries"))
    if words:
        shown += len(regs)
        total += len(model.registry_links)
    toc = " · ".join(f'<a href="#{esc(gid)}">{esc(title)}</a>' for gid, title in toc_items)
    count = (f"{shown} of {total} entries match “{esc(query or '')}” · "
             '<a href="/index">clear</a>' if words else f"{total} entries")
    form = ('<form action="/index" method="get" class="index-filter">'
            '<label for="index-q">filter pages</label> '
            f'<input id="index-q" name="q" value="{esc(query or "")}" autocomplete="off">'
            '<button type="submit">filter</button></form>')
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>index</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; index</nav>
<h1>index — every page in the console</h1>
<p class="pane-question">{esc(_DASHBOARDS_PANE_QUESTION)}</p>
{index_freshness(index)}
{form}
<p class="list-summary">{count}</p>
<p class="index-toc">{toc}</p>
{"".join(body) or '<p class="absent">no page matches</p>'}
</body></html>"""


def _schedule_word(state: str) -> str:
    """The state word, always rendered beside its colour (§5.7)."""
    return f'<span class="schedule-word schedule-{esc(state)}">{esc(state)}</span>'


def _planner_axis_pos(day: str, start: "date", span_days: int) -> float:
    from datetime import date as _date

    offset = (_date.fromisoformat(day) - start).days
    return max(0.0, min(100.0, 100.0 * offset / span_days)) if span_days else 0.0


# One colour per project, in declared order (Brian, 2026-10-07: "color coded
# by project"). Validated as a categorical palette on both the light and the
# dark surface (lightness band, chroma, colour-blind and normal-vision
# separation). Yellow, red and green are left out on purpose: those are the
# schedule states'. A project past the fifth is drawn neutral grey rather than
# in a generated hue; its name labels its row either way. The values are the
# `--plan-*` design tokens in console/static/styles.css (alpha-engine-config-
# I12783: no colour literal outside the token blocks), set as inline `style`
# rather than presentation attributes, which do not resolve `var()`.
PLANNER_PROJECT_COLOURS = tuple(f"var(--plan-{i})" for i in range(1, 6))
PLANNER_OVERFLOW_COLOUR = "var(--plan-other)"
# The schedule state's own colour, drawn only on the target diamond and the
# legend, always beside the state word (§5.7).
PLANNER_STATE_COLOURS = {
    "MET": "var(--plan-met)", "ON_TRACK": "var(--plan-on-track)",
    "THREATENED": "var(--plan-threatened)", "OFF_TRACK": "var(--plan-off-track)",
    "UNREPORTED": "var(--plan-unreported)",
}


def _planner_colour(project: dict) -> str:
    slot = project.get("slot", 0)
    return (PLANNER_PROJECT_COLOURS[slot] if slot < len(PLANNER_PROJECT_COLOURS)
            else PLANNER_OVERFLOW_COLOUR)


def _planner_legend(projects: list[dict]) -> str:
    names = "".join(
        f'<span class="plan-key"><span class="plan-swatch" style="background:'
        f'{_planner_colour(p)}"></span>{esc(p["title"])}</span>' for p in projects)
    states = "".join(
        f'<span class="plan-key"><span class="plan-mark" style="background:'
        f'{c}"></span>{esc(s)}</span>' for s, c in PLANNER_STATE_COLOURS.items())
    return (f'<p class="plan-legend"><strong>projects</strong> {names}</p>'
            f'<p class="plan-legend"><strong>state at target</strong> {states}</p>')


def _planner_timeline(projects: list[dict]) -> str:
    """The delivery calendar as one inline SVG Gantt chart: a dated axis with
    week gridlines and a today line; each project a band in its own colour,
    headed by its name; each milestone a row with its title on the left, a bar
    from start to target in the project's colour, a diamond at the target in
    its schedule state's colour, and the state word and date beside it.
    Geometry is presentation attributes; colours are the `--plan-*` tokens,
    which every HTML response carries through `/styles.css`."""
    from datetime import date as _date, datetime as _dt, timedelta as _td, timezone as _tz
    from ..index import planner

    span = planner.axis(projects)
    if span is None:
        return '<p class="absent">no milestones declared</p>'
    width, gutter, right_pad = 1100, 300, 12
    plot_w = width - gutter - right_pad
    row_h, head_row, axis_h, band_gap = 28, 26, 46, 8
    char_w = 7.2  # 13px system-ui, average; sizes the room left for labels
    label_room = 21 * char_w + 16  # "THREATENED · Oct 11" beside the diamond
    first = span[0] - _td(days=1)
    # Pad the end so the latest target's label fits on the axis.
    core = max(1, (span[1] - first).days)
    pad = int(core * label_room / max(plot_w - label_room, 1)) + 1
    start, end = first, span[1] + _td(days=pad)
    days = max(1, (end - start).days)
    today = _dt.now(_tz.utc).date()

    def x(day: "date") -> float:
        return gutter + plot_w * (day - start).days / days

    def clip(text: str, n: int = 40) -> str:
        return text if len(text) <= n else text[: n - 1].rstrip() + "…"

    height = (axis_h + sum(head_row + row_h * len(p["milestones"]) + band_gap
                           for p in projects) + 6)
    grid, out = [], []
    month = start.replace(day=1)
    while month <= end:
        if month >= start:
            grid.append(f'<line x1="{x(month):.1f}" x2="{x(month):.1f}" y1="0" '
                        f'y2="{height}" stroke="currentColor" stroke-opacity=".35"/>'
                        f'<text x="{x(month) + 4:.1f}" y="14" font-weight="700">'
                        f'{month.strftime("%B")}</text>')
        month = (month.replace(year=month.year + 1, month=1) if month.month == 12
                 else month.replace(month=month.month + 1))
    monday = start + _td(days=(7 - start.weekday()) % 7)
    while monday <= end:
        grid.append(f'<line x1="{x(monday):.1f}" x2="{x(monday):.1f}" y1="22" '
                    f'y2="{height}" stroke="currentColor" stroke-opacity=".12"/>'
                    f'<text x="{x(monday) + 3:.1f}" y="36" font-size="11" '
                    f'fill-opacity=".7">{monday.strftime("%b")} {monday.day}</text>')
        monday += _td(days=7)

    y = axis_h
    for p in projects:
        colour = _planner_colour(p)
        band = head_row + row_h * len(p["milestones"])
        out.append(
            f'<rect x="0" y="{y}" width="{width}" height="{band}" '
            f'style="fill:{colour}" fill-opacity=".09"/>'
            f'<rect x="0" y="{y}" width="6" height="{band}" style="fill:{colour}"/>'
            f'<a href="{esc(p["url"])}"><text x="16" y="{y + 18}" font-weight="700" '
            f'font-size="14">{esc(p["title"])}</text></a>')
        for i, m in enumerate(p["milestones"]):
            ms, mt = _date.fromisoformat(m["start"]), _date.fromisoformat(m["target"])
            mid = y + head_row + i * row_h + row_h / 2
            x0, x1 = x(ms), x(mt)
            state = m["state"]
            tip = (f'{m["title"]} · {p["title"]} · {m["start"]} to {m["target"]} · '
                   f'{state}: {m["reason"]}')
            sc = PLANNER_STATE_COLOURS.get(state, PLANNER_OVERFLOW_COLOUR)
            dash = ' stroke-dasharray="3 2"' if state == "UNREPORTED" else ""
            href = f'{esc(p["url"])}#m-{esc(m["id"])}'
            out.append(
                f'<g><title>{esc(tip)}</title>'
                f'<a href="{href}"><text x="28" y="{mid + 4.5:.1f}">'
                f'{esc(clip(m["title"]))}</text></a>'
                f'<rect x="{x0:.1f}" y="{mid - 7:.1f}" width="{max(x1 - x0, 4):.1f}" '
                f'height="14" rx="4" style="fill:{colour}"/>'
                f'<path d="M{x1:.1f} {mid - 9:.1f} L{x1 + 9:.1f} {mid:.1f} '
                f'L{x1:.1f} {mid + 9:.1f} L{x1 - 9:.1f} {mid:.1f} Z" style="fill:{sc}" '
                f'stroke="currentColor" stroke-width="1.5"{dash}/>'
                f'<text x="{x1 + 14:.1f}" y="{mid + 4.5:.1f}">'
                f'<tspan font-weight="700">{esc(state)}</tspan> · '
                f'{mt.strftime("%b")} {mt.day}</text></g>')
        y += band + band_gap

    if start <= today <= end:
        tx = x(today)
        out.append(f'<line x1="{tx:.1f}" x2="{tx:.1f}" y1="40" y2="{height - 12}" '
                   f'style="stroke:var(--plan-today)" stroke-width="2"/>'
                   f'<text x="{tx:.1f}" y="{height - 1}" text-anchor="middle" '
                   f'font-size="11" font-weight="700" style="fill:var(--plan-today)">today</text>')
    svg = (f'<svg class="plan-svg" viewBox="0 0 {width} {height}" width="100%" '
           f'role="img" aria-label="delivery calendar: each project\'s milestones '
           f'from start to target date" font-family="system-ui, sans-serif" '
           f'font-size="13" fill="currentColor">{"".join(grid)}{"".join(out)}</svg>')
    return f'{_planner_legend(projects)}<div class="plan-scroll">{svg}</div>'


def _planner_milestone_rows(project: dict, with_items: bool) -> str:
    out = []
    for m in project["milestones"]:
        tracker = (f' · <a href="{esc(m["tracker"])}">tracker</a>'
                   if m.get("tracker") else "")
        out.append(
            f'<tr id="m-{esc(m["id"])}" class="schedule-{esc(m["state"])}">'
            f'<td>{_schedule_word(m["state"])}</td>'
            f'<td>{esc(m["title"])}{tracker}</td>'
            f'<td>{esc(m["target"])}</td>'
            f'<td>{m["closed"]} / {m["of"]}</td>'
            f'<td>{esc(m["reason"])}</td></tr>')
        if with_items and m["items"]:
            items = "".join(
                "<li>"
                + (f'<a href="{esc(i["url"])}">{esc(i["ref"])}</a>' if i.get("url")
                   else esc(i["ref"]))
                + (f' · {esc(i["title"])}' if i.get("title") else "")
                + (" · closed" if i["closed"] else
                   (" · <strong>UNREADABLE</strong>" if not i["readable"] else " · open"))
                + (f' · <strong class="plan-blocker">{esc(i["blocker"])}</strong>'
                   if i.get("blocker") else "")
                + "</li>"
                for i in m["items"])
            out.append(f'<tr class="plan-items"><td></td><td colspan="4">'
                       f'<ul>{items}</ul></td></tr>')
    head = ("<tr><th>state</th><th>milestone</th><th>target</th>"
            "<th>items closed</th><th>why</th></tr>")
    return f'<table class="plan-table">{head}{"".join(out)}</table>'


def _pane_planner(index: Index, facets: dict[str, str]) -> str:
    """A dashboard's dated plan: every planner project whose `panes:` names
    this list's `pane` facet, with each milestone's computed schedule state
    and reason — the same evaluation /planner renders, read rather than
    copied, so the dates keep one home (`_planner.yaml`). Empty on any list
    that is not a dashboard or that no project names."""
    from ..index import planner
    from ..index.landing import PANE_FACET

    projects = planner.for_pane(index, facets.get(PANE_FACET))
    return "".join(
        f'<section class="pane-planner"><h2>milestones · '
        f'<a href="{esc(p["url"])}">{esc(p["title"])}</a></h2>'
        f'<p class="pane-question">{esc(planner.PLANNER_QUESTION)}</p>'
        f'<p>{_planner_counts(p)}'
        + (f' · owner {esc(p["owner"])}' if p.get("owner") else "")
        + (f' · <a href="{esc(p["tracker"])}">tracker</a>' if p.get("tracker") else "")
        + "</p>"
        + _planner_milestone_rows(p, with_items=False)
        + "</section>"
        for p in projects)


def _planner_alerts(project: dict) -> str:
    """The project's newest alert updates (`alerts:` selectors), newest first.
    A project that declares none says so; a selector that matched no row is
    named, so an empty list never reads as "nothing was sent"."""
    a = project.get("alerts") or {}
    if not a.get("declared"):
        return ('<p class="absent plan-alerts">alert updates: no alert source '
                'declared for this project</p>')
    def _li(i: dict) -> str:
        return (f'<li><time>{esc(i["at"] or "time unknown")}</time> · '
                f'<span class="plan-source">{esc(i["source"])}</span> · '
                f'<a href="{esc(i["url"])}">{esc(i["text"])}</a>'
                + (f' · <a href="{esc(i["entity_url"])}">row</a>'
                   if i["entity_url"] != i["url"] else "")
                + "</li>")

    rows = "".join(_li(i) for i in a["items"])
    empty = "".join(
        f'<li class="absent">{esc(s["name"])}: no row matches '
        f'<code>{esc(s["selector"])}</code></li>'
        for s in a["sources"] if not s["matched"])
    body = (f'<ul class="plan-alerts">{rows}{empty}</ul>' if rows or empty
            else '<p class="absent">no alert rows</p>')
    n_folded = a.get("n_collapsed") or 0
    if n_folded:
        # Collapsed by default: finished asks stay one click away rather than
        # leading the list (Director S39). The summary names the declared
        # rule and the full count, even when only the newest `limit` list.
        rules = ", ".join(sorted({s["collapsed_by"] for s in a["sources"]
                                  if s.get("collapsed_by")}))
        shown = len(a["collapsed"])
        more = f", newest {shown} shown" if shown < n_folded else ""
        body += (f'<details class="plan-fold"><summary>{n_folded} collapsed '
                 f'(<code>{esc(rules)}</code>{more})</summary>'
                 f'<ul class="plan-alerts">{"".join(_li(i) for i in a["collapsed"])}</ul>'
                 "</details>")
    return f'<h3>alert updates (latest {a["limit"]})</h3>{body}'


def _planner_counts(project: dict) -> str:
    return " · ".join(f'{n} {_schedule_word(s)}'
                      for s, n in project["states"].items() if n)


def _board_issue(i: "board_types.BoardIssue") -> str:
    link = (f'<a href="{esc(i["url"])}">{esc(i["ref"])}</a>' if i.get("url")
            else esc(i["ref"]))
    flags = (' <strong class="board-wip">in progress</strong>' if i["in_progress"] else "")
    flags += (f' <strong class="plan-blocker">{esc(i["blocker"])}</strong>'
              if i.get("blocker") else "")
    return f'<li>{link} {esc(i.get("title") or "")}{flags}</li>'


def _board_issues(row: "board_types.BoardRow") -> str:
    from ..index import board

    counts = f'{row["n_open"]} open'
    if row["n_in_progress"]:
        counts += f' · {row["n_in_progress"]} in progress'
    counts += f' · {row["n_closed"]} closed'
    if row["closed_recent"]:
        counts += f' · <strong>{len(row["closed_recent"])} closed in {board.RECENT_HOURS}h</strong>'
    unread = "".join(f'<li class="absent">cannot read {esc(e)}</li>'
                     for e in row["unread_epics"])
    if not row["epics"] and not row["n_open"] and not row["n_closed"]:
        return '<span class="absent">no epic or issues declared</span>'
    shown = "".join(_board_issue(i) for i in row["open"][:board.SHOWN_ISSUES])
    rest = row["open"][board.SHOWN_ISSUES:]
    more = (f'<details><summary>{len(rest)} more open</summary><ul class="board-issues">'
            + "".join(_board_issue(i) for i in rest) + "</ul></details>") if rest else ""
    if row["closed_recent"]:
        more += (f'<details><summary>closed in the last {board.RECENT_HOURS}h</summary>'
                 '<ul class="board-issues">'
                 + "".join(_board_issue(i) for i in row["closed_recent"]) + "</ul></details>")
    return (f'<span class="board-count">{counts}</span>'
            f'<ul class="board-issues">{unread}{shown}</ul>{more}')


def _board_date(row: "board_types.BoardRow", key: str, label: str, form: str,
                disabled: str) -> str:
    """One date box. Brian's own date when he set one; otherwise the planned
    milestone date pre-filled and marked "from plan" (saving leaves an
    untouched plan date unstored, so it keeps following the calendar)."""
    mine = (row["next_milestone"] if key == "next_milestone" else row["final"]) or ""
    plan = (row["plan_next"] if key == "next_milestone" else row["plan_final"]) or ""
    value = mine or plan
    if not mine and plan:
        hint = '<small class="board-hint">from plan</small>'
    elif plan and plan != mine:
        hint = f'<small class="board-hint">plan {esc(plan)}</small>'
    elif not value:
        hint = '<small class="board-hint">no dated milestone</small>'
    else:
        hint = ""
    late = (' <strong class="plan-blocker">overdue</strong>'
            if mine and label in row["overdue"] else "")
    return (f'<td><input type="date" name="{esc(key)}.{esc(row["id"])}" value="{esc(value)}" form="{form}" '
            f'aria-label="{esc(label)} for {esc(row["title"])}"{disabled}>'
            f'<input type="hidden" name="was_{esc(key)}.{esc(row["id"])}" value="{esc(value)}" '
            f'form="{form}">{late}{hint}</td>')


def _board_project(row: "board_types.BoardRow", org: str | None) -> str:
    epics = " ".join(
        (f'<a href="https://github.com/{esc(org)}/{esc(e.rsplit("-I", 1)[0])}/issues/'
         f'{esc(e.rsplit("-I", 1)[1])}">{esc(e)}</a>') if org else esc(e)
        for e in row["epics"])
    return (f'<a href="{esc(row["url"])}">{esc(row["title"])}</a>'
            + (f'<br><small>epic {epics}</small>' if epics else ""))


def _planning_board(index: Index) -> tuple[str, str]:
    """The planning board (Brian 2026-11-09, `index/board.py`): every active
    project as a ranked row with its open issues, next-milestone and
    final-phase dates and a complete checkbox, then the archive."""
    from ..index import board, planner

    b = board.evaluate(index, now=render_now())
    if not b["declared"]:
        return "", ""
    org = planner.declared(index).org
    disabled = "" if b["writable"] else " disabled"
    note = ("" if b["writable"] else
            f'<p class="absent">read-only: cannot read {esc(b["store"])} ({esc(b["error"])})</p>')
    fid = "pb-board"
    forms: list[str] = [f'<form id="{fid}" method="post" action="/planner"></form>']
    paused_rows: list[str] = []
    temp_rows: list[str] = []
    perm_rows: list[str] = []
    for r in b["active"]:
        rid = esc(r["id"])
        permanent = r["kind"] == "permanent"
        if permanent:
            final = ('<td><span class="board-hint">ongoing</span>'
                     + (f'<small class="board-hint">health: {esc(r["health"])}</small>'
                        if r["health"] else "") + "</td>")
            done = '<td class="absent" title="a permanent project is never done">—</td>'
        else:
            final = _board_date(r, "final", "final phase", fid, disabled)
            done = (f'<td><input type="checkbox" name="complete.{rid}" value="1" form="{fid}" '
                    f'aria-label="{esc(r["title"])} complete"{disabled}>'
                    f'<input type="hidden" name="was_complete.{rid}" value="0" form="{fid}"></td>')
        row = (
            f'<tr id="p-{rid}">'
            f'<td><input type="hidden" name="row.{rid}" value="{r["position"]}" form="{fid}">'
            f'<input type="number" name="rank.{rid}" min="1" value="{r["position"]}" '
            f'form="{fid}" class="board-rank" aria-label="rank for {esc(r["title"])}"{disabled}></td>'
            f'<td class="board-sweep">{r["sweep_position"] or "—"}</td>'
            f'<td>{_board_project(r, org)}</td>'
            f'<td class="board-status board-{esc(r["status"].replace(" ", "-"))}">'
            f'{esc(r["status"])}<small class="board-hint">{esc(r["status_reason"])}</small>'
            + (f'<strong class="board-review">ready for your review</strong>'
               f'<small class="board-hint">{esc(r["review_reason"] or "")}: '
               'tick done if it is finished</small>' if r["review"] else "")
            + '</td>'
            f'<td>{_board_issues(r)}</td>'
            + _board_date(r, "next_milestone", "next milestone", fid, disabled)
            + final + done + "</tr>")
        (paused_rows if r["paused"] else perm_rows if permanent
         else temp_rows).append(row)
    head = ("<tr><th>rank</th><th>sweep</th><th>project</th><th>status</th><th>active issues</th>"
            "<th>next milestone</th><th>{final}</th><th>{done}</th></tr>")
    save = (f'<div class="board-save"><button type="submit" form="{fid}"{disabled}>'
            'save all changes</button> <small class="board-hint">one ranking across all '
            'groups; ranks are positions: typing 2 moves a project to second and shifts '
            'the rest down</small></div>')
    tables = ""
    if temp_rows:
        tables += ('<h3>projects</h3><p class="board-hint">temporary: each ends, is flagged '
                   'for your review when finished, and is archived when you tick done</p>'
                   f'<table class="plan-table board-table">'
                   f'{head.format(final="final phase", done="done")}{"".join(temp_rows)}</table>')
    if perm_rows:
        tables += ('<h3>ongoing work</h3><p class="board-hint">permanent: never done or '
                   'archived; judged by its health target and rolling milestones</p>'
                   f'<table class="plan-table board-table">'
                   f'{head.format(final="end", done="")}{"".join(perm_rows)}</table>')
    if paused_rows:
        tables += ('<h3>paused</h3><p class="board-hint">paused by your ruling: not judged '
                   'against their dates and left out of the sweep until explicitly resumed or the date shown</p>'
                   f'<table class="plan-table board-table">'
                   f'{head.format(final="final phase", done="done")}{"".join(paused_rows)}</table>')
    active = tables + save if tables else '<p class="absent">no active projects</p>'
    archived: list[str] = []
    for r in b["archive"]:
        fid = f'pb-{r["id"]}'
        forms.append(
            f'<form id="{fid}" method="post" action="/planner/{esc(r["id"])}">'
            f'<input type="hidden" name="next_milestone" value="{esc(r["next_milestone"] or "")}">'
            f'<input type="hidden" name="final" value="{esc(r["final"] or "")}"></form>')
        archived.append(
            f'<tr id="p-{esc(r["id"])}"><td>{_board_project(r, org)}</td>'
            f'<td>{esc((r["completed_at"] or "")[:10])}</td>'
            f'<td>{esc(r["completed_by"] or "")}</td>'
            f'<td>{esc(r["final"] or "")}</td>'
            f'<td>{r["n_closed"]} closed · {r["n_open"]} open</td>'
            f'<td><button type="submit" form="{fid}"{disabled}>reopen</button></td></tr>')
    archive = (
        '<h2>archive</h2><table class="plan-table board-table"><tr><th>project</th>'
        '<th>completed</th><th>by</th><th>final phase</th><th>issues</th><th></th></tr>'
        + "".join(archived) + "</table>") if archived else (
        '<h2>archive</h2><p class="absent">no completed projects yet</p>')
    copy = (f' (copied each build to <code>{esc(b["published_to"])}</code>'
            + (f', <strong class="plan-blocker">last copy failed: {esc(b["publish_error"])}</strong>'
               if b["publish_error"] else "") + ")") if b["published_to"] else ""
    rule = (f'<p class="pane-question">sweep order: {esc(b["sweep_rule"])}; '
            f'<a href="/planner.json">/planner.json</a> <code>board</code>{copy} is what '
            'the evening sweep reads</p>')
    n_review = len(b["review"])
    review = (f'<p><strong class="board-review">{n_review} '
              f'{"project looks" if n_review == 1 else "projects look"} finished</strong>: '
              'review each flagged row, then tick done or leave it open</p>'
              if n_review else "")
    return (f'<section class="planning-board" id="board"><h2>projects, ranked</h2>{rule}{review}{note}'
            f'{"".join(forms)}{active}</section>',
            f'<section class="planning-board">{archive}</section>')


def _current_plan(index: Index) -> str:
    """The plan documents `planner.current_plan` names, each rendered in full,
    or "plan unknown" with every reason: never an empty plan."""
    from ..index import current_plan

    plan = current_plan.declared(index)
    if plan is None:
        return ""
    source = (f'<a href="{esc(plan.url)}">{esc(plan.source)}</a>' if plan.url
              else esc(plan.source))
    head = f'<h2>current plan</h2><p class="report-meta">from {source}</p>'
    reasons = "".join(f"<li>{esc(r)}</li>" for r in plan.reasons)
    banner = (f'<p class="absent">plan unknown: the planner could not read all of it</p><ul>{reasons}</ul>'
              if reasons else "")
    docs: list[str] = []
    for d in plan.docs:
        title = f'<a href="{esc(d.url)}">{esc(d.title)}</a>' if d.url else esc(d.title)
        body = (document_body({"format": DOCUMENT_MARKDOWN, "text": d.text}, citations.declared(index))
                if d.text is not None else
                f'<p class="absent">{esc(d.unread)}</p>' if d.unread else "")
        docs.append(f"<h3>{title}</h3>{body}")
    return f'<section class="current-plan" id="current-plan">{head}{banner}{"".join(docs)}</section>'


def planner_page(index: Index) -> str:
    """The delivery calendar (alpha-engine-config-I12152): every declared
    project's milestones side by side on one dated axis, then each project's
    milestones with the reason for its state. Declared in config, evaluated
    per request, nothing stored (§5.6)."""
    from ..index import planner

    every = planner.evaluate(index)
    # A project with no dated milestone is a board row only: it has nothing to
    # draw on the calendar, and an empty milestone table is noise.
    projects = [p for p in every if p["milestones"] or p["alerts"]["declared"]]
    if projects:
        sections = "".join(
            f'<h2><a href="{esc(p["url"])}">{esc(p["title"])}</a></h2>'
            f'<p>{_planner_counts(p)}'
            + (f' · owner {esc(p["owner"])}' if p.get("owner") else "")
            + "</p>"
            + _planner_milestone_rows(p, with_items=False)
            + _planner_alerts(p)
            for p in projects)
    elif every:
        sections = '<p class="absent">no project declares a dated milestone</p>'
    else:
        sections = '<p class="absent">no projects declared — the `planner:` config block is empty</p>'
    board_html, archive_html = _planning_board(index)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>planner</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; planner</nav>
<h1>planner</h1>
<p class="pane-question">{esc(planner.PLANNER_QUESTION)}</p>
{index_freshness(index)}
{_current_plan(index)}
{board_html}
<h2>calendar</h2>
{_planner_timeline(projects)}
{sections}
{archive_html}
</body></html>"""


def planner_project_page(index: Index, project_id: str) -> str:
    """One project: each milestone, its reason, and every required item with
    its blockers named, open and blocked first."""
    from ..index import planner

    p = planner.project(index, project_id)
    if p is None:
        return f"""<!doctype html><html><head><meta charset="utf-8">
<title>planner</title></head><body>
<p class="absent">no planner project {esc(project_id)}</p></body></html>"""
    tracker = (f' · <a href="{esc(p["tracker"])}">tracker</a>'
               if p.get("tracker") else "")
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(p["title"])} · planner</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; <a href="/planner">planner</a> &rsaquo; {esc(p["title"])}</nav>
<h1>{esc(p["title"])}</h1>
<p class="pane-question">{esc(planner.PLANNER_QUESTION)}</p>
<p>{_planner_counts(p)}{(' · owner ' + esc(p["owner"])) if p.get("owner") else ""}{tracker}</p>
{index_freshness(index)}
{_planner_timeline([p])}
{_planner_milestone_rows(p, with_items=True)}
{_planner_alerts(p)}
</body></html>"""


def _report_meta(row: dict, lead: str = "") -> str:
    """When a report was published and where its row and object are."""
    parts = [lead] if lead else []
    parts += [f'published {esc(row["at"])}' if row.get("at")
              else '<span class="absent">publish time unknown</span>',
              f'<a href="{esc(row["url"])}">row</a>']
    evidence = row.get("evidence")
    if isinstance(evidence, str) and evidence:
        parts.append(f'source <code>{esc(evidence)}</code>')
    return f'<p class="report-meta">{" · ".join(parts)}</p>'


def _report_text(row: dict, links: Citations | None = None) -> str:
    doc = row.get("document")
    if isinstance(doc, dict):
        return document_body(doc, links)
    why = row.get("document_unavailable")
    reason = f"could not be read ({esc(why)})" if why else "is not carried by its row"
    return (f'<p class="absent">this report\'s text {reason} — '
            f'<a href="{esc(row["url"])}">open its row</a></p>')


def _report_lead(lead: dict | None, links: Citations | None = None) -> str:
    """The declared lead block: one section of each source's newest report,
    above everything else, each naming the report it was cut from. A source
    that could not supply its section says why, with a link to its row."""
    if not lead:
        return ""
    items = []
    for item in lead["items"]:
        if item.get("id") is None:
            items.append(f'<p class="absent">no report — no row matches '
                         f'<code>{esc(item["selector"])}</code></p>')
            continue
        source = f'from <a href="{esc(item["url"])}">{esc(item["label"])}</a>'
        meta = _report_meta(item, source)
        if item.get("section"):
            text = document_body(item["section"], links)
        else:
            text = (f'<p class="absent">{esc(lead["title"])}: '
                    f'{esc(item.get("section_unavailable") or "not found")}</p>')
        items.append(f'<article class="report report-lead-item">{meta}{text}</article>')
    # One row like every report below it, collapsed: it opens on a click
    # (Brian 2026-11-05: a page of fully expanded reports does not read).
    return (f'<details class="report-lead"><summary><h2>{esc(lead["title"])}</h2> '
            f'<span class="report-gist">{len(items)} '
            f'source{"" if len(items) == 1 else "s"}, newest first</span></summary>'
            + "".join(items) + "</details>")


_GIST_MAX = 160


def _report_gist(row: dict) -> str:
    """The first line of prose in a report, shortened: what the collapsed row
    says before it is opened. Headings, rules, tables and fences are skipped;
    markdown emphasis and link syntax are dropped."""
    doc = row.get("document")
    if not isinstance(doc, dict):
        return ""
    fenced = False
    for line in str(doc.get("text") or "").splitlines():
        line = line.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not line or line.startswith(("#", "|", "---", "***", "___", "<")):
            continue
        line = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", line)
        line = re.sub(r"^([-*+]|\d+[.)])\s+", "", line)
        line = re.sub(r"^>\s*", "", line)
        line = re.sub(r"[*_`]+", "", line).strip()
        if line:
            return line if len(line) <= _GIST_MAX else line[:_GIST_MAX - 1].rstrip() + "…"
    return ""


def _report_row(row: dict, links: Citations | None, extra: str = "") -> str:
    """One report as a collapsed row: its label, when it was published and
    its first line; the full text opens on a click."""
    when = f'<span class="report-when">{esc(row["at"][:16].replace("T", " "))}</span>' \
        if row.get("at") else ""
    gist = _report_gist(row)
    gist_html = f'<span class="report-gist">{esc(gist)}</span>' if gist else ""
    cls = f"report report-row {extra}".strip()
    return (f'<details class="{cls}"><summary><span class="report-label">'
            f'{esc(row["label"])}</span>{when}{gist_html}</summary>'
            f'{_report_meta(row)}{_report_text(row, links)}</details>')


def reports_page(index: Index, feed_id: str | None = None) -> str:
    """A report feed: the declared lead block (one section of each source's
    newest report), then every report in the recent window as one collapsed
    row (newest first, full text on a click), then every older report
    as a dated link to its own page. Declared in config, evaluated per
    request over the built index, nothing stored (§5.6)."""
    from ..index import reports

    feeds = reports.declared(index)
    found = reports.feed(index, feed_id)
    head = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">"""
    question = f'<p class="pane-question">{esc(reports.REPORTS_QUESTION)}</p>'
    if found is None:
        what = (f"no report feed {esc(feed_id)}" if feed_id is not None
                else "no report feeds declared — the `reports:` config block is empty")
        return f"""{head}
<title>reports</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; reports</nav>
<h1>reports</h1>
{question}
{index_freshness(index)}
<p class="absent">{what}</p>
</body></html>"""
    f = reports.evaluate(index, found)
    links = citations.declared(index)
    others = " · ".join(
        f'<a href="{esc(o.url)}">{esc(o.title)}</a>' for o in feeds if o.id != found.id)
    switcher = f'<p class="report-feeds">other feeds: {others}</p>' if others else ""
    archive = (f'older reports are kept at <code>{esc(f["archive"])}</code>; '
               if f["archive"] else "")
    window = (f'<p class="list-window">{archive}{f["matched"]} on record. The last '
              f'{f["recent_days"]} days are shown here, newest first; every older '
              f'report is listed by date below and opens on its own page. '
              f'Nothing is deleted.</p>')
    today = ""
    if feed_id is None and len(feeds) > 1:
        # Brian 2026-11-10: the landing page carries every report of the day.
        rows: list[str] = []
        for item in reports.latest_by_feed(index):
            newest = item["latest"]
            if newest is None:
                rows.append(f'<p class="absent"><a href="{esc(item["url"])}">'
                            f'{esc(item["title"])}</a>: no report yet — no row matches '
                            f'<code>{esc(item["selector"])}</code></p>')
                continue
            row = {**newest, "label": f'{item["title"]} · {newest["label"]}'}
            rows.append(_report_row(row, links))
        today = (f'<h2>latest from every feed ({len(feeds)})</h2>'
                 f'<div class="report-rows report-today">{"".join(rows)}</div>')
    latest = f["latest"]
    if latest is None:
        body = (f'<p class="absent">no report yet — no row matches '
                f'<code>{esc(f["selector"])}</code></p>')
    else:
        # Brian 2026-11-05: one small row per report, newest first, each
        # opening to the full text on a click. Nothing is open by default.
        body = (f'<h2>last {f["recent_days"]} days ({1 + len(f["recent"])})</h2>'
                f'<div class="report-rows">'
                + _report_row(latest, links, "report-latest")
                + "".join(_report_row(r, links) for r in f["recent"])
                + "</div>")
        if f["older"]:
            body += (f'<h2>older reports ({len(f["older"])})</h2><ul class="report-archive">'
                     + "".join(
                         f'<li><a href="{esc(r["url"])}">{esc(r["label"])}</a>'
                         + (f' · {esc(r["at"][:10])}' if r.get("at") else "")
                         + "</li>" for r in f["older"])
                     + "</ul>")
    return f"""{head}
<title>{esc(f["title"])} · reports</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; <a href="/reports">reports</a> &rsaquo; {esc(f["title"])}</nav>
<h1>{esc(f["title"])}</h1>
{question}
{index_freshness(index)}
{switcher}
{window}
{today}
{_report_lead(f.get("lead"), links)}
{body}
</body></html>"""


def health_strip(areas: list[dict]) -> str:
    """Home's first element: one tile per declared area, then `unassigned`.
    Each says its own worst state, not-healthy count of total and stalest
    as-of, and links to the area's page. No tile speaks for another area."""
    tiles = []
    for a in areas:
        if a["id"] == "unassigned" and not a["rows"]:
            continue
        worst = a["worst"] or "no rows"
        stale = a["stalest"]
        age = (f'{"stalest" if stale["basis"] == "row" else "latest run"} '
               f'{as_of_html(stale["as_of"])}' if stale
               else '<em class="absent">no freshness stamp</em>')
        unstamped = (f' · {a["unstamped"]} unstamped' if a["unstamped"] else "")
        tiles.append(
            f'<a class="tile health-tile" href="{esc(a["url"])}" '
            f'data-state="{esc(worst)}">'
            f'<div class="tile-label">{esc(a["title"])} '
            f'<span class="chip state-{esc(worst)}">{esc(worst)}</span></div>'
            f'<div class="tile-value">{a["not_healthy"]} '
            f'<span class="tile-unit">not healthy of {a["rows"]}</span></div>'
            f'<div class="tile-meta">{age}{esc(unstamped)}</div></a>')
    return ('<section class="page-section"><h2>system health</h2>'
            f'<div class="tiles">{"".join(tiles)}</div></section>')


def _untriaged(by_priority: dict[str, int]) -> int | None:
    """A day's untriaged count, or None when that day recorded no breakdown."""
    return by_priority.get("untriaged", 0) if by_priority else None


def exception_trend(points: "Sequence[TrendPoint] | None", now_total: int | None = None,
                    now_untriaged: int | None = None) -> str:
    """The not-healthy count, one bar per published day plus today's live
    count, so "is the red going down?" is answered on the page (Brian
    2026-10-29: the console must get materially better every day). The
    untriaged part of each bar is drawn inside it: that is the share no
    tracked issue owns yet, and the one a day's triage should shrink. With no
    trend source declared it renders nothing; with one declared but empty it
    says so rather than drawing a flat line."""
    if points is None:
        return ""
    bars = [(p.date, p.total, _untriaged(getattr(p, "by_priority", None) or {}), False)
            for p in points]
    if not bars:
        # The live "now" bar alone is not a trend: drawn by itself it read
        # 'now - now: 7 -> 7 (0)', a fabricated zero change (codex c6dea540).
        return '<p class="absent">no daily exception counts published yet</p>'
    if now_total is not None:
        bars.append(("now", now_total, now_untriaged, True))
    hi = max(t for _, t, _, _ in bars) or 1
    inner_h = _CHART_H - 2 * _CHART_PAD
    slot = (_CHART_W - 2 * _CHART_PAD) / len(bars)
    bar_w = max(slot * 0.8, 0.5)
    base = _CHART_H - _CHART_PAD
    rects = []
    for i, (label, total, untriaged, live) in enumerate(bars):
        h = max(total / hi * inner_h, 0.5)
        x = _CHART_PAD + i * slot + (slot - bar_w) / 2
        cls = ' class="ts-live"' if live else ""
        rects.append(
            f'<rect x="{x:.2f}" y="{base - h:.2f}" width="{bar_w:.2f}" '
            f'height="{h:.2f}"{cls}>'
            f"<title>{esc(label)}: {total} not healthy</title></rect>")
        if untriaged:
            uh = untriaged / hi * inner_h
            rects.append(
                f'<rect class="ts-untriaged" x="{x:.2f}" y="{base - uh:.2f}" '
                f'width="{bar_w:.2f}" height="{uh:.2f}">'
                f"<title>{esc(label)}: {untriaged} untriaged</title></rect>")
    first, last = bars[0], bars[-1]
    change = last[1] - first[1]
    text = (f"not healthy, {first[0]} – {last[0]}: {first[1]} → {last[1]} "
            f"({'+' if change > 0 else ''}{change}) · lowest {min(t for _, t, _, _ in bars)}")
    known = [(label, u) for label, _, u, _ in bars if u is not None]
    if len(known) >= 2:
        text += f" · untriaged {known[0][1]} → {known[-1][1]} (from {known[0][0]})"
    elif known:
        text += f" · untriaged {known[-1][1]}"
    data = _chart_data("not-healthy", [label for label, _, _, _ in bars], [
        {"label": "published daily", "kind": "bar", "sparse": True,
         "values": [None if live else t for _, t, _, live in bars]},
        *([{"label": "now (live)", "kind": "bar", "sparse": True,
            "values": [t if live else None for _, t, _, live in bars]}]
          if now_total is not None else []),
        # An inset, not a line: the live layer draws it inside each bar, as
        # the SVG above does (codex 5ac08eca053d7630).
        *([{"label": "untriaged", "kind": "inset",
            "values": [u for _, _, u, _ in bars]}] if known else []),
    ], "not healthy")
    return (f'<p class="exception-trend"><svg class="ts-chart"{data} viewBox="0 0 {_CHART_W:g} '
            f'{_CHART_H:g}" preserveAspectRatio="none" role="img" aria-label="{esc(text)}">'
            f"<title>{esc(text)}</title>" + "".join(rects)
            + f'</svg><br><small class="ts-summary">{esc(text)}</small></p>')


def exception_summary(model: "LandingModel", trend: "Sequence[TrendPoint] | None" = None,
                      brief: bool = False) -> str:
    """Home's second element: counts of everything not HEALTHY by state, each
    linked to the full list, plus the decision queue, the transparency gap
    and population completeness. Counts only — the rows are on `/exceptions`."""
    groups: dict[str, int] = {}
    view_rows = model.exception_view.rows if model.exception_view is not None else model.exceptions
    for e in view_rows:
        groups[e.state_value] = groups.get(e.state_value, 0) + 1
    counts = " ".join(
        f'<a class="state-{esc(v)}" href="/exceptions">{groups[v]} {esc(v)}</a>'
        for v in sorted(groups, key=state_rank)) or "0 not healthy"
    # Brian 2026-10-29: home must say how urgent the red is, not only how
    # much. One link per priority tier, P0 first, each to its section.
    from ..index import pages

    tiers: dict[str, int] = {}
    for e in view_rows:
        t = pages.PRIORITY_TIERS[pages.priority_rank(e)]
        tiers[t] = tiers.get(t, 0) + 1
    by_tier = " · ".join(
        f'<a href="/exceptions#tier-{esc(t)}">{tiers.get(t, 0)} {esc(t)}</a>'
        for t in pages.PRIORITY_TIERS if t == "P0" or tiers.get(t))
    gap = model.gap
    gap_txt = (f'{gap["count"]} / {gap["of"]} unreported' if gap.get("computable", True)
               is not False else "transparency gap not computable")
    comp = model.completeness
    comp_txt = (f'{comp["rendered"]} / {comp["of"]}' if comp["ratio"] is not None
                else "unknown")
    return (f'<section class="page-section"><h2>exceptions</h2>'
            f'<p class="list-summary">{counts}</p>'
            + (f'<p class="list-summary">by priority: {by_tier}</p>' if view_rows else "")
            + exception_trend(trend, len(view_rows), tiers.get("untriaged", 0))
            + f'<p><a href="/exceptions">{len(view_rows)} not healthy, by priority</a> · '
            f'<a href="/exceptions#decision-queue">{len(model.queue)} waiting on Brian</a>'
            + ("" if brief else
               f' · {esc(gap_txt)} · population completeness {esc(comp_txt)}')
            + '</p></section>')


def headline_tiles(tiles: list[dict]) -> str:
    """Home's third element: the declared headline tiles, each with its
    staleness and its baseline (or the words "no baseline")."""
    if not tiles:
        return ""
    return ('<section class="page-section"><h2>headlines</h2><div class="tiles">'
            + "".join(_page_tile(t) for t in tiles) + "</div></section>")


def _collapsed_milestones(model: "LandingModel") -> str:
    body = milestones_section(model.milestones, model.milestone_journal)
    if not body.strip():
        return ""
    met = sum(1 for m in model.milestones if m.get("met") == m.get("of"))
    return (f'<details class="milestones-summary"><summary>milestones · {met} of '
            f'{len(model.milestones)} met</summary>{body}</details>')


def _tracked_by(e: Entity) -> str:
    """The issue that tracks this row's fix, linked, or a declared absence."""
    f = e.facets or {}
    ref = f.get("tracked_by")
    if not ref:
        return '<em class="absent">no issue</em>'
    url = f.get("tracked_by_url")
    return f'<a href="{esc(url)}">{esc(ref)}</a>' if url else esc(ref)


def _since_yesterday(delta: dict | None) -> str:
    """What changed against the previous day's list: new rows are chipped in
    the tables below; cleared rows are named here, since they are gone."""
    if delta is None:
        return '<p class="absent">no previous day\'s list to compare with</p>'
    cleared = delta["cleared"]
    names = ", ".join(esc(delta["cleared_labels"].get(i) or i) for i in cleared[:20])
    more = f" and {len(cleared) - 20} more" if len(cleared) > 20 else ""
    return (f'<p class="list-summary">since {as_of_html(delta["taken_at"])}: '
            f'{len(delta["new"])} new · {len(cleared)} cleared</p>'
            + (f'<details><summary>cleared rows</summary><p>{names}{esc(more)}</p></details>'
               if cleared else ""))


def _action_due(a: "Action", today: str) -> str:
    """The due cell: the date, how far away it is, and where it came from."""
    if not a.due:
        return '<em class="absent">no date</em>'
    try:
        days = (datetime.fromisoformat(a.due).date()
                - datetime.fromisoformat(today).date()).days
    except ValueError:
        return esc(a.due)
    rel = ("today" if days == 0 else "tomorrow" if days == 1
           else f"in {days}d" if days > 1 else f"{-days}d overdue")
    cls = "state-failed" if days < 0 else "state-degraded" if days <= 1 else ""
    src = "" if a.due_source == "due" else f'<br><span class="muted">{esc(a.due_source)}</span>'
    return (f'<span class="chip {cls}">{esc(rel)}</span> {esc(a.due)}{src}')


_ANY_TIME = '<em class="absent">any time</em>'


def _ask_html(text: str, org: str) -> str:
    """An Ask with every target it names (a PR, an issue, a page) as a link."""
    from ..index.actions import ask_segments

    return "".join(f'<a href="{esc(u)}">{esc(t)}</a>' if u else esc(t)
                   for t, u in ask_segments(text.replace("`", ""), org))


def _action_row(a: "Action", decl: "ActionsDeclaration", writable: bool, today: str) -> str:
    """One action as a table row: the tick, the ask (title linking its PR when
    it has one, then its first paragraph and its command), when it is due, any bound on when it may
    happen, and how long it has waited. The tick is a form POST, so it works
    with no script; the button is the checkbox."""
    checked = a.done or a.closed or (a.merge_ask and a.pr_state in ("merged", "closed"))
    box = "☑" if checked else "☐"
    # Only a reader's own tick can be unticked here; an action done by its PR
    # merging or by its issue closing is shown ticked, read-only.
    if writable and not a.closed and (a.done or a.actionable or a.agent):
        control = (f'<form method="post" action="/actions/{a.number}" class="action-tick">'
                   f'<input type="hidden" name="done" value="{"0" if a.done else "1"}">'
                   f'<button type="submit" aria-pressed="{"true" if a.done else "false"}" '
                   f'aria-label="{"Untick" if a.done else "Tick"} {esc(a.title)}" '
                   f'title="{"Untick: not done yet" if a.done else "Tick when you have done this"}">'
                   f'<span class="tick-box">{box}</span>'
                   + ('<span class="tick-label">done</span>' if decl.agent_label else "")
                   + '</button></form>')
    else:
        control = f'<span class="action-tick" aria-hidden="true">{box}</span>'
    if a.closed:
        status = ('<div><span class="chip state-healthy">closed'
                  + (f' {esc(str(a.closed_at)[:10])}' if a.closed_at else "") + "</span></div>")
    elif a.merge_ask and a.pr_state in ("merged", "closed"):
        status = (f'<div><span class="chip state-healthy">PR {esc(a.pr_state)} — '
                  "nothing left for you; the issue closes on the next check</span></div>")
    elif a.done and a.ruling:
        status = (f'<div><span class="chip state-healthy">You picked {esc(a.ruling[0])}) '
                  f'{esc(a.ruling[1])}</span> <span class="muted">Agents are carrying it out; '
                  "the issue closes when it has landed.</span></div>")
    elif a.done:
        status = f'<div><span class="chip state-healthy">{esc(decl.done_text)}</span></div>'
    elif a.agent:
        status = ('<div><span class="chip state-degraded">sent back to an agent to re-review'
                  ' — it returns here once fixed</span></div>')
    else:
        status = ""
    # PRs and commands, never the tracking issue (Brian 2026-11-04): the title
    # links the PR when there is one, and the command is shown to copy.
    # The title links the PR only when merging it IS the ask; a PR named as
    # context is linked beside it, so it never reads as the thing to do
    # (Brian 2026-11-05: atlas#656, merged long ago, headed the list).
    title = (f'<a href="{esc(a.pr_url)}">{esc(a.title)}</a>' if a.pr_url and a.merge_ask
             else f"<strong>{esc(a.title)}</strong>")
    ask = _action_ask(a, writable, decl.can_approve, decl.approval_post or "")
    to_merge = _prs_to_merge(a)
    parts: list[str] = []
    if to_merge:
        parts.append(" · ".join(f'<a href="{esc(u)}">merge {esc(r)}</a>' for u, r, _ in to_merge))
    if a.commands:
        n = len(a.commands)
        parts.append(f"run {n} command{'s' if n != 1 else ''}")
    if a.options:
        parts.append("pick an option")
    if a.approval:
        parts.append(f"approve red line {', '.join(map(str, a.approval.red_lines))}")
    if not parts and a.ask:
        parts.append("do the ask, then tick")
    what = " · ".join(parts) or "step"
    return (f'<tr id="a{a.number}" class="action{" action-done" if checked else ""}">'
            f'<td class="action-cell">{control}{_agent_flag(a, decl, writable)}</td>'
            f"<td>{title}"
            # The filer's Ask, as written, first: the plain summary drops "#"
            # from refs like ops#2663 (Brian 2026-12-01).
            + (f'<div class="action-ask">{_ask_html(a.ask, decl.org)}</div>' if a.ask
               else f'<div class="muted">{esc(a.summary)}</div>' if a.summary else "")
            + ask + status + "</td>"
            f"<td>{_action_due(a, today)}</td>"
            f"<td>{esc(a.when) if a.when else _ANY_TIME}</td>"
            f'<td>{what}<br>'
            f'<span class="muted">{as_of_html(a.created_at)}</span></td></tr>')


def _agent_flag(a: "Action", decl: "ActionsDeclaration", writable: bool) -> str:
    """The second box (Brian 2026-11-14): "this is not ready for me, an agent
    must re-review it" (red CI on a PR to merge, a broken command). It writes
    the declared agent label; an agent fixes the ask and removes it."""
    if not (writable and decl.agent_label) or a.closed or a.done:
        return ""
    on = a.agent
    return (f'<form method="post" action="/actions/{a.number}" class="action-tick action-agent">'
            f'<input type="hidden" name="done" value="{"0" if on else "1"}">'
            '<input type="hidden" name="flag" value="agent">'
            f'<button type="submit" aria-pressed="{"true" if on else "false"}" '
            f'aria-label="{"Take back from the agents" if on else "Needs an agent"}: {esc(a.title)}" '
            f'title="{"Take it back: it is ready for you again" if on else "Not ready for you: send it back to an agent to re-review"}">'
            f'<span class="tick-box">{"☑" if on else "☐"}</span>'
            '<span class="tick-label">needs an agent</span>'
            "</button></form>")


def _prs_to_merge(a: "Action") -> list[tuple[str, str, str | None]]:
    """The PRs this ask needs merged (`Action.prs_to_merge`)."""
    return list(a.prs_to_merge)


def _action_options(a: "Action", writable: bool) -> str:
    """The ruling an issue asks for, one button per option (Brian 2026-11-11).
    A pick ticks the action and writes the chosen option on the issue."""
    items: list[str] = []
    for letter, text in a.options:
        rec = (' <span class="chip state-healthy">recommended</span>'
               if letter == a.recommended else "")
        if writable:
            items.append(f'<li><form method="post" action="/actions/{a.number}" class="action-option">'
                         '<input type="hidden" name="done" value="1">'
                         f'<input type="hidden" name="choice" value="{esc(letter)}">'
                         f'<button type="submit">{esc(letter)}</button> {esc(text)}{rec}</form></li>')
        else:
            items.append(f"<li><strong>{esc(letter)}</strong> {esc(text)}{rec}</li>")
    return '<div class="action-run">Decide:<ul class="action-options">' + "".join(items) + "</ul></div>"


def _decision_card(a: "Action", writable: bool, today: str,
                   decl: "ActionsDeclaration | None" = None) -> str:
    """A docket item. Option forms retain the non-script individual POST path."""
    from ..index.actions import due_class, option_card

    due = a.due if a.due_source != "milestone" else None
    state = due_class(due, datetime.fromisoformat(today).date())
    chip = (f'<span class="chip decision-due {state}">{esc(due)} · '
            f'{"within 3 days" if state == "soon" else state}</span>' if state else "")
    head = (f'<h4 class="decision-title"><a href="{esc(a.url)}">{esc(a.title)}</a></h4>'
            f'{chip}<div class="muted">{esc(a.ref)} · opened {as_of_html(a.created_at)}</div>')
    # Brian 2026-11-30: the question first, in the filer's plain words; the
    # context paragraph only after it.
    body = ((f'<p class="decision-ask">{_ask_html(a.ask, decl.org if decl else "nousergon")}</p>'
             if a.ask else "")
            + f'<p class="decision-brief">{esc(a.what or a.summary)}</p>')
    opts: list[str] = []
    for letter, text in a.options:
        rec = letter == a.recommended
        tag, reason = option_card(letter, text)
        label = (f'<span class="decision-letter">{esc(tag)}</span>'
                 f'<span class="decision-text">{esc(reason)}'
                 + (' <span class="chip state-healthy">recommended</span>' if rec else "")
                 + (f'<span class="decision-why">Why {esc(letter)}: {esc(a.rec_reason)}</span>'
                    if rec and a.rec_reason else "") + "</span>")
        cls = "decision-option" + (" decision-rec" if rec else "")
        if writable:
            opts.append(f'<form method="post" action="/actions/{a.number}" class="action-option">'
                        '<input type="hidden" name="done" value="1">'
                        f'<input type="hidden" name="choice" value="{esc(letter)}">'
                        f'<button type="submit" class="{cls}" data-docket-choice="{esc(letter)}"'
                        f' data-option-text="{esc(tag + ": " + reason if tag != letter else letter + ") " + reason)}"'
                        f' aria-pressed="{"true" if rec else "false"}">{label}</button></form>')
        else:
            opts.append(f'<div class="{cls}">{label}</div>')
    more = list(dict.fromkeys([(a.url, "the issue")] + [(u, r) for u, r, _ in a.prs] + list(a.links)))
    resources = '<ul class="action-cmds decision-resources">' + "".join(
        '<li>' + f'<a href="{esc(u)}">{esc(t)}</a>'
        + _action_copy_block(u, "link") + '</li>' for u, t in more) + '</ul>'
    resources += _action_commands(a)
    return (f'<article id="a{a.number}" class="decision docket-decision"'
            f' data-title="{esc(a.title)}" data-recommended="{esc(a.recommended or "")}">{head}{body}'
            f'<div class="decision-options">{"".join(opts)}</div>{resources}'
            + (f'<div class="decision-agent">{_agent_flag(a, decl, writable)}</div>'
               if decl is not None else "") + "</article>")


def _action_copy_block(text: str, kind: str = "command") -> str:
    return (f'<pre class="action-cmd"><code>{esc(text)}</code></pre>'
            '<button type="button" class="action-copy" '
            f'aria-label="Copy this {kind}">copy</button>')


def _action_commands(a: "Action") -> str:
    if not a.commands:
        return ""
    lead = "Run, in order:" if len(a.commands) > 1 else "Run:"
    return (f'<div class="action-run">{lead}<ol class="action-cmds">'
            + "".join('<li>' + (f'<div class="action-step">{esc(lab)}</div>' if lab else "")
                      + _action_copy_block(c) + _login_note(c) + '</li>'
                      for lab, c in zip(a.command_labels or ("",) * len(a.commands),
                                        a.commands, strict=False)) + "</ol></div>")


def _action_approval(a: "Action", can_approve: bool, tap_post: str = "") -> str:
    """A red-line branch waiting for approval of its exact head
    (alpha-engine-config-I14713): the diff, the red line(s), the full SHA, and
    the Approve button when this console holds the approval credential."""
    ask = a.approval
    if ask is None:
        return ""
    lines = ", ".join(map(str, ask.red_lines))
    out = ('<div class="action-run action-approval"><ul class="action-prs">'
           f'<li>Diff: <a href="{esc(ask.diff_url)}">{esc(ask.repo)} {esc(ask.branch)}</a></li>'
           f'<li>Red line: {esc(lines)}</li>'
           f'<li>SHA: <code>{esc(ask.sha)}</code></li></ul>')
    if can_approve:
        out += (f'<form method="post" action="/actions/{a.number}" class="action-option">'
                '<input type="hidden" name="done" value="1">'
                '<input type="hidden" name="flag" value="approve">'
                # The identity this row shows: the server writes the record
                # for it only while it is still the listed ask.
                f'<input type="hidden" name="repo" value="{esc(ask.repo)}">'
                f'<input type="hidden" name="branch" value="{esc(ask.branch)}">'
                f'<input type="hidden" name="sha" value="{esc(ask.sha)}">'
                f'<input type="hidden" name="lines" value="{esc(",".join(map(str, ask.red_lines)))}">'
                f'<button type="submit" aria-label="Approve {esc(ask.branch)} at {esc(ask.sha[:12])}">'
                f'Approve {esc(ask.sha[:12])}</button></form>')
    elif tap_post:
        # Brian 2026-12-10 (aec#15892, "Build the button"): one tap posts this
        # row's exact head to the tap-receipt writer (same origin; Cloudflare
        # Access signs the request, the writer verifies it). The approval
        # writer sweeps the receipt into a record before the next batch.
        out += (f'<form class="redline-tap" data-post="{esc(tap_post)}">'
                f'<input type="hidden" name="repo" value="{esc(ask.repo.split("/", 1)[-1])}">'
                f'<input type="hidden" name="branch" value="{esc(ask.branch)}">'
                f'<input type="hidden" name="sha" value="{esc(ask.sha)}">'
                f'<input type="hidden" name="red_lines" value="{esc(",".join(map(str, ask.red_lines)))}">'
                f'<input type="hidden" name="ask" value="{a.number}">'
                f'<button type="button" data-redline-approve aria-label="Approve {esc(ask.branch)} at '
                f'{esc(ask.sha[:12])}">Approve {esc(ask.sha[:12])}</button></form>'
                '<p class="muted">One tap approves exactly this commit; it rides the next batch. '
                'A later push voids the approval.</p>')
    else:
        # Brian 2026-12-09 (aec#15827): the row stays on his list. Until the
        # console holds the approval credential, a card tap in the Console
        # thread is the approval; the thread records it for this exact SHA
        # (redline_tap_record.py, then redline-approval-write.yml, option A).
        out += ('<p>Approve it on the card for this branch in the Console thread: one tap '
                'approves exactly this commit. A later push voids the approval.</p>')
    return out + "</div>"


def _action_ask(a: "Action", writable: bool = False, can_approve: bool = False, tap_post: str = "") -> str:
    """The ask, spelled out (Brian 2026-11-05): every PR to merge, linked,
    then every command to run, each in its own copy box. The row is one line
    until opened, so this is what an opened row shows."""
    if a.closed or not a.actionable:
        return ""
    to_merge = _prs_to_merge(a)
    lines = []
    for u, r, st in to_merge:
        lines.append(f'<li>Merge <a href="{esc(u)}">{esc(r)}</a>'
                     + (f" ({esc(st)})" if st and st != "open" else "") + "</li>")
    for u, r, st in a.prs:
        if (u, r, st) not in to_merge:
            lines.append(f'<li class="muted">Related <a href="{esc(u)}">{esc(r)}</a>'
                         + (f" ({esc(st)})" if st else "") + "</li>")
    out = f'<ul class="action-prs">{"".join(lines)}</ul>' if lines else ""
    out += _action_approval(a, can_approve, tap_post)
    if a.sign_in_gap:
        # aec#15227: a pasted line failed on an expired session. Until the
        # issue signs in first, its lines are not his to run.
        out += (f'<p class="muted">Not yours yet: the issue {esc(a.sign_in_gap)}, so its lines '
                'fail on an expired session. Agents add the sign-in line, then it moves up. '
                f'<a href="{esc(a.url)}">Open the issue</a>.</p>')
    elif a.options:
        out += _action_options(a, writable)
    elif not a.has_step:
        out += ('<p class="muted">No command, PR or options yet: agents are working it. '
                f'<a href="{esc(a.url)}">Open the issue</a>.</p>')
    out += _action_commands(a)
    return out


def _login_note(cmd: str) -> str:
    """Which browser sign-in the command may open, so the right one is used."""
    from ..index.actions import logins
    names = logins(cmd)
    if not names:
        return ""
    return (f'<div class="muted">If a browser sign-in opens: {esc(" · ".join(names))}.</div>')


def _actions_table(rows: "Sequence[Action]", decl: "ActionsDeclaration", today: str) -> str:
    return ('<table class="actions"><thead><tr><th aria-label="done"></th><th>action</th>'
            '<th>due</th><th>when it can happen</th><th>what · opened</th></tr></thead><tbody>'
            + "".join(_action_row(a, decl, decl.writable, today) for a in rows)
            + "</tbody></table>")


def action_row(index: Index, number: int) -> str:
    """One action's row as `/actions` would render it now: what a script-side
    tick swaps in once the tracker has accepted the label (`console.js`)."""
    from ..index import actions

    found = actions.listing(index)
    a = next(a for a in found.actions if a.number == number)
    decl = found.declaration
    return _action_row(a, decl, decl.writable, render_now().date().isoformat())


def action_section(index: Index, a: "Action") -> str:
    """Which part of `/actions` the row belongs in now: ``todo``, ``agents``
    ``upcoming``, or ``done``. The script moves a ticked row accordingly."""
    from ..index import actions

    found = actions.listing(index)
    if found is not None:
        if a.upcoming_on(found.today):
            return "upcoming"
        if any(x.number == a.number for x in found.not_ready):
            return "agents"
    return "todo" if a.actionable else "done"


#: The only URL a pull-request row may link to: an https GitHub pull request,
#: owner and repo in GitHub's allowed characters, nothing after the number. The
#: URL comes from the host's API answer, so any other URL (``javascript:``
#: included) is shown as text, never as an href.
_GITHUB_PR_URL = re.compile(
    r"https://github\.com/[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/(?!\.{1,2}/)[A-Za-z0-9._-]{1,100}/pull/[1-9][0-9]*",
    re.ASCII)


def _waiting_section(found: "Listing") -> str:
    """Pull requests only the operator may merge: the open PRs labelled as asks, ready ones first,
    each with what it still waits on. A failed read is shown as an error, not as an empty list."""
    out = '<section class="actions-reach"><h2>Pull requests for you to merge</h2>'
    if found.waiting_error:
        return out + f'<p class="state-MISSED">could not read the pull requests: {esc(found.waiting_error)}</p></section>'
    # Read failures are agent work, not the operator's: one line, details folded.
    if found.waiting_errors:
        errs = list(found.waiting_errors)
        out += (f'<details class="reach-errors"><summary class="state-MISSED">'
                f'{len(errs)} repositor{"ies" if len(errs) != 1 else "y"} could not be read (agent work, '
                'nothing for you)</summary><ul>'
                + "".join(f'<li>{esc(e)}</li>' for e in errs) + '</ul></details>')
    if not found.waiting:
        return out + '<p class="muted">None waiting.</p></section>'
    rows = ""
    for r in found.waiting:
        ref = f"{str(r.get('repo', '?')).split('/')[-1]}#{r.get('number', '?')}"
        url = str(r.get("url", ""))
        link = (f'<a href="{esc(url)}">{esc(ref)}</a>' if _GITHUB_PR_URL.fullmatch(url)
                else f'{esc(ref)} <span class="state-MISSED">not a GitHub pull request link: {esc(url)}</span>')
        waits = str(r.get("reason", "")) or "ready to merge"
        rows += (f'<tr><td>{link}</td>'
                 f'<td>{esc(str(r.get("title", "")))}</td><td>{esc(str(r.get("age_days", "")))}d</td>'
                 f'<td>{esc(str(r.get("mergeable", "")))}</td><td>{esc(waits)}</td></tr>')
    return (out + '<p class="muted">Each was refused by the merge bot as one only you may merge, or was '
            'labelled by hand. Merging or closing it takes it off this list.</p>'
            '<table class="actions"><thead><tr><th>PR</th><th>title</th><th>age</th>'
            '<th>mergeable</th><th>waiting on</th></tr></thead><tbody>'
            + rows + '</tbody></table></section>')


def actions_page(index: Index, notice: str | None = None) -> str:
    """Your actions (`index/actions.py`): every open issue carrying a declared
    label, not yet done first, oldest first. A tick writes the done label to
    the issue; somebody then checks the work and closes it."""
    from ..index import actions

    found = actions.listing(index)
    if found is None:
        body = ('<p class="absent">no actions are declared — the `actions:` '
                'config block is empty</p>')
        title = "Your actions"
    else:
        decl = found.declaration
        title = decl.title
        done = list(found.done)
        if found.error:
            body = (f'<p class="absent">could not read the actions from '
                    f'{esc(decl.org)}/{esc(decl.repo)}: {esc(found.error)}</p>')
        else:
            where = " or ".join(f"<code>{esc(lab)}</code>" for lab in decl.labels)
            decisions, steps, waiting = (list(found.decisions), list(found.steps),
                                         list(found.not_ready))
            fixing = list(found.needs_fixing)
            body = (f'<p>{len(decisions) + len(steps)} to do · {len(done)} done · '
                    f'{len(waiting)} with agents · '
                    + (f'{len(decisions)} decisions · {len(fixing)} needs fixing · ' if fixing else '')
                    + f'issues labelled {where} in '
                    f'<a href="https://github.com/{esc(decl.org)}/{esc(decl.repo)}/issues">'
                    f'{esc(decl.org)}/{esc(decl.repo)}</a></p>')
            if found.truncated:
                body += (f'<p class="state-MISSED">more open actions than this console '
                         f'reads ({actions.MAX_PAGES * actions.MAX_ACTIONS} per label); '
                         f'the rest are on the tracker only</p>')
            if not decl.writable:
                body += ('<p class="absent">ticking is off on this console (no '
                         'write_token_command) — tick on the issue instead</p>')
            today = found.today
            # Brian 2026-11-11: decisions first, then commands and PRs; a row
            # with neither is off the list and shown apart, with agents.
            if decisions:
                body += ('<section class="actions-docket"><h2>Decisions</h2>'
                         '<p class="muted">Select options, then submit the decisions below.</p>'
                         '<noscript>Without JavaScript, each option submits its own ruling.</noscript>'
                         + "".join(f'<section class="decision-group"><h3 class="decision-project">{esc(name)}</h3>'
                                   + "".join(_decision_card(a, decl.writable, today, decl) for a in rows)
                                   + '</section>' for name, rows in found.decision_groups)
                         + '</section>')
            if steps:
                body += ("<h2>Commands and PRs</h2>"
                         + _actions_table(steps, decl, today))
            if not decisions and not steps and not fixing:
                body += '<p class="absent">Nothing to do.</p>'
            upcoming = found.upcoming
            if upcoming:
                body += ('<section class="actions-upcoming"><h2>Upcoming</h2><ul>'
                         + "".join(f'<li id="a{a.number}"><a href="{esc(a.url)}">{esc(a.title)}</a>'
                                   f' · <time datetime="{esc(a.not_before)}">{esc(a.not_before)}</time>'
                                   ' · not before</li>' for a in upcoming)
                         + '</ul></section>')
            if fixing:
                body += ('<section class="actions-fixing">'
                         '<h2>Decisions agents are rewriting</h2>'
                         '<p class="muted">Not yours yet: each is missing what a decision needs '
                         'to read at a glance. Agents rewrite it, then it moves up to Decisions.</p><ul>'
                         + "".join(f'<li><a href="{esc(a.url)}">{esc(a.ref)}: {esc(a.title)}</a>'
                                   f' — {esc("; ".join(a.plain_faults))}</li>' for a in fixing)
                         + '</ul></section>')
            if waiting:
                body += ('<details class="actions-waiting"><summary><h2>With agents · '
                         f'{len(waiting)}</h2></summary>'
                         '<p class="muted">Nothing for you here: either no command, PR or '
                         'options yet, or you sent it back with "needs an agent". Agents work '
                         'these until each needs one specific step from you, then it moves up.</p>'
                         + _actions_table(waiting, decl, today) + "</details>")
            # Brian 2026-11-05: the list is actionable only; everything else
            # is an archive, ticked.
            if done:
                body += ('<details class="actions-done"><summary><h2>Done · '
                         f'{len(done)}</h2></summary>' + _actions_table(done, decl, today)
                         + "</details>")
            if decisions:
                missing = sum(a.recommended not in dict(a.options) for a in decisions)
                summary = (f"{missing} decisions need a selection" if missing
                           else f"{len(decisions)} decisions, all as recommended")
                body += ('<aside class="docket-bar" aria-label="Submit decisions">'
                         f'<div class="docket-summary" role="status">{summary}</div>'
                         '<button type="button" class="docket-submit"'
                         + (' disabled' if not decl.writable or missing else '')
                         + '>Submit decisions</button></aside>')
            body += _waiting_section(found)
            if found.archive_error:
                body += (f'<p class="absent">could not read closed actions: '
                         f'{esc(found.archive_error)}</p>')
    note = f'<p class="notice">{esc(notice)}</p>' if notice else ""
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; {esc(title)}</nav>
<h1>{esc(title)}</h1>
<p class="pane-question">{esc(actions.ACTIONS_QUESTION)}</p>
{index_freshness(index)}
{note}
{body}
</body></html>"""


def exceptions_page(index: Index) -> str:
    """Every not-HEALTHY row, one tier per priority: P0, untriaged, P1-P3
    (CN-4.3 `.2`, Brian 2026-10-28 18:13Z). Within a tier, worst state first,
    then the oldest. Runs fold to the newest per job and state, as on the
    landing view, and a folded row says how many runs it stands for."""
    from ..index import pages

    model = index.landing_model()
    view = model.exception_view
    rows = pages.by_priority(list(view.rows))
    labels = _with_run_counts(view.labels, view.runs)
    tiers: dict[str, list[Entity]] = {}
    for e in rows:
        tiers.setdefault(pages.PRIORITY_TIERS[pages.priority_rank(e)], []).append(e)
    from ..index import baseline as _baseline

    delta = _baseline.compare(
        index.exceptions_baseline(), [e.id for e in rows],
        {e.id: _baseline.row_key(e.id, e.kind.value, e.state_value, view.jobs.get(e.id))
         for e in rows})
    new_ids = set(delta["new"]) if delta else set()
    counts = " · ".join(
        f'<a href="#tier-{esc(t)}">{len(tiers[t])} {esc(t)}</a>'
        for t in pages.PRIORITY_TIERS if t in tiers)
    body = "".join(
        f'<h2 id="tier-{esc(t)}">{esc(t)} · {len(tiers[t])}</h2>'
        "<table><thead><tr><th>what</th><th>state</th><th>tracked by</th>"
        "<th>owner</th><th>as-of</th><th>evidence</th></tr></thead><tbody>"
        + "".join(
            f'<tr class="state-{esc(e.state_value)}">'
            f'<td><a href="{esc(path_for_entity(e.kind, e.id))}">{esc(labels.get(e.id) or e.id)}</a>'
            + (' <span class="chip">new</span>' if e.id in new_ids else "") + '</td>'
            f'<td><span class="chip">{esc(state_text(e))}</span></td>'
            f'<td>{_tracked_by(e)}</td>'
            f'<td>{esc((e.facets or {}).get("owner") or "—")}</td>'
            f'<td>{as_of_html(e.provenance.as_of)}</td>'
            + (f'<td><a href="{esc(e.provenance.evidence)}">evidence</a></td>'
               if e.provenance.evidence else '<td><em class="absent">no link</em></td>')
            + "</tr>" for e in tiers[t])
        + "</tbody></table>"
        for t in pages.PRIORITY_TIERS if t in tiers
    ) or '<p class="absent">No exceptions — every row is HEALTHY.</p>'
    folded = (f" (from {len(model.exceptions)} rows; each job's runs fold to the newest)"
              if len(rows) != len(model.exceptions) else "")
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>exceptions</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; exceptions</nav>
<h1>what is wrong</h1>
<p class="pane-question">{esc(pages.EXCEPTIONS_QUESTION)}</p>
{index_freshness(index)}
<p class="list-summary">{len(rows)} not healthy{esc(folded)} · {counts}</p>
{_since_yesterday(delta)}
{exception_trend(index.exceptions_trend(), len(rows), len(tiers.get("untriaged", ())))}
{body}
<h2 id="decision-queue">waiting on Brian · {len(model.queue)}</h2>
{_table(model.queue, labels=model.queue_labels)}
</body></html>"""


def _page_controls(pg: dict) -> str:
    """The range and variable pickers: a plain GET form, so the chosen state
    is the URL (§3.2) and the page works with no script at all."""
    rng = pg["range"]
    opts = "".join(
        f'<option value="{esc(o)}"{" selected" if o == rng["value"] else ""}>{esc(o)}</option>'
        for o in rng["options"])
    parts = [f'<label>range <select name="range">{opts}</select></label>']
    for v in pg["variables"]:
        # A `default_newest` variable has no "all": empty means the newest.
        choices = ('<option value="">all</option>' if v["all"] is not False else "") + "".join(
            f'<option value="{esc(o)}"{" selected" if o == v["value"] else ""}>{esc(o)}</option>'
            for o in v["options"])
        parts.append(f'<label>{esc(v["name"])} <select name="{esc(v["name"])}">'
                     f'{choices}</select></label>')
    if pg.get("sort"):
        # Re-applying the range or a variable keeps the reader's sort.
        parts.append(f'<input type="hidden" name="sort" value="{esc(pg["sort"])}">')
    since = (f' <small>since {esc(rng["since"])}</small>' if rng["since"] else "")
    return (f'<form class="page-controls" method="get" action="{esc(pg["url"])}">'
            + " ".join(parts) + ' <button type="submit">apply</button>'
            + since + "</form>")


#: The tile `absent` text for a selector that matched no row (`pages._tile`).
_NO_ROW = "no row matches the selector"


def _empty_note(sec: dict) -> str:
    """A section's declared empty-state text, or nothing. Shown BESIDE the
    selector that matched no row, never instead of it."""
    return f'{esc(sec["empty"])} · ' if sec.get("empty") else ""


def _page_tile(t: dict, empty: str = "") -> str:
    """One headline tile: label, value with unit, state, baseline, staleness.
    Staleness and baseline are always present — the absence of either is
    rendered as a word, never as a blank (products/console.md § Navigation)."""
    if t.get("id") is None:
        return (f'<div class="tile"><div class="tile-label">{esc(t["label"])}</div>'
                f'<p class="absent">{empty if t["absent"] == _NO_ROW else ""}{esc(t["absent"])} — <code>{esc(t["selector"])}</code></p></div>')
    head = (f'<div class="tile-label"><a href="{esc(t["url"])}">{esc(t["label"])}</a> '
            f'<span class="chip">{esc(t["state"])}</span></div>')
    if "absent" in t:
        body = f'<p class="absent">{esc(t["absent"])}</p>'
    else:
        unit = f' <span class="tile-unit">{esc(t["unit"])}</span>' if t.get("unit") else ""
        base = t["baseline"]
        if not base["declared"] or base["value"] is None:
            baseline = "no baseline"
        else:
            baseline = (f'{esc(t.get("versus_baseline") or "vs")} baseline '
                        f'{esc(base["value"])}')
        defect = (f'<div class="absent">{esc(t["defect"])}</div>' if t.get("defect") else "")
        whole = (f' <span class="tile-unit">of {esc(t["of"]["text"])}</span>'
                 if t.get("of") else "")
        also = ""
        if t.get("also"):
            also = ('<div class="tile-meta tile-also">' + " · ".join(
                f'{esc(a["label"])} {esc(a["text"])}'
                + (f' <span class="tile-unit">{esc(a["unit"])}</span>' if a.get("unit") else "")
                + (f' <small class="absent">{esc(a["defect"])}</small>' if a.get("defect") else "")
                for a in t["also"]) + "</div>")
        body = (f'<div class="tile-value">{esc(t["text"])}{unit}{whole}</div>'
                f'{also}<div class="tile-meta">{baseline}</div>{defect}')
    return (f'<div class="tile state-{esc(t["state"])}">{head}{body}'
            f'<div class="tile-meta">{as_of_html(t.get("as_of"))}</div></div>')


def _sort_header(col: str, sec: dict, pg: dict | None, label: str | None = None) -> str:
    """A column header; a link to sort by it when the table lists it sortable.

    Clicking the active column flips its direction; any other sortable column
    sorts ascending. The link keeps the page's range and variables (§3.2)."""
    from urllib.parse import urlencode

    sort = sec.get("sort")
    shown = label or col
    if not sort or col not in sort["sortable"] or pg is None:
        return f"<th>{esc(shown)}</th>"
    active = sort.get("value") or ""
    nxt = f"-{col}" if active == col else col
    mark = " ▲" if active == col else " ▼" if active == f"-{col}" else ""
    href = f'{pg["url"]}?{urlencode({**pg.get("query", {}), "sort": nxt})}'
    aria = (' aria-sort="ascending"' if active == col else
            ' aria-sort="descending"' if active == f"-{col}" else "")
    return (f'<th{aria}><a class="sort" href="{esc(href)}" title="sort by {esc(col)}">'
            f'{esc(shown)}{mark}</a></th>')


def _plain_value(f: Field | None, signed: bool) -> tuple[str, str]:
    """A value written for a reader, and its tone class: 12.03%, $45,730,
    891, #19, 1.3 bps. A missing value is a dash. A signed value carries
    its sign in the text (+891, -$31,518); the tone only repeats it."""
    if f is None or f.value is None or f.value == "":
        return "—", ""
    v = f.value
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return str(v), ""
    x = float(v)
    unit = (f.unit or "").lower()
    sign = ("+" if x > 0 else "-" if x < 0 else "") if signed else ("-" if x < 0 else "")
    a = abs(x)
    if unit in ("pct", "%", "percent"):
        text = f"{a:,.2f}%"
    elif unit in ("usd", "$"):
        text = f"${a:,.0f}"
    elif unit == "rank":
        text = f"#{a:,.0f}"
    elif unit == "bps":
        text = f"{a:,.1f} bps"
    elif f.render is Render.COUNT or unit in ("shares", "count", "names"):
        text = f"{a:,.0f}"
    else:
        text = f"{a:.4g}"
    tone = (" num-pos" if x > 0 else " num-neg" if x < 0 else "") if signed else ""
    return sign + text, tone


def _plain_table(ents: list[Entity], sec: Mapping[str, object],
                 pg: dict[str, object] | None, links: Citations | None) -> str:
    """A plain table (`plain: true`): the declared labels as headers, values
    written for a reader, the first column linking each row's own page, and
    no provenance columns (they stay on the row's page)."""
    from . import markdown

    cols = cast("list[str]", sec["columns"])
    labels = cast("dict[str, str]", sec.get("labels") or {})
    signed = set(cast("list[str]", sec.get("signed") or []))
    head = "".join(_sort_header(c, cast("dict[str, object]", sec), pg, labels.get(c, c))
                   for c in cols)
    body: list[str] = []
    for e in ents:
        raw_fields = cast("Mapping[str, object] | None", e.detail.get("fields"))
        by_name = {f.name: f for f in parse_fields(raw_fields)}
        cells: list[str] = []
        for i, c in enumerate(cols):
            field = by_name.get(c)
            text, tone = _plain_value(field, c in signed)
            numeric = field is not None and _is_num(field.value)
            cls = ("num" if numeric else "txt") + tone
            chart = (_timeseries_html(field, by_name.get(field.of or ""))
                     if field is not None and field.render is Render.TIMESERIES else None)
            if i == 0:
                inner = f'<a href="{esc(e.route)}">{esc(text)}</a>'
            elif chart is not None:
                # A series is drawn, never printed as its raw list (Brian
                # 2026-12-03: one cost table with each line's month-to-date
                # trend beside its budget and forecast).
                inner, cls = chart, "txt"
            elif field is not None and field.render is Render.LINK:
                inner = markdown.link_value(text, links)
            else:
                inner = esc(text)
            cells.append(f'<td class="{cls}">{inner}</td>')
        body.append(f"<tr>{''.join(cells)}</tr>")
    total = cast("int", sec["total"])
    more = (f'<p class="list-window">showing {len(ents)} of {total}</p>'
            if total > len(ents) else "")
    table_class = "plain sticky-first-column" if sec.get("sticky_first_column") else "plain"
    return (f'<div class="table-wrap"><table class="{table_class}"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div>{more}')


def _is_num(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _page_rows(index: Index, sec: dict, links: Citations | None, pg: dict | None = None) -> str:
    ents = [index.entity(r["id"]) for r in sec["rows"]]
    ents = [e for e in ents if e is not None]
    if not ents:
        what = ("nothing is wrong here" if sec["type"] == "exceptions" and sec["matched"]
                else f'{_empty_note(sec)}no row matches <code>{esc(sec["selector"])}</code>'
                if not sec["matched"] else "no row inside the selected range")
        return f'<p class="absent">{what}</p>'
    cols = sec["columns"]
    if cast("Mapping[str, object]", sec).get("plain"):
        return _plain_table(ents, cast("Mapping[str, object]", sec),
                            cast("dict[str, object] | None", pg), links)
    labels = {r["id"]: r["label"] for r in sec["rows"]}
    tick = sec.get("tick")
    if tick:
        marks = {r["id"]: r.get("tick") or {} for r in sec["rows"]}
        rows = "".join(_with_tick(row(e, cols, labels.get(e.id), links),
                                  _tick_cell(tick, marks.get(e.id, {}), e, pg)) for e in ents)
    else:
        rows = "".join(row(e, cols, labels.get(e.id), links) for e in ents)
    more = (f'<p class="list-window">showing {len(ents)} of {sec["total"]}</p>'
            if sec["total"] > len(ents) else "")
    tick_head = f'<th aria-label="{esc(tick["label"])}">{esc(tick["label"])}</th>' if tick else ""
    return (f"<table><thead><tr>{tick_head}<th>id</th><th>state</th>"
            + "".join(_sort_header(c, sec, pg) for c in cols)
            + "<th>source</th><th>as-of</th><th>evidence</th></tr></thead>"
            + f"<tbody>{rows}</tbody></table>{more}")


def _decision_value(value: object) -> str:
    return "" if value is None else str(value).strip()


def _change_html(change: dict[str, object]) -> str:
    """The "change" choices a card opens: one select per declared body field."""
    fields = cast("list[dict[str, object]]", change["fields"])
    selects = ""
    for fld in fields:
        name = str(fld["name"])
        options = cast("list[list[str]]", fld["options"])
        selects += (f'<label>{esc(name.replace("_", " "))}<select name="{esc(name)}">'
                    + "".join(f'<option value="{esc(v)}">{esc(lbl)}</option>' for v, lbl in options)
                    + "</select></label>")
    label = str(change["label"])
    return (f'<details class="decision-change"><summary>{esc(label)}</summary>'
            f'{selects}<button type="button" class="decision-option"'
            f' data-choice="{esc(change["value"])}" data-change="1">'
            f'<span class="decision-text">Save: {esc(label)}</span></button></details>')


def _decision_form(act: dict[str, object], values: dict[str, object]) -> str:
    """A card's form: the posted values, the note and the declared buttons.
    The buttons are plain buttons; `console.js` posts the JSON body."""
    sent = [str(act["key"]), *cast("list[str]", act["send"])]
    hidden = "".join(
        f'<input type="hidden" name="{esc(n)}" value="{esc(_decision_value(values.get(n)))}">'
        for n in sent)
    note = ('<label class="decision-note">Note (optional)'
            '<textarea name="note" rows="2" maxlength="2000"></textarea></label>'
            if act["note"] else "")
    buttons = "".join(
        f'<button type="button" class="decision-option{" decision-rec" if c["primary"] else ""}"'
        f' data-choice="{esc(c["value"])}"><span class="decision-text">{esc(c["label"])}</span>'
        "</button>" for c in cast("list[dict[str, object]]", act["choices"]))
    change = act["change"]
    more = _change_html(cast("dict[str, object]", change)) if change else ""
    return (f'<form class="page-act" data-post="{esc(act["post"])}"'
            f' data-choice-field="{esc(act["choice_field"])}">{hidden}{note}'
            f'<div class="decision-options">{buttons}</div>{more}'
            '<noscript><p class="absent">Deciding here needs JavaScript.</p></noscript></form>')


def _page_decisions(sec: dict[str, object], demo: bool = False) -> str:
    """A `decisions` section (Brian 2026-11-13: decide on the page you are
    reading, not on a second one). Each row is a card: its headline, its
    labelled fields, a note, and the declared buttons. A button posts JSON
    to the section's declared writer path from the reader's browser
    (`console.js`); the console serves no write and holds no grant. A demo
    shows the cards without the buttons."""
    rows = cast("list[dict[str, object]]", sec["rows"])
    if not rows:
        what = (f'{_empty_note(sec)}no row matches <code>{esc(sec["selector"])}</code>'
                if not sec["matched"] else "no row inside the selected range")
        return f'<p class="absent">{what}</p>'
    act = cast("dict[str, object]", sec["act"])
    labels = cast("list[list[str]]", sec["labels"])
    headline_field = act["headline"]
    cards: list[str] = []
    for r in rows:
        values = cast("dict[str, object]", r["fields"])
        key = _decision_value(values.get(str(act["key"])))
        headline = _decision_value(values.get(str(headline_field))) if headline_field else ""
        facts = "".join(
            f"<dt>{esc(label)}</dt><dd>{esc(_decision_value(values.get(name)))}</dd>"
            for name, label in labels if _decision_value(values.get(name)))
        head = (f'<h3 class="decision-title">{esc(headline or r["label"])}</h3>'
                f'<div class="muted">{as_of_html(cast("str | None", r["as_of"]))} · '
                f'<a href="{esc(r["url"])}">details and evidence</a></div>')
        dl = f'<dl class="decision-facts">{facts}</dl>' if facts else ""
        if demo or not key:
            why = ("" if demo else f'<p class="absent">this row has no {esc(act["key"])}, '
                   "so it cannot be decided here</p>")
            cards.append(f'<article class="decision page-decision">{head}{dl}{why}</article>')
            continue
        anchor = "dc-" + re.sub(r"[^A-Za-z0-9_-]", "-", key)[:80]
        cards.append(f'<article id="{esc(anchor)}" class="decision page-decision">'
                     f"{head}{dl}{_decision_form(act, values)}</article>")
    total = cast("int", sec["total"])
    more = (f'<p class="list-window">showing {len(rows)} of {total}</p>'
            if total > len(rows) else "")
    return f'<div class="page-decisions">{"".join(cards)}</div>{more}'


def _open_decisions(index: Index) -> "tuple[ActionsDeclaration, list[Action]] | None":
    """The open decisions /actions shows, for a page that embeds them."""
    from ..index import actions

    found = actions.listing(index)
    if found is None or found.error:
        return None
    return found.declaration, list(found.decisions)


def _named_decisions(text: str, decisions: "list[Action]") -> "list[Action]":
    """The decisions a post's text names, by issue URL or ref (``repo-I<n>``,
    ``aec#<n>`` for the config repo), in the order /actions lists them."""
    named: list[Action] = []
    for a in decisions:
        url = re.escape(a.url.rstrip("/"))
        refs = [rf"{url}(?![0-9])", rf"\b{re.escape(a.ref)}(?![0-9])"]
        if a.ref.startswith("alpha-engine-config-I"):
            refs.append(rf"\baec#{a.number}(?![0-9])")
        if a.url and any(re.search(r, text) for r in refs):
            named.append(a)
    return named


def _page_posts(sec: dict[str, object], links: Citations | None,
                decisions: "tuple[ActionsDeclaration, list[Action]] | None" = None) -> str:
    """A `posts` section: one card per row, like a feed of posts. The card's
    headline, its labelled facts on one line, then its body field rendered
    as markdown in full, through the one document path (`document_body`), so
    the text is shown exactly as a carried document is and never as HTML."""
    rows = cast("list[dict[str, object]]", sec["rows"])
    if not rows:
        what = (f'{_empty_note(sec)}no row matches <code>{esc(sec["selector"])}</code>'
                if not sec["matched"] else "no row inside the selected range")
        return f'<p class="absent">{what}</p>'
    labels = cast("list[list[str]]", sec["labels"])
    headline_field = sec.get("headline")
    body_field = str(sec["body"])
    cards: list[str] = []
    fields = cast("list[str]", sec.get("decision_fields") or [])
    today = render_now().date().isoformat()
    shown: list[Action] = []
    for r in rows:
        values = cast("dict[str, object]", r["fields"])
        headline = _decision_value(values.get(str(headline_field))) if headline_field else ""
        asked = ""
        if decisions is not None and fields:
            said = " ".join(_decision_value(values.get(f)) for f in fields)
            named = [a for a in _named_decisions(said, decisions[1]) if a not in shown]
            shown.extend(named)
            asked = "".join(_decision_card(a, decisions[0].writable, today, decisions[0])
                            for a in named)
            if asked:
                asked = f'<div class="post-decisions">{asked}</div>'
        facts = " · ".join(
            f'<span class="post-fact"><span class="muted">{esc(label)}</span> '
            f"{markdown_link_text(_decision_value(values.get(name)), links)}</span>"
            for name, label in labels if _decision_value(values.get(name)))
        text = values.get(body_field)
        body = (document_body({"format": DOCUMENT_MARKDOWN, "text": str(text)}, links)
                if isinstance(text, str) and text.strip()
                else '<p class="absent">nothing written yet</p>')
        cards.append(
            f'<article class="post page-post"><h3 class="post-title">'
            f'<a href="{esc(r["url"])}">{esc(headline or r["label"])}</a></h3>'
            f'<div class="muted">{as_of_html(cast("str | None", r["as_of"]))}</div>'
            + (f'<p class="post-facts">{facts}</p>' if facts else "")
            + f"{asked}{body}</article>")
    total = cast("int", sec["total"])
    more = (f'<p class="list-window">showing {len(rows)} of {total}</p>'
            if total > len(rows) else "")
    bar = ""
    if shown and decisions is not None:
        # The same bar /actions carries: console.js gathers every docket card
        # on the page and posts each changed ruling to its issue.
        missing = sum(a.recommended not in dict(a.options) for a in shown)
        summary = (f"{missing} decisions need a selection" if missing
                   else f"{len(shown)} decisions, all as recommended")
        bar = ('<aside class="docket-bar" aria-label="Submit decisions">'
               f'<div class="docket-summary" role="status">{summary}</div>'
               '<button type="button" class="docket-submit"'
               + (' disabled' if not decisions[0].writable or missing else '')
               + '>Submit decisions</button></aside>')
    return f'<div class="page-posts">{"".join(cards)}</div>{more}{bar}'


def markdown_link_text(value: str, links: Citations | None) -> str:
    """A short fact with its bare URLs and declared citations linked."""
    from . import markdown

    return markdown.link_text(value, links)


def _with_tick(row_html: str, cell: str) -> str:
    """``row_html`` with ``cell`` as its first cell."""
    head, rest = row_html.split(">", 1)
    return f"{head}>{cell}{rest}"


def _tick_cell(tick: dict, mark: dict, ent: Entity, pg: dict | None) -> str:
    """A row's list tick (`index/ticks.py`): a form POST, so it works with no
    script; the button is the checkbox."""
    from urllib.parse import urlencode

    key, done = mark.get("key"), bool(mark.get("done"))
    box = "☑" if done else "☐"
    label = tick["label"]
    if not key or not tick.get("writable"):
        why = "no key on this row" if not key else f"the {tick['list']} list could not be read"
        cell = f'<span class="action-tick" title="{esc(why)}" aria-hidden="true">{box}</span>'
    else:
        back = ""
        if pg is not None:
            q = pg.get("query") or {}
            back = pg["url"] + (f"?{urlencode(q)}" if q else "")
        cell = (f'<form method="post" action="/ticks/{esc(tick["list"])}" class="action-tick">'
                f'<input type="hidden" name="key" value="{esc(key)}">'
                f'<input type="hidden" name="done" value="{"0" if done else "1"}">'
                f'<input type="hidden" name="back" value="{esc(back)}">'
                f'<button type="submit" aria-pressed="{"true" if done else "false"}" '
                f'aria-label="{"Unmark" if done else "Mark"} {esc(ent.id)} {esc(label)}" '
                f'title="{"Unmark: not " + esc(label) + " yet" if done else "Mark " + esc(label)}">'
                f'{box}</button></form>')
    return f'<td class="action-cell">{cell}</td>'


def _page_chart(index: Index, sec: dict) -> str:
    import dataclasses

    if "absent" in sec:
        note = _empty_note(sec) if sec.get("id") is None else ""
        return f'<p class="absent">{note}{esc(sec["absent"])} — <code>{esc(sec.get("selector", ""))}</code></p>'
    if "x" in sec:
        return _page_across(cast("Mapping[str, object]", sec))
    if "fields" in sec:
        return _page_overlay(sec)
    ent = index.entity(sec["id"])
    by_name = {f.name: f for f in parse_fields(ent.detail.get("fields"))} if ent else {}
    f = by_name.get(sec["field"])
    if f is None or not sec["points"]:
        # The event counts still show: an empty range hides no declared event
        # (codex 625409784abdd058).
        return ('<p class="absent">no point inside the selected range</p>'
                + _chart_marks_html(sec))
    shown = dataclasses.replace(f, value=[list(p) for p in sec["points"]])
    marks = sec.get("annotations") or []
    chart = _timeseries_html(shown, by_name.get(f.of or ""), tuple(
        (m["slot"], f'{m["label"]} {m["at"]}: {m["text"]}') for m in marks))
    note = (f'<small> · {sec["outside_range"]} earlier points outside the range</small>'
            if sec.get("outside_range") else "")
    return (f'<figure class="page-chart">{chart}{note}{_chart_marks_html(sec)}<figcaption>'
            f'<a href="{esc(sec["url"])}">{esc(sec["id"])}</a> · {as_of_html(sec.get("as_of"))}'
            f'</figcaption></figure>')


def _page_across(sec: Mapping[str, object]) -> str:
    """A chart across rows (`x`): lines over dates, else one bar group per row."""
    if "absent" in sec:
        return (f'<p class="absent">{esc(str(sec["absent"]))} — '
                f'<code>{esc(str(sec.get("selector", "")))}</code></p>')
    labels = [str(v) for v in cast("list[object]", sec["labels"])]
    urls = [str(v) for v in cast("list[object]", sec["urls"])]
    series = cast("list[dict[str, object]]", sec["series"])
    unit = cast("str | None", sec.get("unit"))
    key = "+".join(str(f) for f in cast("list[object]", sec["fields"]))
    chart = (_overlay_html(labels, series, unit, key) if sec["layout"] == "lines"
             else _bars_html(labels, urls, series, unit, key))
    counts = f'{sec["shown"]} of {sec["matched"]} rows'
    if sec.get("unplaced"):
        counts += f' · {sec["unplaced"]} without {sec["x"]}'
    return (f'<figure class="page-chart">{chart}<figcaption>{esc(counts)} · '
            f'{as_of_html(cast("str | None", sec.get("as_of")))}</figcaption></figure>')


def _page_grid(sec: Mapping[str, object]) -> str:
    """A grid: rows by `y`, columns by `x`, each cell's value printed and its
    background shaded by size (shade adds to the number, never replaces it,
    §5.7). An empty cell is a dash: no row for that pair, which is not zero.
    The column a page variable picked is outlined."""
    if "absent" in sec:
        return (f'<p class="absent">{esc(str(sec["absent"]))} — '
                f'<code>{esc(str(sec.get("selector", "")))}</code></p>')
    columns = [str(c) for c in cast("list[object]", sec["columns"])]
    marked = cast("str | None", sec.get("marked"))
    hi = max(abs(float(cast("float", sec.get("max") or 0.0))),
             abs(float(cast("float", sec.get("min") or 0.0)))) or 1.0
    unit = cast("str | None", sec.get("unit"))

    def short(c: str) -> str:
        return c[5:] if len(c) == 10 and c[4] == "-" else c

    mark = ' class="grid-marked"'
    head = "".join(f'<th scope="col"{mark if c == marked else ""}>'
                   f'<abbr title="{esc(c)}">{esc(short(c))}</abbr></th>' for c in columns)
    body: list[str] = []
    for row in cast("list[dict[str, object]]", sec["rows"]):
        cells = cast("list[dict[str, object]]", row["cells"])
        url = next((str(c["url"]) for c in reversed(cells) if c.get("url")), None)
        label = esc(str(row["label"]))
        th = f'<th scope="row"><a href="{esc(url)}">{label}</a></th>' if url else f'<th scope="row">{label}</th>'
        tds: list[str] = []
        for c, cell in zip(columns, cells):
            v = cell.get("value")
            cls = mark if c == marked else ""
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                tds.append(f'<td{cls}><span class="grid-none">—</span></td>')
                continue
            shade = min(abs(float(v)) / hi, 1.0)
            tone = "grid-neg" if v < 0 else "grid-pos"
            tds.append(f'<td{cls}><span class="grid-cell {tone}" style="--shade:{shade:.2f}">'
                       f'{float(v):,.1f}</span></td>')
        body.append(f"<tr>{th}{''.join(tds)}</tr>")
    counts = f'{sec["shown"]} of {sec["matched"]} {esc(str(sec["y"]))}'
    if int(cast("int", sec.get("columns_matched") or 0)) > len(columns):
        counts += f' · newest {len(columns)} of {sec["columns_matched"]} {esc(str(sec["x"]))}'
    if sec.get("unplaced"):
        counts += f' · {sec["unplaced"]} rows without both'
    u = f" · cells in {esc(unit)}" if unit else ""
    return (f'<div class="table-wrap"><table class="grid"><thead><tr><th scope="col">'
            f'{esc(str(sec["y"]))}</th>{head}</tr></thead><tbody>{"".join(body)}</tbody>'
            f'</table></div><p class="grid-note">{counts}{u} · a dash is no row that day, '
            f'not zero</p>')


def _bars_html(labels: list[str], urls: list[str], series: list[dict[str, object]],
               unit: str | None, key: str) -> str:
    """One labelled group of horizontal bars per row, one bar per series in
    its colour token, each with its value printed (nothing carried by length
    or colour alone, §5.7). Bars start at zero, so a negative value extends
    left of the zero line. A gap (no value) prints as a dash, never zero."""
    u = f" {unit}" if unit else ""
    columns: list[tuple[str, list[float | None]]] = [
        (str(s["field"]), [float(v) if isinstance(v, (int, float)) else None
                           for v in cast("list[object]", s["values"])])
        for s in series]
    ys = [v for _, vals in columns for v in vals if v is not None]
    lo, hi = min([0.0, *ys]), max([0.0, *ys])
    span = (hi - lo) or 1.0
    zero = (0.0 - lo) / span * 100

    def bar(k: int, v: float | None, name: str) -> str:
        if v is None:
            return (f'<div class="bar-row" title="{esc(name)}"><span class="bar-track"></span>'
                    f'<span class="bar-value"><span class="visually-hidden">{esc(name)} </span>'
                    f'—</span></div>')
        left = min(zero, (v - lo) / span * 100)
        width = max(abs(v) / span * 100, 0.4)
        return (f'<div class="bar-row" title="{esc(name)}"><span class="bar-track">'
                f'<span class="bar ts-trace-{k}" style="left:{left:.2f}%;width:{width:.2f}%">'
                f'</span></span><span class="bar-value"><span class="visually-hidden">'
                f'{esc(name)} </span>{esc(_num(v))}{esc(u)}</span></div>')

    rows: list[str] = []
    for i, (label, url) in enumerate(zip(labels, urls, strict=True)):
        bars = "".join(bar(k, vals[i], name) for k, (name, vals) in enumerate(columns, start=1))
        rows.append(f'<li><a class="bar-label" href="{esc(url)}">{esc(label)}</a>'
                    f'<div class="bar-set">{bars}</div></li>')
    legend = "".join(f'<li><span class="ts-swatch ts-trace-{k}" aria-hidden="true"></span>'
                     f'{esc(name)}</li>' for k, (name, _) in enumerate(columns, start=1))
    data = _chart_data(key, labels, [
        {"label": name, "kind": "bar", "values": vals} for name, vals in columns
    ], unit or "")
    return (f'<ul class="ts-legend">{legend}</ul>'
            f'<ol class="bars"{data}>{"".join(rows)}</ol>')


def _page_overlay(sec: dict) -> str:
    """A chart section declaring several fields: one line per series."""
    missing = sec.get("missing") or []
    not_drawn = ("<small>Not drawn: " + esc("; ".join(
        f'{m["field"]} ({m["why"]})' for m in missing)) + "</small>") if missing else ""
    if not sec["labels"]:
        return ('<p class="absent">no point inside the selected range</p>'
                + not_drawn + _chart_marks_html(sec))
    marks = sec.get("annotations") or []
    chart = _overlay_html(sec["labels"], sec["series"], sec.get("unit"),
                          "+".join(sec["fields"]), tuple(
                              (m["slot"], f'{m["label"]} {m["at"]}: {m["text"]}')
                              for m in marks))
    note = (f'<small> · {sec["outside_range"]} earlier points outside the range</small>'
            if sec.get("outside_range") else "")
    return (f'<figure class="page-chart">{chart}{note}{not_drawn}{_chart_marks_html(sec)}'
            f'<figcaption><a href="{esc(sec["url"])}">{esc(sec["id"])}</a> · '
            f'{as_of_html(sec.get("as_of"))}</figcaption></figure>')


def _chart_marks_html(sec: dict) -> str:
    """A chart's event marks as text: every mark the SVG draws, in date order,
    each linked to its row, plus how many declared events fell outside the
    chart's dates or carried no date (never dropped silently)."""
    if "annotations" not in sec:
        return ""
    items = "".join(
        f'<li><time datetime="{esc(m["day"])}">{esc(m["day"])}</time> '
        f'{esc(m["label"])}: <a href="{esc(m["url"])}">{esc(m["text"])}</a></li>'
        for m in sec["annotations"])
    extra = []
    if sec.get("annotations_outside"):
        extra.append(f'{sec["annotations_outside"]} outside the chart\'s dates')
    if sec.get("annotations_undated"):
        extra.append(f'{sec["annotations_undated"]} without a date')
    tail = f'<small>Other events: {esc(", ".join(extra))}</small>' if extra else ""
    body = f'<ul class="chart-marks">{items}</ul>' if items else (
        "<small>No event inside the chart's dates.</small>")
    return f'<div class="chart-marks"><strong>Events</strong> {body}{tail}</div>'



def _page_section(index: Index, sec: dict, links: Citations | None,
                  demo: bool = False, pg: dict | None = None) -> str:
    title = f'<h2>{esc(sec["title"])}</h2>' if sec.get("title") else ""
    if sec["type"] == "text":
        body = document_body({"format": DOCUMENT_MARKDOWN, "text": sec["body"]}, links)
    elif sec["type"] == "report" and (demo or "withheld" in sec):
        # A report is free text from a source; nothing reads it ahead of an
        # audience, so a demo shows that it exists and not what it says.
        body = '<p class="absent">this report is not shown in the demo view</p>'
    elif sec["type"] == "tiles":
        body = ('<div class="tiles">' + "".join(_page_tile(t, _empty_note(sec)) for t in sec["tiles"])
                + "</div>")
    elif sec["type"] == "report":
        latest = sec.get("latest")
        if "absent" in sec:
            body = f'<p class="absent">{esc(sec["absent"])}</p>'
        elif latest is None:
            body = '<p class="absent">no report yet</p>'
        else:
            feed_link = f'<a href="{esc(sec["url"])}">all reports</a>'
            body = (f'<article class="report report-latest"><h3>{esc(latest["label"])}</h3>'
                    f'{_report_meta(latest, feed_link)}'
                    f'{_report_text(latest, links)}</article>')
    elif sec["type"] == "chart":
        body = _page_chart(index, sec)
    elif sec["type"] == "decisions":
        body = _page_decisions(cast("dict[str, object]", sec), demo)
    elif sec["type"] == "posts":
        body = _page_posts(cast("dict[str, object]", sec), links,
                           None if demo else _open_decisions(index))
    elif sec["type"] == "grid":
        body = _page_grid(cast("Mapping[str, object]", sec))
    else:
        body = _page_rows(index, sec, links, pg)
    return f'<section class="page-section page-{esc(sec["type"])}">{title}{body}</section>'


def page_page(index: Index, page_id: str, params: dict | None = None,
              demo: "Demo | None" = None) -> str:
    """A declared page (`/page/<id>`): the sections its config lays out, over
    rows other adapters mint, for the URL's range and variables. Declared in
    config, evaluated per request, nothing stored (§5.6).

    ``demo`` (a `console.demo.Demo`) renders the page for an audience
    (alpha-engine-config-I13023): ``index`` is then the demo VIEW of the index,
    the page switcher and breadcrumb name only the tour, the index's own as-of
    is one line rather than every source's read, and report sections are not
    shown. The numbers are the same evaluation either way."""
    from ..index import pages

    found = pages.page(index, page_id)
    head = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">"""
    if found is None:
        return f"""{head}
<title>page</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; pages</nav>
<h1>no page {esc(page_id)}</h1>
{index_freshness(index)}
<p class="absent">no page {esc(page_id)} is declared in the `pages:` config block</p>
</body></html>"""
    pg = pages.evaluate(index, found, params or {})
    if demo:
        pg = demo.page_doc(pg)
    links = citations.declared(index)
    listed = demo.tour(pages.declared(index)) if demo else pages.declared(index)
    others = " · ".join(f'<a href="{esc(o.url)}">{esc(o.title)}</a>'
                        for o in listed if o.id != found.id)
    switcher = f'<p class="report-feeds">other pages: {others}</p>' if others else ""
    sections = "\n".join(_page_section(index, s, links, demo=demo is not None, pg=pg)
                         for s in pg["sections"])
    declared_links = (
        '<p class="page-links">' + " · ".join(
            f'<a href="{esc(link["url"])}">{esc(link["title"])}</a>' for link in pg["links"])
        + "</p>") if pg["links"] else ""
    return f"""{head}
<title>{esc(pg["title"])}</title></head><body>
{_page_breadcrumb(pg, demo)}
<h1>{esc(pg["title"])}</h1>
<p class="pane-question">{esc(pg["question"])}</p>
{declared_links}
{demo_freshness(index) if demo else index_freshness(index)}
{_page_controls(pg)}
{switcher}
{sections}
</body></html>"""


def _page_breadcrumb(pg: dict, demo: "Demo | None") -> str:
    if demo:
        return (f'<nav><a href="/">{esc(demo.title)}</a> &rsaquo; '
                f'{esc(pg["title"])}</nav>')
    return (f'<nav><a href="/">fleet</a> &rsaquo; <a href="/dashboards">pages</a> '
            f'&rsaquo; {esc(pg["title"])}</nav>')


def demo_freshness(index: Index) -> str:
    """The index's as-of for an audience: when the data was read, without the
    per-source list `index_freshness` gives an operator (source names are
    internal topology). An unknown build time still says so."""
    built = index.build_info.built_at
    if not built:
        return '<p class="absent">data time unknown</p>'
    return f'<p class="index-freshness">data as of {as_of_html(built)}</p>'


def demo_tour_page(index: Index, demo: "Demo") -> str:
    """The demo's front page: its title, its declared introduction, and the
    tour — every page the demo shows, in order, each with the question it
    answers. Nothing else from the console is linked from here."""
    from ..index import pages

    tour = demo.tour(pages.declared(index))
    intro = (document_body({"format": DOCUMENT_MARKDOWN, "text": demo.intro},
                           citations.declared(index)) if demo.intro else "")
    steps = "".join(
        f'<li><a href="{esc(p.url)}">{esc(p.title)}</a> — {esc(p.question)}</li>'
        for p in tour)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{esc(demo.title)}</title></head><body>
<h1>{esc(demo.title)}</h1>
{intro}
<ol class="demo-tour">{steps}</ol>
{demo_freshness(index)}
</body></html>"""


def with_demo_nav(page: str, demo: "Demo") -> str:
    """The demo's one menu, in place of the site menu: the tour and its pages.
    The banner says what the reader is looking at — a view with some
    information left out — so nobody mistakes it for the whole system."""
    nav = (f'<nav class="site-nav demo-nav"><a href="/">{esc(demo.title)}</a> · '
           '<span class="demo-banner">demo view — operational, cost and private '
           'detail is not shown</span></nav>')
    return page.replace("<body>", "<body>" + nav, 1)


def with_notice(page: str, notice: str | None) -> str:
    """Put the view's declared notice (`index/notices.py`) first in its body,
    so a page whose source has stopped says so before any figure. Applied at
    the server with the site menu, which then sits above it."""
    if not notice:
        return page
    return page.replace("<body>", f'<body><p class="view-notice" role="note">{esc(notice)}</p>', 1)


#: The cost dashboard: every `pane: cost` row (spend, CI minutes, Claude
#: plan). In the menu because Brian checks it daily and could not find it
#: without typing the URL (2026-11-04).
COST_URL = "/run?pane=cost"


def with_site_nav(page: str) -> str:
    """Prepend the one site menu to a rendered page: home · your actions ·
    index · exceptions · planner · reports · search. Applied once, at the server, so
    no page can ship without it. The menu stays this short however large the
    console grows: `index` is the table of contents of every page (Brian
    2026-11-04), and `exceptions` is here because the list was reachable only
    from links inside home's exceptions section (Brian 2026-11-03)."""
    nav = ('<nav class="site-nav"><a href="/">home</a> · '
           '<a href="/actions">your actions</a> · '
           '<a href="/index">index</a> · '
           '<a href="/exceptions">exceptions</a> · '
           '<a href="/planner">planner</a> · '
           '<a href="/reports">reports</a> · '
           f'<a href="{COST_URL}">cost</a> · '
           '<a href="/search">search</a></nav>')
    return page.replace("<body>", "<body>" + nav, 1)


#: The site-wide `<head>` additions, injected once at the server
#: (`server/app.py::_send`) into every HTML response that has a `<head>`.
#: The viewport line is what lets a phone lay the page out at its own width:
#: without it a mobile browser assumes a ~980px desktop page and shrinks it,
#: which renders every view at an unreadable scale.
def asset_url(name: str) -> str:
    """`/<name>?v=<digest>`: a static file's URL carries a digest of its bytes.

    Without it a reader's browser, and Cloudflare's edge in front of the
    console, kept serving a stylesheet from before a fix: measured 2026-11-04,
    Brian's /page/incidents still rendered at the old 76rem (1216px) body cap
    an hour after #248 removed it. A new digest is a new URL, so a changed
    file is fetched on the first page load after the deploy that ships it."""
    data = (Path(__file__).resolve().parent.parent / "static" / name).read_bytes()
    return f"/{name}?v={hashlib.sha256(data).hexdigest()[:12]}"


HEAD_INJECT = ('<meta name="viewport" content="width=device-width, initial-scale=1">'
               f'<link rel="stylesheet" href="{asset_url("styles.css")}">')


def head_inject(info: BuildInfo | None = None) -> str:
    """`HEAD_INJECT` plus the live-freshness enhancement (plan §3).

    Two metas carry what `/console.js` needs and nothing it could not read
    from the JSON representation too (§3.8): the index's build instant
    (`build_info.built_at`) and its rebuild cadence in seconds. The script is
    `defer`red and same-origin; every page reads completely without it. No
    cadence declared means no auto-refresh: the ages still tick, and the
    status line names the data time only.
    """
    built = esc(info.built_at) if info and info.built_at else ""
    out = HEAD_INJECT + f'<meta name="console-built" content="{built}">'
    if info and info.refresh_seconds:
        out += f'<meta name="console-refresh" content="{info.refresh_seconds:g}">'
    return (out + f'<script src="{asset_url("console.js")}" defer></script>'
            f'<script src="{asset_url("charts.js")}" defer></script>')


def with_scrolling_tables(page: str) -> str:
    """Wrap every rendered `<table>` in a `.table-scroll` box, so a table wider
    than the screen scrolls inside its own box and never widens the page.

    Applied once, at the server, like `with_site_nav`, so a table added to any
    view later is covered without remembering to. Source text never reaches
    this as markup — it is escaped (`esc`) or rendered with raw HTML off
    (`render/markdown.py`) — so only the renderer's own tables match.
    """
    return _TABLE_CLOSE.sub("</table></div>",
                            _TABLE_OPEN.sub(r'<div class="table-scroll">\g<0>', page))


_TABLE_OPEN = re.compile(r"<table\b[^>]*>")
_TABLE_CLOSE = re.compile(r"</table>")


def with_new_tab_links(page: str) -> str:
    """Give every navigating `<a href>` `target="_blank" rel="noopener noreferrer"`,
    so clicking a link on the console opens a new tab or window and never
    replaces the page the reader was on (Brian's ruling, 2026-11-05: "all links
    in the console").

    Applied once, at the server, to every HTML response — like
    `with_scrolling_tables` — so a link added to any view later is covered
    without remembering to. Left alone: an in-page anchor (`#...`), a
    `javascript:`, `mailto:` or `tel:` link, an `<a>` with no `href`, and one
    that already declares its own `target`. Forms and buttons are not anchors
    and are never touched. An existing `rel` keeps its tokens and gains
    `noopener noreferrer`.
    """
    return _ANCHOR_OPEN.sub(_new_tab_anchor, page)


_ANCHOR_OPEN = re.compile(r"<a\b([^>]*)>", re.IGNORECASE)
_ANCHOR_HREF = re.compile(r"""\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
# An attribute NAME starts after whitespace; `\b` also matched `?target=` and
# `&rel=` inside an href's query string (I13239, codex 044e9f92cef31ca9).
_ANCHOR_TARGET = re.compile(r"(?<!\S)target\s*=", re.IGNORECASE)
_ANCHOR_REL = re.compile(r"""(?<!\S)rel\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
_SAME_PAGE_SCHEMES = ("#", "javascript:", "mailto:", "tel:")


def _new_tab_anchor(m: re.Match) -> str:
    attrs = m.group(1)
    href = _ANCHOR_HREF.search(attrs)
    if not href or _ANCHOR_TARGET.search(attrs):
        return m.group(0)
    value = next(g for g in href.groups() if g is not None).strip().lower()
    if value.startswith(_SAME_PAGE_SCHEMES):
        return m.group(0)
    rel = _ANCHOR_REL.search(attrs)
    if rel:
        tokens = next(g for g in rel.groups() if g is not None).split()
        tokens += [t for t in ("noopener", "noreferrer") if t not in tokens]
        attrs = attrs[:rel.start()] + f'rel="{" ".join(tokens)}"' + attrs[rel.end():]
        return f'<a{attrs} target="_blank">'
    return f'<a{attrs} target="_blank" rel="noopener noreferrer">'


def _member_links(kind: Kind, state: str, member_ids: "Iterable[str]") -> str:
    """The rows behind a §9 count, as links — the count's evidence field (§5.1).

    Renders the filtered list URL (`/<kind>?state=<STATE>`) alongside each
    member's own entity page, so the members are navigable by structure and not
    merely enumerable in prose. Empty string when there are none: a zero count
    has nothing to link to, and an empty "see:" is noise on a healthy surface.
    """
    members = list(member_ids)
    if not members:
        return ""
    listing = path_for_list(kind, {STATE_FILTER: state})
    links = " · ".join(
        f'<a href="{esc(path_for_entity(kind, mid))}">{esc(mid)}</a>'
        for mid in members
    )
    return (f' — <a href="{esc(listing)}">all {esc(state)} {esc(kind.value)}s</a>'
            f': {links}')


#: The question this pane answers, rendered ON the pane (§4.4). Held beside the
#: renderer so the pane registry entry and the heading cannot drift: a pane
#: whose declared question and rendered question differ is two panes.
_MILESTONE_PANE_QUESTION = (
    "has the declared milestone been met, and which clause is holding it"
)


def milestones_section(declared: list[dict], recorded_journal: list[dict]) -> str:
    """console-policy.md §4.4's milestone pane — declared predicates, evaluated.

    Renders nothing at all when no milestone is declared. That is not §5.5's
    forbidden blank region: §5.5 governs a fact this surface is EXPECTED to
    carry and could not read, and a deployment that declares no milestone is
    not expecting one. A pane that rendered "no milestones" on every console
    that has none would be the aggregate green light §4.3 forbids, wearing an
    empty state as a disguise.

    Every clause carries §5.1's four fields plus the target it is measured
    against, and an UNREPORTED clause carries the reason it could not be read —
    never a blank cell, and never counted toward `met`.

    Takes the already-evaluated predicate and the already-read journal rather
    than an `Index` — both come from `index.landing_model()` now
    (alpha-engine-config-I10615), so this function only formats; it never
    re-runs `milestone_predicates.evaluate`/`journal_report` a second time in
    the same request.
    """
    if not declared:
        return ""
    recorded = {r.get("milestone_id"): r for r in recorded_journal}
    return "".join(_milestone(m, recorded.get(m["id"])) for m in declared)


def _milestone(m: dict, recorded: dict | None = None) -> str:
    tracker = (
        f' &middot; <a href="{esc(m["tracker"])}">tracker</a>'
        if m.get("tracker") else
        ' &middot; <em class="absent">no tracker link declared</em>'
    )
    # `N of M clauses met`, never a single verdict: §4.3 forbids the aggregate
    # green light, and the unreported count is stated SEPARATELY because a
    # clause nobody could read is not a clause that failed.
    unreported = (
        f' &middot; <span class="state-UNREPORTED">{m["unreported"]} UNREPORTED</span>'
        if m.get("unreported") else ""
    )
    holding = (
        " &middot; holding: " + ", ".join(esc(c) for c in m["holding"])
        if m.get("holding") else
        " &middot; no clause outstanding"
    )
    rows = "".join(_milestone_rows(c) for c in m["clauses"])
    return (
        f'<h2 id="milestone-{esc(m["id"])}">milestone: {esc(m["id"])}</h2>'
        # §4.4: the question sentence is rendered on the pane, not left in a
        # registry a reader never opens.
        f'<p class="pane-question">{esc(_MILESTONE_PANE_QUESTION)} &mdash; '
        f'{esc(m["question"])}</p>'
        f'<p>{m["met"]} of {m["of"]} clauses met{unreported}{holding}{tracker}</p>'
        f'{_milestone_predicate(m)}'
        "<table><thead><tr><th>clause</th><th>status</th><th>bound to</th>"
        "<th>value</th><th>target</th><th>as-of</th><th>evidence</th>"
        "</tr></thead>"
        f"<tbody>{rows}</tbody></table>"
        f'{_milestone_history(recorded)}'
    )


def _milestone_predicate(m: dict) -> str:
    """The whole predicate as the one field a machine reads, rendered so the
    predicate a sweep evaluates is COPIED OFF THE SURFACE rather than
    transcribed by hand — a transcribed predicate is the one that ends up
    malformed and silently never evaluates (gate-taxonomy-policy.md §5)."""
    state = m.get("exit_state")
    predicate = (
        f' &middot; <code>{esc(m["verified_when"])}</code>'
        if m.get("verified_when") else
        ' &middot; <em class="absent">no journal declared — this predicate is '
        'not machine-checkable and no clause transition is recorded</em>'
    )
    return (f'<p>exit state: <strong>{esc(str(state))}</strong>'
            f'{predicate}</p>')


def _milestone_history(recorded: dict | None) -> str:
    """What the durable clause journal recorded, rendered back.

    A transition is a FACT THE CONSOLE HOLDS, not something a reader
    reconstructs by remembering last week's number — which is precisely how two
    clauses went MET -> UNMET in three days with nobody noticing
    (alpha-engine-config-I9083). A journal that could not be read or written
    renders LOUDLY here: a recorder failing silently is the defect this exists
    to remove, so its own failure may not be silent either.
    """
    if not recorded:
        return ""
    if recorded.get("error"):
        return ('<p class="state-UNREPORTED">clause journal UNREADABLE: '
                f'{esc(str(recorded["error"]))} &mdash; no transition is being '
                'recorded, so a clause could regress unannounced</p>')
    rows = "".join(
        f'<tr class="milestone-{esc(str(t.get("to")))}">'
        f'<td>{esc(str(t.get("at")))}</td>'
        f'<td>{esc(str(t.get("clause")))}</td>'
        f'<td>{esc(str(t.get("from")))} &rarr; {esc(str(t.get("to")))}'
        f'{" (baseline)" if t.get("baseline") else ""}</td>'
        f'<td>{esc(_moved_text(t))}</td></tr>'
        for t in reversed(recorded.get("recent") or [])
    )
    pending = recorded.get("undelivered_notifications")
    warn = (f'<p class="state-UNREPORTED">{pending} transition notification(s) '
            "undelivered — recorded, not announced</p>") if pending else ""
    if not rows:
        return (f'<p>clause journal: <code>{esc(str(recorded.get("journal")))}'
                "</code> &middot; no transition recorded yet</p>" + warn)
    return (
        f'<p>clause journal: <code>{esc(str(recorded.get("journal")))}</code>'
        f' &middot; retained {esc(str(recorded.get("retention_hours")))}h</p>'
        + warn
        + "<table><thead><tr><th>at</th><th>clause</th><th>transition</th>"
        "<th>what moved</th></tr></thead>"
        f"<tbody>{rows}</tbody></table>"
    )


def _moved_text(transition: dict) -> str:
    moved = transition.get("moved") or []
    if not moved:
        return "—"
    return "; ".join(
        f'{m.get("binding")} {m.get("from")} → {m.get("to")}'
        for m in moved
    )


def _milestone_rows(clause: dict) -> str:
    """One row per TERM, each repeating its clause id and status.

    Repeated rather than row-spanned on purpose: a blank cell under a spanned
    heading is indistinguishable from a fact this pane could not supply, which
    is the confusion §5.5 exists to remove.
    """
    if not clause["terms"]:
        # A clause whose PRECONDITION refused — it has no terms to show, and
        # the reason is the whole finding.
        return (
            f'<tr class="milestone-{esc(clause["status"])}">'
            f'<td>{esc(clause["id"])}<br><small>{esc(clause["label"])}</small></td>'
            f'<td>{esc(clause["status"])}</td>'
            f'<td colspan="5"><em class="absent">{esc(clause.get("reason", "no reason given"))}</em></td>'
            "</tr>"
        )
    return "".join(_milestone_term_row(clause, t) for t in clause["terms"])


def _milestone_term_row(clause: dict, term: dict) -> str:
    as_of = (
        esc(term["as_of"]) if term.get("as_of")
        else '<em class="absent">no freshness stamp</em>'
    )
    evidence = (
        f'<a href="{esc(term["evidence"])}">evidence</a>' if term.get("evidence")
        else '<em class="absent">no link</em>'
    )
    value = (
        esc(term["value"]) if term.get("value") is not None
        else '<em class="absent">no value</em>'
    )
    reason = (
        f'<br><small class="absent">{esc(term["reason"])}</small>'
        if term.get("reason") else ""
    )
    return (
        # `milestone-` and not `state-`: MET/UNMET are not members of
        # observability-policy.md §8.3's closed state vocabulary, and
        # borrowing its selector namespace for two values that are not
        # states is how a vocabulary stops being closed. UNREPORTED IS one
        # of the thirteen and means here exactly what it means there.
        f'<tr class="milestone-{esc(clause["status"])}">'
        f'<td>{esc(clause["id"])}<br><small>{esc(clause["label"])}</small></td>'
        f'<td>{esc(term["status"])}</td>'
        f'<td><code>{esc(term["binding"])}:{esc(term["ref"])}.{esc(term["selector"])}</code>{reason}</td>'
        f"<td>{value}</td>"
        f'<td>{esc(term["op"])} {esc(term["target"])}</td>'
        f"<td>{as_of}</td><td>{evidence}</td>"
        "</tr>"
    )
#: Above this many members, the inline enumeration stops being navigation and
#: starts being the page. The filtered listing link is complete either way, so
#: nothing is hidden — only the prose is bounded.
_INLINE_MEMBER_LIMIT = 25


def observation_coverage_line(index: Index) -> str:
    """Declared artifacts anything actually LOOKED at (alpha-engine-config-I8765).

    Not one of §9's nine. It exists because `unobserved` — the honest state of a
    declared row with no observation half — is deliberately not an exception,
    and a state that is not an exception is invisible on this view. Without this
    line, removing 177 false `absent` findings would look exactly like the fleet
    having got better, which is the failure §5.5 names: no data rendered as
    green. The members are linked, so the coverage gap is navigable and not
    merely counted (§3.1, §5.1).
    """
    cov = artifact_observation_coverage(index)
    if cov.get("computable") is False:
        return (f'<p>artifact observation coverage not computable — '
                f'{esc(cov.get("reason", "no reason given"))}</p>')
    members = list(cov.get("unobserved_ids") or ())
    if len(members) > _INLINE_MEMBER_LIMIT:
        listing = path_for_list(Kind.ARTIFACT, {STATE_FILTER: UNOBSERVED_VALUE})
        links = (f' — <a href="{esc(listing)}">all {esc(UNOBSERVED_VALUE)} '
                 f'{esc(Kind.ARTIFACT.value)}s</a> ({len(members)} rows)')
    else:
        links = _member_links(Kind.ARTIFACT, UNOBSERVED_VALUE, cast("list[str]", members))
    return (f'<p>artifact observation coverage {cov["count"]} / {cov["of"]} '
            f'declared artifacts observed · {len(members)} declared and never '
            f'looked at{links}</p>')


def numbers_section(index: Index, exceptions: list[Entity], conflicts: list[Entity],
                    gap: dict, numbers: dict | None = None) -> str:
    """console-policy.md §9 — the nine numbers, rendered (§3.8: the JSON
    representation carries the identical shape via `render.json.numbers`,
    which this function reads rather than recomputing).

    `numbers` is the already-assembled dict when the caller has one — the
    landing view grades its milestone clauses (§4.4) against the same numbers
    it renders here, and computing them twice per page would let one section
    render a value the other did not use.
    """
    from .json import numbers as _numbers

    n = numbers if numbers is not None else _numbers(index, exceptions, conflicts, gap)
    rows = "".join(_number_row(label, key, n[key]) for label, key in _NUMBER_ROWS)
    return f"""<h2>the nine numbers</h2>
<table><thead><tr><th>§</th><th>number</th><th>value</th></tr></thead>
<tbody>{rows}</tbody></table>"""


#: §9's numbered order, matching console-policy.md §9's own enumeration —
#: §9.7 is rendered by `_SURFACE_LIVENESS_NOT_IMPL` above, in step with the
#: others rather than as a special case.
_NUMBER_ROWS = (
    ("§9.1 population completeness", "population_completeness"),
    ("§9.2 transparency gap", "transparency_gap"),
    ("§9.3 index reachability", "index_reachability"),
    ("§9.4 answer latency", "answer_latency"),
    ("§9.5 orphan count", "orphan_count"),
    ("§9.6 staleness honesty", "staleness_honesty"),
    ("§9.7 surface liveness", "surface_liveness"),
    ("§9.8 onboarding cost", "onboarding_cost"),
    ("§9.9 claim conflicts", "claim_conflicts"),
)


def _number_row(label: str, key: str, value: object) -> str:
    return (f'<tr class="number-{esc(key)}"><td>{esc(label)}</td>'
            f"<td>{esc(key)}</td><td>{esc(_format_number(value))}</td></tr>")


def _format_number(value: object) -> str:
    """A compact, honest one-line rendering of any §9 number's shape.

    Never invents a ratio: `state: N/A-NOT-IMPL` and `computable: False` both
    render their stated reason rather than a number, matching §5.4 — a figure
    with no baseline (or no VALUE at all) is telemetry, never a coloured verdict.
    """
    if not isinstance(value, dict):
        return str(value)
    if value.get("state") == "N/A-NOT-IMPL":
        return f'N/A-NOT-IMPL (expected: {value.get("expected_cycle", "unstated")})'
    if value.get("computable") is False:
        return f'not computable — {value.get("reason", "no reason given")}'
    if "count" in value and "of" in value:
        base = f'{value["count"]} / {value["of"]}'
        # A number that NAMES its members renders them (§5.1's evidence field).
        # §9.6's members appear on no other view by construction — a staleness
        # violation is a row whose state is not in EXCEPTION_STATES — so the
        # count alone is a finding nobody can act on.
        members = value.get("violations")
        if members:
            # Not escaped here: every caller passes this through `esc` (see
            # `_number_row`), and escaping twice renders the entities literally.
            base = f'{base} — {", ".join(str(m) for m in members)}'
        # A row EXCLUDED from the denominator is invisible in `count / of` by
        # construction, and an unexplained shrinking denominator is the defect
        # this number exists to catch happening to the number itself
        # (alpha-engine-config-I7126). Named, not silently dropped.
        excluded = value.get("unauditable")
        if excluded:
            base += (f' · {len(excluded)} unauditable: '
                     + ", ".join(sorted(str(k) for k in excluded)))
        return base
    if {"pane_orphans", "kind_orphans"} <= value.keys():
        po, ko = value["pane_orphans"], value["kind_orphans"]
        return f'panes {po["count"]}/{po["of"]} · kinds {ko["count"]}/{ko["of"]}'
    if "ratio" in value:
        of = value.get("of")
        rendered = value.get("rendered", 0)
        unreg = value.get("unregistered")
        tail = f' · {unreg} unregistered' if unreg is not None else ''
        # §9.1 names its members for the same reason §9.6 does: an
        # UNREGISTERED row is one line in an exception table 100+ rows long,
        # so the count moving 0 -> 1 was unattributable from this surface
        # (alpha-engine-config-I7107). Same escaping contract as §9.6 above.
        for key, label in (("unregistered_ids", "unregistered"),
                           ("unrendered_ids", "declared but not rendered")):
            members = value.get(key)
            if members:
                tail += (f' · {label}: '
                         f'{", ".join(str(m) for m in members)}')
        if of is None:
            return f'unknown — no registry configured or unreadable (§9.1){tail}'
        return f'{rendered} / {of}{tail}'
    if "total" in value:  # reachability's own shape
        return f'{value.get("reachable_all_three", 0)} / {value["total"]}'
    if "of" in value and "applicable" in value:  # answer latency
        return (f'{value["within_budget"]} / {value["applicable"]} within budget'
                f' (v{value.get("version")})')
    return str(value)


def registry_page(index: Index, name: str, all_runs: bool = False,
                  now: datetime | None = None) -> str:
    """A registry's own page reads like a list (alpha-engine-config-I11805).

    It used to show only its read's status and time, so a registry linked from
    home and `/dashboards` named none of the rows it declares. It now shows the
    read (status in its colour, fetch time, cadence, what the source could not
    give) and then every row it declares: one table per kind, each opening with
    a count by state, rows that are not healthy first, each row named by its
    job or declared label, and a job's runs folded to its newest run per state
    unless the URL says `runs=all`. The rows come from
    `render.json.registry_view`, which the JSON representation reads too (§3.8).
    """
    from urllib.parse import quote

    from ..server.router import RUNS_PARAM
    from .json import REGISTRY_QUESTION, registry_view

    view = registry_view(index, name, all_runs=all_runs)
    src = view.source
    # The fetch time reads like the rows' as-of cells below it (I11805).
    read = f'source {esc(src.status)} · fetched {as_of_html(src.fetched_at, now)}'
    if src.cadence_seconds:
        read += f" · re-read every {src.cadence_seconds:g}s"
    if src.elapsed_seconds is not None:
        read += f" · read took {src.elapsed_seconds:.1f}s"
    state_class = "state-HEALTHY" if src.status == "ok" else "state-FAILED"
    unavailable = ""
    if src.unavailable:
        items = "".join(f"<li>{esc(u)}</li>" for u in src.unavailable)
        unavailable = (f'<p class="absent">{len(src.unavailable)} not available '
                       f"from this source:</p><ul>{items}</ul>")
    here = f"/registry/{quote(name, safe='')}"
    shown = sum(len(g.rows) for g in view.groups)
    if not view.groups:
        rows = '<p class="absent">this registry declared no rows this pass</p>'
    else:
        folded = f" (from {view.rows} declared)" if shown < view.rows else ""
        toggle = ""
        if all_runs:
            toggle = (f'<p>every declared run · <a href="{esc(here)}">'
                      "show newest run per job and state</a></p>")
        elif folded:
            toggle = (f'<p>newest run per job and state · <a href="'
                      f'{esc(here)}?{RUNS_PARAM}=all">show every run</a></p>')
        parts = []
        for g in view.groups:
            note = f" (from {g.matched} declared)" if len(g.rows) < g.matched else ""
            parts.append(
                f'<h2 class="list-group">{esc(g.kind.value)}s</h2>'
                f'<p class="list-summary">{_rows(len(g.rows))}{note} · '
                f"{_state_counts(g.summary)}</p>"
                + _table(g.rows, labels=_with_run_counts(g.labels, g.runs))
            )
        rows = (f'<p class="list-summary">{_rows(shown)}{folded} · '
                f"{_state_counts(view.summary)}</p>" + toggle + "".join(parts))
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{esc(name)} registry</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; <a href="/dashboards">dashboards</a> &rsaquo; registry</nav>
<h1>registry: {esc(name)}</h1>
<p class="pane-question">{esc(REGISTRY_QUESTION)}</p>
{index_freshness(index)}
<p class="{state_class}">{read}</p>
{unavailable}
{rows}
</body></html>"""


def _doctor_entity_line(index: Index, identifier: str) -> str:
    """Link the diagnosed identifier to its entity page when the index has one."""
    ent = index.entity(identifier)
    if ent is None:
        return ""
    return (f'<p>{esc(ent.kind.value)} <a href="{esc(path_for_entity(ent.kind, ent.id))}">'
            f"{esc(_entity_heading(ent))}</a> · state: {esc(ent.state_value)}</p>")


def doctor_page(index: Index, identifier: str) -> str:
    """Why an identifier is or is not on the surface (§3.9).

    Renders the whole chain, with the FIRST broken link carrying the remedy.
    Showing every failure at once buries the one that caused the others.
    """
    from ..diagnose import doctor

    d = doctor(index, identifier)
    rows = []
    shown_remedy = False
    for step in d.steps:
        mark = "ok" if step.ok else "FAIL"
        css = "state-HEALTHY" if step.ok else "state-FAILED"
        remedy = ""
        if not step.ok and step.remedy and not shown_remedy:
            remedy = f'<br><small>&rarr; {esc(step.remedy)}</small>'
            shown_remedy = True
        rows.append(
            f'<tr class="{css}"><td>{esc(step.name)}</td><td>{mark}</td>'
            f"<td>{esc(step.detail)}{remedy}</td></tr>"
        )
    body = "".join(rows) or (
        '<tr><td colspan="3" class="absent">nothing knows this identifier</td></tr>'
    )
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>doctor · {esc(identifier)}</title></head><body>
<nav><a href="/">fleet</a> &rsaquo; doctor</nav>
<h1>doctor: {esc(identifier)}</h1>
{_doctor_entity_line(index, identifier)}
{index_freshness(index)}
<p class="{"state-HEALTHY" if d.ok else "state-FAILED"}">{esc(d.summary())}</p>
<table><thead><tr><th>link</th><th></th><th>detail</th></tr></thead>
<tbody>{body}</tbody></table>
</body></html>"""


def search_page(index: Index, query: str, all_runs: bool = False) -> str:
    """Search results read the way lists read (alpha-engine-config-I11805).

    An exact identifier match leads (§3.7). Every other hit sits in one table
    per kind, each row with its state, source and as-of and named by its job
    or declared label rather than its id; a group opens with a count by
    state, rows that are not healthy come first, and a job's runs fold to its
    newest run per state unless the URL says `runs=all` — a job name used to
    return every run it ever had as a bare `job@timestamp` id. The rows come
    from `render.json.search_view`, which the JSON representation reads too
    (§3.8). A name a page shows (a declared label) finds its row as well,
    ranked after every identifier match, and the summary counts how many
    rows only a name found.
    """
    from urllib.parse import urlencode

    from ..server.router import RUNS_PARAM
    from .json import SEARCH_QUESTION, search_view

    view = search_view(index, query, all_runs=all_runs)
    form = ('<form action="/search" method="get"><label for="search-q">search fleet</label> '
            f'<input id="search-q" name="q" value="{esc(query)}" autocomplete="off">'
            '<button type="submit">search</button></form>')
    head = f"""<!doctype html><html><head><meta charset="utf-8">
<title>search{" · " + esc(query) if query.strip() else ""}</title></head><body>
<h1>search</h1>
<p class="pane-question">{esc(SEARCH_QUESTION)}</p>
{form}"""
    if not query.strip():
        return head + ('<p class="absent">Type an identifier or part of one: a component, '
                       "run, artifact key, tracker ref or incident. A name shown on a "
                       "page works too.</p></body></html>")
    if not view.hits:
        return head + (f"<p>results for &ldquo;{esc(query)}&rdquo;</p>"
                       '<p class="absent">no matches — no identifier or name in the fleet '
                       "contains this</p>"
                       "</body></html>")
    shown = len(view.exact) + sum(len(g.rows) for g in view.groups)
    totals: dict[str, int] = {}
    for e in view.exact + [e for g in view.groups for e in g.rows]:
        totals[e.state_value] = totals.get(e.state_value, 0) + 1
    folded = f" (from {view.hits} matches)" if shown < view.hits else ""
    # Hits found by their declared label alone are counted, so a reader who
    # typed a name sees that the name, not an id, found them (I11805).
    named = f" · {view.by_label} by name" if view.by_label else ""
    summary = (f'<p class="list-summary">results for &ldquo;{esc(query)}&rdquo;: '
               f"{_rows(shown)}{folded}{named} · "
               f"{_state_counts(totals)}</p>")
    toggle = ""
    here = "/search?" + urlencode({"q": query})
    if all_runs:
        toggle = (f'<p>every matching run · <a href="{esc(here)}">'
                  "show newest run per job and state</a></p>")
    elif folded:
        toggle = (f'<p>newest run per job and state · <a href="'
                  f'{esc(here)}&amp;{RUNS_PARAM}=all">show every run</a></p>')
    parts = []
    if view.exact:
        parts.append('<h2 class="list-group">exact match</h2>'
                     + _table(view.exact, labels=view.exact_labels))
    for g in view.groups:
        note = f" (from {g.matched} matches)" if len(g.rows) < g.matched else ""
        parts.append(
            f'<h2 class="list-group">{esc(g.kind.value)}s</h2>'
            f'<p class="list-summary">{_rows(len(g.rows))}{note} · '
            f"{_state_counts(g.summary)}</p>"
            + _table(g.rows, labels=_with_run_counts(g.labels, g.runs))
        )
    return head + summary + toggle + "".join(parts) + "</body></html>"


def _rows(n: int) -> str:
    return f"{n} row" if n == 1 else f"{n} rows"


def _state_counts(summary: dict[str, int]) -> str:
    """`2 FAILED · 9 HEALTHY`, each count in its state's colour."""
    return " · ".join(
        f'<span class="state-{esc(state)}">{n} {esc(state)}</span>'
        for state, n in ordered_summary(summary).items()
    ) or '<span class="absent">no rows</span>'
