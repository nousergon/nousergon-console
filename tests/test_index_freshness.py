"""The index's own as-of (§5.9) — the chokepoint for CN-5.9.

The defect: `__main__.py` called `build_index` **once** and `ConsoleServer` held
that index for the process lifetime. No rebuild, no rendered build time, no way
for the surface to say its rows froze at boot.

That is §5.2's forbidden shape at the largest available grain — a claim about
the past rendered as a claim about now — and it is invisible precisely because
the rows stay internally consistent **with each other**. A console up for a week
shows a week-old fleet, confidently, and every row on it agrees.

`config.example.yaml` already declared `staleness_factor` under `console:`, and
`grep -rn staleness_factor console/` showed it was read only by two adapters and
never by the index or the renderer.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest

from console.index.build import BuildInfo, Supervisor
from console.index.graph import Index
from console.model.entity import Entity, Provenance
from console.model.envelope import AdapterResult, AdapterStatus
from console.model.kinds import Kind, State
from console.render.html import index_freshness as html_freshness
from console.render.json import index_freshness as json_freshness
from dataclasses import replace

T0 = datetime(2026, 8, 3, 12, 0, tzinfo=timezone.utc)


def _clock(offsets):
    """A clock returning each offset (seconds from T0) in turn, then the last."""
    seq = list(offsets)

    def tick():
        return T0 + timedelta(seconds=seq.pop(0) if len(seq) > 1 else seq[0])

    return tick


class _Now:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


def _result(name="s", newest="2026-08-03T00:00:00+00:00", status=AdapterStatus.OK):
    ents = () if newest is None else (Entity(
        kind=Kind.COMPONENT, id=name, state=State.HEALTHY,
        provenance=Provenance(name, newest)),)
    return AdapterResult(name=name, status=status, fetched_at=f"at-{newest}",
                         entities=ents)


def _observe(sched, clock, newest, key="k", explicit=None):
    sched.record("s", key, _result(newest=newest), explicit)


def test_inferred_interval_is_180_until_two_changes_are_observed():
    from console.index.build import RefreshSchedule
    clock = _Now()
    sched = RefreshSchedule(clock)
    assert sched.interval("s") == 180
    _observe(sched, clock, "a")                       # baseline, not a change
    clock.advance(10_000)
    _observe(sched, clock, "b")                       # first change
    assert sched.interval("s") == 180
    clock.advance(1000)
    _observe(sched, clock, "c")                       # second change: 1000s apart
    assert sched.interval("s") == 1000
    clock.advance(500)
    _observe(sched, clock, "c")                       # unchanged: not an observation
    assert sched.interval("s") == 1000


def test_inferred_interval_is_bounded():
    from console.index.build import RefreshSchedule
    clock = _Now()
    sched = RefreshSchedule(clock)
    _observe(sched, clock, "a")
    for n in ("b", "c"):
        clock.advance(10)
        _observe(sched, clock, n)
    assert sched.interval("s") == 180                 # 10s apart -> floor
    sched = RefreshSchedule(clock)
    _observe(sched, clock, "a")
    for n in ("b", "c"):
        clock.advance(100_000)
        _observe(sched, clock, n)
    assert sched.interval("s") == 21600               # ceiling


def test_change_history_expires_after_seven_days():
    from console.index.build import RefreshSchedule
    clock = _Now()
    sched = RefreshSchedule(clock)
    _observe(sched, clock, "a")
    clock.advance(1000)
    _observe(sched, clock, "b")
    clock.advance(1000)
    _observe(sched, clock, "c")
    assert sched.interval("s") == 1000
    clock.advance(7 * 86400 - 1000)                   # the first change is exactly 7d old
    assert sched.interval("s") == 1000
    clock.advance(1)                                  # older than 7d: only one change left
    assert sched.interval("s") == 180


def test_due_boundary_and_explicit_interval():
    from console.index.build import RefreshSchedule
    clock = _Now()
    sched = RefreshSchedule(clock)
    assert sched.retained("s", "k") is None           # never fetched: due now
    _observe(sched, clock, "a", explicit=300)
    clock.advance(299)
    assert sched.retained("s", "k") is not None
    clock.advance(1)
    assert sched.retained("s", "k") is None           # exactly due
    assert sched.retained("other", "k") is None       # sources are independent


def test_changed_config_key_drops_the_retained_result():
    from console.index.build import RefreshSchedule
    clock = _Now()
    sched = RefreshSchedule(clock)
    _observe(sched, clock, "a", explicit=300)
    assert sched.retained("s", "k2") is None
    assert sched.retained("s", "k") is None           # entry is gone, history too


def test_failed_attempt_is_kept_visible_and_retried():
    from console.index.build import RefreshSchedule
    clock = _Now()
    sched = RefreshSchedule(clock)
    _observe(sched, clock, "a", explicit=300)
    sched.record("s", "k", _result(newest=None, status=AdapterStatus.FAILED), 300)
    assert sched.retained("s", "k") is None           # retry next cycle
    _observe(sched, clock, "a", explicit=300)         # recovery is not a change
    assert sched.retained("s", "k") is not None
    assert sched.interval("s") == 300


def test_retained_result_keeps_its_fetched_at_while_the_clock_moves_on():
    from console.index.build import RefreshSchedule
    clock = _Now()
    sched = RefreshSchedule(clock)
    _observe(sched, clock, "2026-08-03T00:00:00+00:00", explicit=21600)
    clock.advance(3600)
    kept = sched.retained("s", "k")
    assert kept is not None and kept.fetched_at == "at-2026-08-03T00:00:00+00:00"


def _index(*, cadence=None, status=AdapterStatus.OK, fetched="2026-08-03T12:00:00+00:00"):
    idx = Index()
    idx.add_result(AdapterResult(
        name="checks", status=status, fetched_at=fetched,
        declared_cadence_seconds=cadence,
        entities=(Entity(kind=Kind.COMPONENT, id="c", state=State.HEALTHY,
                         provenance=Provenance("checks")),),
    ))
    return idx


# ------------------------------------------------------------ the clause ---

def test_the_landing_page_carries_an_index_build_time():
    idx = _index(cadence=3600)
    idx.build_info = BuildInfo(built_at=T0.isoformat(), adapters=idx.build_info.adapters,
                               refresh_seconds=60)
    html = html_freshness(idx, T0 + timedelta(hours=3))
    # Read at a glance like every other as-of (alpha-engine-config-I11805): UTC
    # minute and age, the stamp as written kept in the <time> element.
    assert ('index built <time datetime="2026-08-03T12:00:00+00:00" '
            'title="2026-08-03T12:00:00+00:00">2026-08-03 12:00Z · '
            '<span class="age">3h ago</span></time>') in html


def test_a_stale_surface_names_its_build_time_and_age_too():
    """The stale banner is where the age matters most: it is the reader's one
    signal that every row below is at most this current (I11805)."""
    idx = _index(cadence=60)
    idx.build_info = BuildInfo(built_at=T0.isoformat(),
                               adapters=idx.build_info.adapters, refresh_seconds=60)
    html = html_freshness(idx, T0 + timedelta(days=2, hours=1))
    assert "SURFACE STALE — index built <time" in html
    assert '2026-08-03 12:00Z · <span class="age">2d ago</span></time>' in html



def test_every_page_carries_it_not_only_the_landing_view():
    """A reader who arrived on an entity page deep-linked from an alert is
    exactly the reader who must not assume what they are seeing is current."""
    from console.render.html import entity_page, landing_page, list_page

    idx = _index(cadence=3600)
    idx.build_info = BuildInfo(built_at=T0.isoformat(),
                               adapters=idx.build_info.adapters, refresh_seconds=60)
    for html in (list_page(idx, Kind.COMPONENT, {}),
                 entity_page(idx, idx.entity("c"))):
        assert "index built" in html
    # Home says it in plain words (2026-11-04).
    page = landing_page(idx)
    assert "Data as of" in page or "Data from" in page


def test_an_index_older_than_the_shortest_cadence_renders_the_SURFACE_stale():
    """Whole-surface, not row by row — it is one fact about one index, and the
    rows below it are at most as current as it is."""
    idx = _index(cadence=60)
    idx.build_info = BuildInfo(built_at=T0.isoformat(),
                               adapters=idx.build_info.adapters, refresh_seconds=60)
    later = T0 + timedelta(seconds=61)
    assert idx.build_info.is_stale(later)
    assert "SURFACE STALE" in html_freshness(idx, later)
    assert not idx.build_info.is_stale(T0 + timedelta(seconds=59))


def test_the_shortest_cadence_wins_across_sources():
    """A surface is only as current as its most frequently-changing input. One
    fast source must not hide behind a slow one's tolerance."""
    idx = Index()
    for name, cadence in (("slow", 86400.0), ("fast", 60.0)):
        idx.add_result(AdapterResult(name=name, status=AdapterStatus.OK,
                                     fetched_at=T0.isoformat(),
                                     declared_cadence_seconds=cadence))
    assert idx.build_info.shortest_cadence_seconds == 60.0


def test_no_declared_cadence_anywhere_is_NOT_COMPUTABLE_not_fresh():
    """`principles.md` §2.7 forbids rendering "we did not measure" as "fine".
    So staleness is not asserted — and the reason is rendered instead of a
    green tick."""
    idx = _index(cadence=None)
    idx.build_info = BuildInfo(built_at=T0.isoformat(),
                               adapters=idx.build_info.adapters, refresh_seconds=60)
    far_future = T0 + timedelta(days=30)
    assert not idx.build_info.is_stale(far_future)
    assert "not computable" in idx.build_info.staleness_basis()
    assert "not computable" in html_freshness(idx, far_future)


def test_an_unstamped_index_says_it_cannot_say():
    """The honest rendering of a build with no time: not fresh, not stale —
    unable to answer, and saying so."""
    assert "build time unknown" in html_freshness(_index(), T0)


# ----------------------------------------------------- the refresh loop -----

def test_a_build_records_how_long_it_took():
    """`refresh_seconds` alone cannot tell a reader whether the cadence is a
    promise the builder keeps. Measured 2026-08-12: a full pass was 93.5s
    against a declared 60s, so the surface claimed 60-second freshness while
    its data was up to ~153s old (alpha-engine-config-I7124)."""
    sup = Supervisor(lambda: _index(cadence=60), refresh_seconds=60,
                     clock=_clock([0]))
    assert sup.current.build_info.build_seconds is not None
    assert sup.current.build_info.build_seconds >= 0


def test_a_build_slower_than_its_cadence_is_flagged_as_an_overrun():
    """Not a failure — passes do not overlap, so the index is correct. It is an
    honesty defect, because refresh_seconds is rendered as the freshness
    promise."""
    sup = Supervisor(lambda: _index(cadence=60), refresh_seconds=60,
                     clock=_clock([0]))
    info = replace(sup.current.build_info, build_seconds=93.5, refresh_seconds=60)
    assert info.cadence_overrun is True
    assert replace(info, build_seconds=12.0).cadence_overrun is False


def test_build_seconds_and_overrun_reach_both_representations():
    """PR93 recorded the duration on BuildInfo and never put it on the wire,
    so an agent reading GET / still could not tell the cadence was a lie
    (alpha-engine-config-I7124)."""
    idx = _index(cadence=60)
    idx.build_info = replace(
        idx.build_info, built_at=T0.isoformat(),
        build_seconds=93.5, refresh_seconds=60,
    )
    doc = json_freshness(idx, T0)
    assert doc["build_seconds"] == 93.5
    assert doc["cadence_overrun"] is True
    html = html_freshness(idx, T0, detail=True)
    assert "last build 93.5s" in html
    assert "exceeds cadence" in html


def test_an_unmeasured_build_is_not_an_overrun():
    """Fails toward silence: `None` means not measured, never 'too slow'."""
    sup = Supervisor(lambda: _index(cadence=60), refresh_seconds=60,
                     clock=_clock([0]))
    info = replace(sup.current.build_info, build_seconds=None)
    assert info.cadence_overrun is False


def test_deferring_the_first_build_does_not_call_the_builder_in_init():
    """The port has to bind before the index exists.

    On the live box a full pass takes 93.5 seconds over 315 entities, and
    __main__ constructed the supervisor BEFORE binding — so port 5180 was not
    listening for a minute and a half after every restart, which box_health
    confirms over four samples and pages CRITICAL for. Three crucible-dashboard
    deploys produced exactly that on 2026-08-12.
    """
    calls = []

    def builder():
        calls.append(1)
        return _index(cadence=60)

    sup = Supervisor(builder, refresh_seconds=60, clock=_clock([0, 30]),
                     defer_first_build=True)
    assert calls == []            # nothing ran; the caller can bind now
    assert sup.current is not None  # and there is something to serve


def test_a_deferred_supervisor_serves_a_surface_that_says_it_is_not_built_yet():
    """Not-yet-built must be visible, never mistaken for an empty fleet — the
    same reasoning the failed-first-build path already makes, applied to a slow
    one instead of a broken one."""
    sup = Supervisor(lambda: _index(cadence=60), refresh_seconds=60,
                     clock=_clock([0]), defer_first_build=True)
    served = sup.current
    assert served.entity("anything") is None
    info = served.build_info
    assert info.stale_since is not None
    assert "has not completed yet" in info.last_error


def test_the_deferred_build_lands_on_the_first_refresh():
    sup = Supervisor(lambda: _index(cadence=60), refresh_seconds=60,
                     clock=_clock([0, 30]), defer_first_build=True)
    assert sup.current.build_info.stale_since is not None
    assert sup.refresh_once() is True
    assert sup.current.build_info.stale_since is None
    assert sup.current.build_info.last_error is None


def test_the_default_still_builds_eagerly():
    """Every other caller — `dump`, `doctor`, the tests above — wants the index
    to exist when the constructor returns. Only the serving path binds a port."""
    calls = []

    def builder():
        calls.append(1)
        return _index(cadence=60)

    Supervisor(builder, refresh_seconds=60, clock=_clock([0]))
    assert calls == [1]


def test_a_rebuild_swaps_atomically_and_restamps():
    builds = []

    def builder():
        idx = _index(cadence=60)
        builds.append(idx)
        return idx

    sup = Supervisor(builder, refresh_seconds=60, clock=_clock([0, 30]))
    first = sup.current
    assert first.build_info.built_at == T0.isoformat()
    assert sup.refresh_once() is True
    assert sup.current is not first
    assert sup.current.build_info.built_at == (T0 + timedelta(seconds=30)).isoformat()


def test_a_failed_refresh_keeps_the_previous_index_AND_MARKS_IT():
    """Serving stale-and-marked beats serving nothing (§2.3 — a source failure
    never empties the surface). Serving stale-and-SILENT is the failure this
    whole clause exists for."""
    calls = {"n": 0}

    def builder():
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("source unreachable")
        return _index(cadence=60)

    sup = Supervisor(builder, refresh_seconds=60, clock=_clock([0, 30]))
    served = sup.current
    assert sup.refresh_once() is False
    assert sup.current is served              # never emptied
    assert served.entity("c") is not None     # never truncated
    info = served.build_info
    assert info.stale_since is not None
    assert "source unreachable" in info.last_error
    assert info.is_stale(T0)                  # stale regardless of cadence
    assert "SURFACE STALE" in html_freshness(served, T0)


def test_a_collision_on_the_FIRST_build_degrades_instead_of_crashing():
    """nousergon-console-I4 / §3.6, ruled 2026-08-10: a first-boot build
    failure used to propagate out of `Supervisor.__init__` and crash the
    process before it ever served a page — the one case where a source
    failure genuinely emptied the surface (§2.3), because there was no
    previous good index for the refresh-time handling to fall back to.
    Symmetric with `test_a_failed_refresh_keeps_the_previous_index_AND_MARKS_IT`:
    the console itself must come up and say what's wrong, never just fail to
    start.
    """
    def builder():
        raise RuntimeError("namespace collision: two kinds for id 'x'")

    sup = Supervisor(builder, refresh_seconds=60, clock=_clock([0]))
    served = sup.current
    assert served is not None                # the process came up
    assert served.entity("anything") is None  # honestly empty, not fabricated
    info = served.build_info
    assert info.stale_since is not None
    assert "namespace collision" in info.last_error
    assert info.is_stale(T0)
    assert "SURFACE STALE" in html_freshness(served, T0)


def test_a_failed_refresh_is_stale_even_with_no_declared_cadence():
    """The index is older than it claims by an amount nobody has measured."""
    info = BuildInfo(built_at=T0.isoformat(), stale_since=T0.isoformat(),
                     last_error="boom")
    assert info.is_stale(T0)
    assert "last refresh failed" in info.staleness_basis()


def test_no_request_ever_observes_a_partially_built_index():
    """The swap is a single reference assignment under a lock, so a reader
    holds either the whole old graph or the whole new one — never a fleet with
    half its components, which would render as a wave of ABSENT rows."""
    barrier = threading.Event()

    def slow_builder():
        idx = Index()
        for i in range(50):
            idx.add_result(AdapterResult(
                name=f"a{i}", status=AdapterStatus.OK, fetched_at=T0.isoformat(),
                entities=(Entity(kind=Kind.COMPONENT, id=f"c{i}",
                                 state=State.HEALTHY,
                                 provenance=Provenance("t")),)))
            if i == 10:
                barrier.set()
        return idx

    sup = Supervisor(lambda: _index(cadence=60), refresh_seconds=60,
                     clock=_clock([0]))
    sizes = []

    def reader():
        barrier.wait(timeout=2)
        for _ in range(200):
            sizes.append(len(sup.current.all()))

    sup._builder = slow_builder
    t = threading.Thread(target=reader)
    t.start()
    sup.refresh_once()
    t.join()
    # Only ever the complete old index (1) or the complete new one (50).
    assert set(sizes) <= {1, 50}, sorted(set(sizes))


def test_the_refresh_cadence_is_itself_rendered():
    """A refresh interval nobody can see is a claim about freshness that
    cannot be checked."""
    sup = Supervisor(lambda: _index(cadence=3600), refresh_seconds=45,
                     clock=_clock([0]))
    assert "rebuilds every 45s" in html_freshness(sup.current, T0, detail=True)


def test_the_default_refresh_is_declared_in_config():
    from console.config import DEFAULT_REFRESH_SECONDS, supervised_index

    sup = supervised_index({})
    assert sup.current.build_info.refresh_seconds == DEFAULT_REFRESH_SECONDS
    sup2 = supervised_index({"console": {"refresh_seconds": 5}})
    assert sup2.current.build_info.refresh_seconds == 5


# ------------------------------------------------------- both renderings ---

def test_freshness_is_on_every_json_payload_too(monkeypatch):
    """§3.8: a consumer that trusts a row without knowing how old the index is
    has the reader's problem, and it is worse for them because nothing prompts
    them to ask."""
    from console.render.json import payload
    from console.server.router import resolve

    idx = _index(cadence=60)
    idx.build_info = BuildInfo(built_at=T0.isoformat(),
                               adapters=idx.build_info.adapters, refresh_seconds=60)
    for route in ("/", "/component", "/component/c"):
        doc = payload(idx, resolve(route))
        assert doc["index"]["built_at"] == T0.isoformat(), route
        assert doc["index"]["refresh_seconds"] == 60, route


def test_every_source_read_is_recorded_including_the_failed_ones():
    """An adapter that failed is a fact about the surface's COMPLETENESS.
    Dropping it here would make the failure invisible on the page."""
    idx = Index()
    idx.add_result(AdapterResult(name="ok-one", status=AdapterStatus.OK,
                                 fetched_at=T0.isoformat()))
    idx.add_result(AdapterResult(name="dead", status=AdapterStatus.FAILED,
                                 fetched_at=T0.isoformat(),
                                 unavailable=("source",)))
    doc = json_freshness(idx, T0)
    assert {s["name"]: s["status"] for s in doc["sources"]} == {
        "ok-one": "ok", "dead": "failed",
    }
    assert doc["sources"][1]["unavailable"] == ["source"]


@pytest.mark.parametrize("field", [
    "built_at", "stale", "staleness_basis", "sources",
    "build_seconds", "cadence_overrun",
])
def test_the_json_freshness_block_is_complete(field):
    assert field in json_freshness(_index(cadence=60), T0)


# ---------------------------------- fixed-period scheduling (I9003) ---


class _FakeMonotonic:
    """A controllable monotonic clock: `wait()` fast-forwards it rather than
    actually sleeping, so a multi-hour rebuild cadence tests in microseconds.
    """

    def __init__(self, start: float = 0.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _driven_supervisor(builder, *, refresh_seconds, mono, stop_after):
    """A `Supervisor` whose `_loop` can be run synchronously (no thread, no
    real sleep): `wait()` advances the fake clock by the requested amount and
    reports "stop" once `stop_after` builds have happened, so the test
    controls exactly how many cadence periods it observes.
    """
    calls = {"builds": 0}

    def counting_builder():
        calls["builds"] += 1
        return builder()

    def fake_wait(seconds: float) -> bool:
        mono.advance(seconds)
        return calls["builds"] >= stop_after

    return Supervisor(
        counting_builder, refresh_seconds=refresh_seconds, clock=_clock([0]),
        defer_first_build=True, monotonic=mono, wait=fake_wait,
    )


def test_the_rebuild_period_matches_refresh_seconds_when_the_build_is_faster():
    """The old loop waited `refresh_seconds` AFTER each build finished, so a
    180s cadence with a 150s build rebuilt every 330s — build + refresh, not
    the declared cadence, which is this issue's title defect. Scheduling from
    each build's START fixes the period to exactly `refresh_seconds`."""
    mono = _FakeMonotonic()
    starts: list[float] = []

    def builder():
        starts.append(mono.t)
        mono.advance(5.0)  # a build well under the 60s cadence
        return _index(cadence=60)

    sup = _driven_supervisor(builder, refresh_seconds=60, mono=mono, stop_after=4)
    sup._loop()

    assert len(starts) == 4
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert gaps == pytest.approx([60.0, 60.0, 60.0])


def test_cadence_overrun_is_true_and_the_loop_skips_forward_when_the_build_is_slower():
    """When a build takes longer than the cadence, `cadence_overrun` on the
    built index says so by how much (BuildInfo.cadence_overrun,
    build_seconds vs refresh_seconds) — and the loop does not fire a
    back-to-back "catch-up" burst for the periods it missed, which would look
    like a hang rather than an honestly-declared overrun."""
    mono = _FakeMonotonic()
    starts: list[float] = []

    def builder():
        starts.append(mono.t)
        mono.advance(140.0)  # a build well over the 60s cadence
        return _index(cadence=60)

    sup = _driven_supervisor(builder, refresh_seconds=60, mono=mono, stop_after=6)
    sup._loop()

    assert len(starts) == 6
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    # No gap is ever shorter than the build itself — no back-to-back
    # "catch-up" burst for the periods a slow build missed.
    assert all(g >= 140.0 for g in gaps)
    # The schedule converges to firing every whole number of cadence periods
    # that covers the build (ceil(140/60) * 60s = 180s), rather than drifting
    # or free-running on however long each build happens to take.
    assert gaps[-2:] == pytest.approx([180.0, 180.0])

    assert sup.current.build_info.cadence_overrun is True
    assert sup.current.build_info.build_seconds == pytest.approx(140.0)
    assert sup.current.build_info.refresh_seconds == 60.0


def test_every_page_carries_one_short_line_not_every_source():
    """Brian 2026-11-04: the paragraph listing every source was "essentially
    wasted space". Pages name only failed sources; /health has the full read."""
    idx = Index()
    idx.add_result(AdapterResult(name="ok-one", status=AdapterStatus.OK,
                                 fetched_at=T0.isoformat()))
    idx.add_result(AdapterResult(name="dead", status=AdapterStatus.FAILED,
                                 fetched_at=T0.isoformat(), unavailable=("source",)))
    idx.build_info = replace(idx.build_info, built_at=T0.isoformat(),
                             stale_since=T0.isoformat(), bootstrap=True,
                             warm_start_from=T0.isoformat(), build_seconds=342.0)
    line = html_freshness(idx, T0)
    assert "ok-one" not in line and "dead" in line
    assert "restarted and is reloading" in line and "about 6 min" in line
    assert '<a href="/health">details</a>' in line
    assert "ok-one ok" in html_freshness(idx, T0, detail=True)
