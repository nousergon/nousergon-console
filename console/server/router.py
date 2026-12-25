"""The URL router — `console-policy.md` §3.2 made structural.

Every addressable state has a URL built from entity identifiers, and a pasted
URL reproduces the view exactly on a cold load with no prior client state.
That is enforced here by making the route the *only* input to resolution: the
router is a pure function from a path + query string to a resolved request —
there is no session, no client memory, no hidden state to consult.

Routes:

- ``/<kind>/<id>``            — an entity page (§3.2). Kind segments are the
                                literal kind names, never positional ids.
- ``/<kind>?facet=v&...``     — a filtered list; facets are query parameters
                                so every list state is itself a URL (§3.4).
- ``/``                       — the exception-first landing view (§4.3).
- ``/search?q=...``           — the global identifier resolver (§3.7).
- ``/planner``                — the delivery planner: every declared
                                project's milestones on one dated axis
                                (alpha-engine-config-I12152).
- ``/planner/<project>``      — one project's milestones, items and
                                blockers.
- ``/reports``                — the first declared report feed: the newest
                                report in full, the recent window below it,
                                every older report by date.
- ``/reports/<feed>``         — one declared feed, the same view.
- ``/actions``                — Your actions: open issues carrying a declared
                                label, one checkbox each. The page's one
                                write is a POST that ticks an action on its
                                issue (`index/actions.py`).
- ``POST /ticks/<list>``      — mark a row of a table that declares a tick
                                list (`index/ticks.py`); returns to the page.
- ``/exceptions``             — every not-HEALTHY row, P0 first, then
                                untriaged, then P1-P3 (CN-4.3 `.2`).
- ``/page/<id>``              — one declared page: tiles, tables, charts,
                                the latest report and what is wrong, laid out
                                over rows other adapters mint. ``?range=`` and
                                each declared variable are query parameters.
- ``/doctor/<id>``            — why an identifier is or is not on the
                                surface (§3.9). Addressable, because a
                                diagnosis nobody can link to has to be re-run
                                by whoever is asked about it.

The router *resolves*; it does not render. Rendering is the render layer's
job, so resolution is independently testable and the round-trip property is
asserted without any HTML.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import parse_qsl

from ..model.kinds import FACETS, STATE_FILTER, Kind


@dataclass(frozen=True)
class Resolved:
    """A parsed request, fully determined by its URL.

    ``view`` is one of ``landing | entity | list | search``. ``kind``/``id``
    identify the entity for entity and list views; ``facets`` carries the
    active facet filters for list views; ``query`` carries the search string.
    """

    view: str
    kind: Kind | None = None
    entity_id: str | None = None
    registry_name: str | None = None
    facets: dict[str, str] = field(default_factory=dict)
    query: str | None = None
    page: int = 1
    window_hours: int | None = None
    #: Run lists, entity pages and search: True shows every historical run
    #: instead of the newest run per job (`?runs=all`,
    #: alpha-engine-config-I11805) — on an entity page, among its relations;
    #: on search, among the hits. Carried in the URL, so both views
    #: reproduce cold (§3.2, §3.4).
    all_runs: bool = False
    #: List views only: a dated window (`?days=N`) or every row (`?days=all`),
    #: newest first either way. Absent, a list whose rows declare a window
    #: (`window_days`) opens on it, so `/run?pane=reports` is the last week
    #: and `?days=all` is its archive — both URLs reproduce cold (§3.2).
    days: int | None = None
    days_all: bool = False
    #: Planner views only: the declared project id, or None for the calendar.
    project_id: str | None = None
    #: Reports view only: the declared feed id, or None for the first feed.
    feed_id: str | None = None
    #: Page view only: the declared page id, and the URL's parameters (range
    #: and variables), which the page itself interprets against its own
    #: declaration — the router cannot know which names a page declares.
    page_id: str | None = None
    params: tuple[tuple[str, str], ...] = ()


class UnknownRoute(Exception):
    """A path that names no view — surfaced as a 404, never a blank page."""


#: The run-list history switch: `?runs=all` lists every run, absent lists
#: the newest run per job.
RUNS_PARAM = "runs"
#: The dated-window switch: `?days=N` keeps rows whose as-of is in the last N
#: days, `?days=all` keeps every row; both order newest first.
DAYS_PARAM = "days"
ALL_DAYS = "all"


def segments_of(path: str) -> list[str]:
    """The path's segments as routing reads them: empty ones dropped, so
    `/actions/`, `//actions` and `/actions` are one view."""
    return [s for s in path.split("/") if s != ""]


def canonical(path: str) -> str:
    """The one spelling of the view ``path`` resolves to (see `segments_of`)."""
    return "/" + "/".join(segments_of(path))


def resolve(path: str, query_string: str = "") -> Resolved:
    """Resolve a URL path + query string to a Resolved request.

    Pure: the same (path, query_string) always yields the same Resolved, which
    is exactly the round-trip property §3.2 requires — a cold load with this
    URL reconstructs the view with nothing else.
    """
    segments = segments_of(path)
    params = dict(parse_qsl(query_string, keep_blank_values=True))

    if not segments:
        return Resolved(view="landing")

    # `/index` is the site index's name in the menu; `/dashboards` is its
    # older URL, kept so every link already written to it still lands.
    if segments[0] == "health" and len(segments) == 1:
        return Resolved(view="health")
    if segments[0] in ("index", "dashboards") and len(segments) == 1:
        return Resolved(view="dashboards", query=params.get("q") or None)

    if segments[0] == "planner":
        if len(segments) == 1:
            return Resolved(view="planner")
        if len(segments) == 2:
            return Resolved(view="planner-project", project_id=segments[1])
        raise UnknownRoute(f"no planner view at {path!r}")

    if segments[0] == "reports":
        if len(segments) == 1:
            return Resolved(view="reports")
        if len(segments) == 2:
            return Resolved(view="reports", feed_id=segments[1])
        raise UnknownRoute(f"no reports view at {path!r}")

    if segments[0] == "actions" and len(segments) == 1:
        return Resolved(view="actions")

    if segments[0] == "exceptions" and len(segments) == 1:
        return Resolved(view="exceptions")

    if segments[0] == "page":
        if len(segments) == 2:
            return Resolved(view="page", page_id=segments[1],
                            params=tuple(sorted(params.items())))
        raise UnknownRoute(f"no page view at {path!r}")

    if segments[0] == "search":
        # `?runs=all` lists every matching run instead of the newest run per
        # job and state (alpha-engine-config-I11805), the same switch as a
        # run list and an entity page.
        return Resolved(view="search", query=params.get("q", ""),
                        all_runs=params.get(RUNS_PARAM) == "all")

    if segments[0] == "doctor":
        # §3.9. Addressable like everything else — a diagnosis nobody can link
        # to is a diagnosis that has to be re-run by whoever is asked about it.
        # The identifier may be a path segment or `?q=`; both round-trip.
        rest = path.split("/", 2)[2] if len(segments) > 1 else params.get("q", "")
        return Resolved(view="doctor", query=rest)

    if segments[0] == "registry" and len(segments) == 2:
        # `?runs=all` lists every run the registry declares instead of the
        # newest run per job and state (alpha-engine-config-I11805).
        return Resolved(view="registry", registry_name=segments[1],
                        all_runs=params.get(RUNS_PARAM) == "all")

    if segments[0] == "history" and len(segments) >= 3:
        kind = Kind.from_route(segments[1])
        if kind is None:
            raise UnknownRoute(f"no entity kind named by segment {segments[1]!r}")
        try:
            window = max(1, int(params.get("window_hours", "24")))
        except ValueError:
            window = 24
        return Resolved(view="history", kind=kind,
                        entity_id=path.split("/", 3)[3], window_hours=window)

    kind = Kind.from_route(segments[0])
    if kind is None:
        raise UnknownRoute(f"no view named by segment {segments[0]!r}")

    if len(segments) == 1:
        # A list view: /<kind>?facet=value&... — plus `state=<§8.3 state>`,
        # which is not a facet but is filtered by the same one code path
        # (`render/json.py::_matches`), so a §9 number's members are reachable
        # as a URL rather than only enumerable (alpha-engine-config-I7107).
        facets = {k: v for k, v in params.items()
                  if k in FACETS or k == STATE_FILTER
                  or v in {"below-baseline", "above-baseline", "at-baseline"}}
        try:
            page = max(1, int(params.get("page", "1")))
        except ValueError:
            page = 1
        raw_days = params.get(DAYS_PARAM, "")
        days = int(raw_days) if raw_days.isdigit() and int(raw_days) > 0 else None
        return Resolved(view="list", kind=kind, facets=facets, page=page,
                        all_runs=params.get(RUNS_PARAM) == "all",
                        days=days, days_all=raw_days == ALL_DAYS)

    # An entity page: /<kind>/<id>. The id is everything after the kind
    # segment, NOT a single segment — identifiers legitimately contain slashes
    # (an artifact's id is its object key, e.g. s3://bucket/k.json), and §3.2
    # requires the identifier to be the URL verbatim. There is no route past
    # the entity (§4.1), so the remainder is always the id.
    entity_id = path.split("/", 2)[2]
    # `?runs=all` lists every related run instead of the newest run per job
    # and state (alpha-engine-config-I11805), the same switch as a run list.
    return Resolved(view="entity", kind=kind, entity_id=entity_id,
                    all_runs=params.get(RUNS_PARAM) == "all")


def path_for_entity(kind: Kind, entity_id: str) -> str:
    """The canonical entity URL — `/<kind>/<id>`. One namespace (§3.6)."""
    return f"/{kind.route}/{entity_id}"


def path_for_list(kind: Kind, facets: dict[str, str] | None = None) -> str:
    """The canonical list URL with facets as query parameters (§3.4)."""
    base = f"/{kind.route}"
    if not facets:
        return base
    from urllib.parse import urlencode

    return f"{base}?{urlencode(sorted(facets.items()))}"
