"""The index has an as-of too, and it bounds every other one (§5.9).

A surface built once at start and served indefinitely renders every row's
as-of **frozen at boot** while looking exactly like a live one — and it is
invisible precisely because the rows stay internally consistent with each
other. That is §5.2's forbidden shape at the largest available grain: a claim
about the past rendered as a claim about now, with nothing on the page
contradicting it. A console up for a week shows a week-old fleet, confidently.

So the index carries a `BuildInfo`: when it was built, which adapters were read
and when, which failed, and the shortest cadence any of its sources declared.
From those, one derived fact — **is this whole surface stale** — rendered at
surface level rather than row by row, because it is one fact about one index.

The refresh loop lives here too. Three properties, and each exists because its
absence is a specific way of lying:

- **Atomic swap.** A request never sees a half-built index, so a rebuild cannot
  briefly render a fleet that has half its components.
- **A failed refresh keeps serving the previous index, WITH A MARKER.** Serving
  stale-and-marked beats serving nothing (§2.3 — a source failure never empties
  the surface); serving stale-and-silent is the failure this module exists for.
- **The cadence is itself rendered.** A refresh interval nobody can see is a
  claim about freshness that cannot be checked.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .graph import Index

from ..model.envelope import AdapterResult, AdapterStatus  # noqa: E402


@dataclass(frozen=True)
class AdapterFetch:
    """One source's read: when, whether it worked, and what it could not give."""

    name: str
    status: str
    fetched_at: str | None
    cadence_seconds: float | None
    unavailable: tuple[str, ...] = ()
    #: Wall time of this source's fetch on the pass that produced the index.
    #: None means not measured — never 0.0, which would claim a free read
    #: (alpha-engine-config-I7124 deliverable 1).
    elapsed_seconds: float | None = None

    @classmethod
    def of(
        cls,
        result: AdapterResult,
        elapsed_seconds: float | None = None,
    ) -> "AdapterFetch":
        return cls(
            name=result.name,
            status=result.status.value,
            fetched_at=result.fetched_at,
            cadence_seconds=result.declared_cadence_seconds,
            unavailable=result.unavailable,
            elapsed_seconds=elapsed_seconds,
        )


#: The build stages, in the order a build runs them, each with the boundary it
#: measures (alpha-engine-config-I13957). A stage is a WALL-CLOCK span on the
#: build thread; the stages tile the build and never overlap, with the two
#: marked exceptions below. A stage that did not run on a pass is reported with
#: `seconds: null` -- never 0.0, which would claim a free stage -- and nothing
#: here is ever derived by subtracting one number from another.
STAGE_DEFINITIONS: dict[str, str] = {
    "warm_restore": (
        "Supervisor: load the last-good index cache after a restart, before "
        "the build proper. Null on every build that is not the first build "
        "of a process."),
    "config_parse": (
        "Parse and validate every declared block (milestones, planner, pages, "
        "products and so on) before any source is read."),
    "registry_read": "Read each registry, serially, one read at a time.",
    "adapter_fetch": (
        "Run every enabled adapter's read (up to FETCH_WORKERS at once) and "
        "fold the results into the index in declared order. The individual "
        "source reads inside it overlap each other."),
    "planner_reads": (
        "Read the delivery planner's required issues and the planning "
        "board's epic sub-issues. Null when the config declares neither."),
    "planning_board_read": "Read the planning board's saved ranks and dates.",
    "your_actions_read": (
        "Read the open issues behind Your actions. Null when not declared."),
    "tick_lists_read": "Read each tick list's marks. Null when none declared.",
    "driver_bindings": (
        "Resolve every descriptor binding through its driver, serially."),
    "triage_overlay_read": "Read the triage overlay. Null when not declared.",
    "exceptions_baseline_read": (
        "Read the exceptions baseline and its trend. Null when not declared."),
    "onboarding_cost": "Compute section 9.8's onboarding cost (git history).",
    "answer_latency": (
        "Run the standing question set against the index just built "
        "(section 9.4). Any graph fold it triggers is inside this span."),
    "milestone_journal": (
        "Attach the declared views and write the milestone clause journal."),
    "landing_model": "Construct the landing view's model once for the build.",
    "publish": (
        "Render and write the planner document to its declared object. Null "
        "when no publish target is declared."),
    "graph_fold": (
        "NESTED, overlaps the stages above: the summed wall time of every "
        "non-cached Index.finalize() (claim merge and resolution) during the "
        "build. Its time is already inside whichever stage triggered it; "
        "never add it to them."),
}

STAGE_ORDER: tuple[str, ...] = tuple(STAGE_DEFINITIONS)

#: Stages whose time is contained in another stage's span.
NESTED_STAGES: frozenset[str] = frozenset({"graph_fold"})


@dataclass(frozen=True)
class BuildStage:
    """One build stage's wall-clock span (see `STAGE_DEFINITIONS`)."""

    name: str
    #: None means the stage did not run or was not measured -- never 0.0.
    seconds: float | None
    #: "ok", "failed" (the stage raised, or recorded a failure), or None.
    outcome: str | None = None


@dataclass(frozen=True)
class BuildInfo:
    """When this index was built and from what. Rendered, never inferred."""

    built_at: str
    adapters: tuple[AdapterFetch, ...] = ()
    #: How often the console intends to rebuild. Declared so a reader can check
    #: the freshness claim rather than take it.
    refresh_seconds: float | None = None
    #: Set when a rebuild was attempted and failed: this index is the PREVIOUS
    #: one, still served, and saying so. Never silently retained.
    stale_since: str | None = None
    last_error: str | None = None
    #: How long the pass that produced this index actually took.
    #:
    #: Declared next to `refresh_seconds` on purpose: the two together are the
    #: only way a reader can tell whether the cadence is a promise the builder
    #: can keep. Measured 2026-08-12 on the live box, a full pass was 93.5s
    #: against a declared 60s refresh — so the surface reported a 60-second
    #: freshness while its data was up to ~153s old, and nothing said so
    #: (alpha-engine-config-I7124).
    build_seconds: float | None = None
    #: True only for the deliberate bootstrap window `Supervisor` seeds when
    #: `defer_first_build=True` and the first real build has not finished yet
    #: (§9 below) — never for a build that actually FAILED, which is
    #: distinguished by `last_error` alone. A consumer reading `0 of 0` off a
    #: raw, adapter-less `Index()` cannot otherwise tell "retry me, a build is
    #: in flight" from "this is genuinely the fleet's state" or "something
    #: broke" (alpha-engine-config-I9052 deliverable 2).
    bootstrap: bool = False
    #: Set when this index was loaded from the last-good cache at a restart
    #: (`warm_start.py`): the `built_at` of the build it came from. Always
    #: paired with `bootstrap=True` and `stale_since`, never served as current.
    warm_start_from: str | None = None
    #: Wall-clock spans of this build's stages (alpha-engine-config-I13957).
    #: Distinct from each source's `elapsed_seconds`, which is one read's
    #: duration and overlaps its siblings.
    stages: tuple[BuildStage, ...] = ()
    #: The stages a build that FAILED got through, recorded on the still-served
    #: previous index beside `last_error`. Empty when the last build worked.
    last_failed_stages: tuple[BuildStage, ...] = ()
    #: "warm" / "cold" for the first build after a restart (a last-good cache
    #: was / was not restored), None for every steady-state rebuild, so warm and
    #: cold starts are never averaged together.
    restart_cache: str | None = None

    @property
    def cadence_overrun(self) -> bool:
        """The build takes longer than the cadence it claims to keep.

        Not a failure — the loop does not overlap passes, so the index is
        correct. It is a HONESTY defect: `refresh_seconds` is rendered to every
        consumer as the freshness promise, and while this is true that number
        is not the interval anyone is actually getting.
        """
        if self.build_seconds is None or self.refresh_seconds is None:
            return False
        return self.build_seconds > self.refresh_seconds

    @property
    def shortest_cadence_seconds(self) -> float | None:
        """The tightest freshness promise any source made.

        The index may not outlive it: a surface is only as current as its most
        frequently-changing input, and reporting otherwise would let one
        fast-moving source hide behind a slow one's tolerance.
        """
        declared = [
            a.cadence_seconds for a in self.adapters
            if a.cadence_seconds and a.cadence_seconds > 0
        ]
        return min(declared) if declared else None

    def age_seconds(self, now: datetime) -> float | None:
        stamp = _parse(self.built_at)
        return None if stamp is None else (now - stamp).total_seconds()

    def is_stale(self, now: datetime) -> bool:
        """Whether the whole surface is stale (§5.9).

        A failed refresh is stale by definition — the index is older than it
        claims to be by an amount nobody has measured. Otherwise it is stale
        when it has outlived the shortest cadence its sources declared.

        With no declared cadence anywhere, staleness is **not computable**, and
        this returns False while `staleness_basis` says why. That is the honest
        pair: `principles.md` §2.7 forbids rendering "we did not measure" as
        "fine", so the caller renders the reason, not a green tick.
        """
        if self.stale_since is not None:
            return True
        cadence = self.shortest_cadence_seconds
        age = self.age_seconds(now)
        if cadence is None or age is None:
            return False
        return age > cadence

    def staleness_basis(self) -> str:
        if self.stale_since is not None:
            return f"last refresh failed at {self.stale_since}"
        cadence = self.shortest_cadence_seconds
        if cadence is None:
            return "not computable — no source declared a cadence"
        return f"shortest declared source cadence {cadence:g}s"


def _parse(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None


def now_iso(clock: Callable[[], datetime] | None = None) -> str:
    return (clock or _utc_now)().isoformat()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


#: Bounds on a source's refresh interval, explicit or inferred.
MIN_REFRESH_SECONDS = 180.0
MAX_REFRESH_SECONDS = 21600.0
#: Change observations older than this no longer inform the inferred interval.
HISTORY_WINDOW_SECONDS = 7 * 24 * 3600.0


def newest_key(result: AdapterResult) -> str | None:
    """The newest freshness stamp a result carries (its newest key's as-of)."""
    best: tuple[datetime, str] | None = None
    for ent in result.entities:
        raw = ent.provenance.as_of
        stamp = _parse(str(raw)) if raw else None
        if stamp is None:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        if best is None or stamp > best[0]:
            best = (stamp, str(raw))
    return None if best is None else best[1]


@dataclass
class _Scheduled:
    config_key: str
    result: AdapterResult
    last_attempt: datetime
    explicit: float | None
    newest: str | None = None
    changes: list[datetime] = field(default_factory=list)
    retry: bool = False
    seen: bool = False


class RefreshSchedule:
    """Which sources are due this cycle, and the last result of those that are not.

    Holds each source's last result so a source that is not due is neither
    LISTed nor read: the retained result (and its own `fetched_at`) is folded
    again unchanged, so skipping a read can never reset an observation's
    timestamp. Entities keep their own as-of stamps, which freshness is judged
    against the current clock, not against when the console last looked.
    The interval is the source's explicit `refresh:` or, without one, inferred
    from how often its newest key changed in the last seven days.
    """

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or _utc_now
        self._lock = threading.Lock()
        self._entries: dict[str, _Scheduled] = {}

    def interval(self, source: str) -> float:
        with self._lock:
            entry = self._entries.get(source)
            return MIN_REFRESH_SECONDS if entry is None else self._interval(entry)

    def _interval(self, entry: _Scheduled) -> float:
        if entry.explicit is not None:
            return entry.explicit
        horizon = self._clock().timestamp() - HISTORY_WINDOW_SECONDS
        entry.changes = [c for c in entry.changes if c.timestamp() >= horizon]
        if len(entry.changes) < 2:
            return MIN_REFRESH_SECONDS
        span = (entry.changes[-1] - entry.changes[0]).total_seconds()
        mean = span / (len(entry.changes) - 1)
        return min(max(mean, MIN_REFRESH_SECONDS), MAX_REFRESH_SECONDS)

    def retained(self, source: str, config_key: str) -> AdapterResult | None:
        """The last result when the source is not due; None when it must be read."""
        with self._lock:
            entry = self._entries.get(source)
            if entry is None:
                return None
            if entry.config_key != config_key:
                del self._entries[source]
                return None
            if entry.retry:
                return None
            age = (self._clock() - entry.last_attempt).total_seconds()
            if age >= self._interval(entry):
                return None
            return entry.result

    def record(self, source: str, config_key: str, result: AdapterResult,
               explicit: float | None) -> None:
        now = self._clock()
        with self._lock:
            entry = self._entries.get(source)
            if entry is None or entry.config_key != config_key:
                entry = _Scheduled(config_key, result, now, explicit)
                self._entries[source] = entry
            entry.result = result
            entry.last_attempt = now
            entry.explicit = explicit
            if result.status is not AdapterStatus.OK:
                # Visible, and retried on the next cycle.
                entry.retry = True
                return
            entry.retry = False
            newest = newest_key(result)
            if entry.seen and newest is not None and newest != entry.newest:
                entry.changes.append(now)
            if newest is not None or not entry.seen:
                entry.newest = newest
            entry.seen = True


class Supervisor:
    """Rebuilds the index on a cadence and swaps it atomically (§5.9).

    Holds exactly one mutable reference. Handlers read `current` — never the
    index being built — so a rebuild is invisible to an in-flight request and
    a half-built graph is never rendered.
    """

    def __init__(
        self,
        builder: Callable[[], Index],
        refresh_seconds: float,
        clock: Callable[[], datetime] | None = None,
        *,
        defer_first_build: bool = False,
        monotonic: Callable[[], float] | None = None,
        wait: Callable[[float], bool] | None = None,
        warm_start_path: str | None = None,
    ) -> None:
        self._builder = builder
        # Where the last good index is kept across restarts (warm_start.py);
        # None keeps the old behaviour (an empty index until the first build).
        self._warm_start_path = warm_start_path
        self._digest: str | None = None
        self._refresh_seconds = refresh_seconds
        self._clock = clock or _utc_now
        # Injectable so the fixed-period scheduling in `_loop` is testable
        # without a real clock or a real sleep (alpha-engine-config-I9003):
        # `monotonic` drives both build-duration measurement and scheduling,
        # `wait` stands in for `self._stop.wait` (returns True to stop, like
        # `Event.wait`'s own contract).
        self._monotonic = monotonic or time.monotonic
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wait = wait or self._stop.wait
        self._thread: threading.Thread | None = None
        self._built_once = False
        self._warm_pending = defer_first_build
        # When the most recent build STARTED (not finished) — the anchor
        # `_loop` schedules the next one from (alpha-engine-config-I9003).
        # `None` only in the `defer_first_build` window before any real build
        # has run.
        self._last_build_started: float | None = None
        if defer_first_build:
            # The first build is the caller's LATENCY, not just its data. On the
            # live box a full pass over six adapters takes 93.5 seconds
            # (measured 2026-08-12, 315 entities), and __main__ constructs the
            # supervisor BEFORE it binds the port — so for a minute and a half
            # after every restart, port 5180 was not listening at all. box_health
            # confirms a problem over four samples (~30s) and pages CRITICAL
            # "port not listening", which is what three crucible-dashboard
            # deploys produced in forty minutes on 2026-08-12.
            #
            # A monitoring surface that is DOWN while it works out what to say
            # is the failure it exists to detect, one layer up. So: seed the
            # same empty, marked-stale Index the build-failure path below
            # already seeds, let the caller bind immediately, and let the
            # supervisor thread do the first build. The surface comes up saying
            # "not built yet" rather than refusing connections — the identical
            # argument that comment makes about a FAILED first build, applied to
            # a SLOW one.
            self._current = self._blank_stale(
                RuntimeError("first index build has not completed yet"),
                bootstrap=True,
            )
            return
        started = self._monotonic()
        self._last_build_started = started
        try:
            self._current = builder()
        except Exception as exc:  # noqa: BLE001 - symmetric with refresh_once
            # A collision (or any other build failure) in the FIRST build used
            # to propagate out of __init__ and crash the process before it
            # ever bound a port — the one case where a source failure emptied
            # the surface entirely (§2.3), because there was no previous good
            # index for refresh_once()'s handling to fall back to. An empty,
            # freshly-marked-stale Index is that fallback: the monitoring
            # surface itself comes up and says what's wrong, rather than the
            # deploy just failing silently from the outside.
            # Local import: graph.py imports FROM this module (AdapterFetch,
            # BuildInfo), so a module-level import here would be circular.
            self._current = self._blank_stale(exc)
            return
        _stamp(self._current, self._clock, refresh_seconds,
               build_seconds=self._monotonic() - started)
        self._built_once = True

    def _code_digest(self) -> str:
        if self._digest is None:
            from . import warm_start
            self._digest = warm_start.code_digest()
        return self._digest

    def _warm_seed(self) -> Index | None:
        """The last good index from before the restart, marked, or None."""
        if not self._warm_start_path:
            return None
        from . import warm_start

        index = warm_start.load(self._warm_start_path, self._code_digest())
        if index is None:
            return None
        built = index.build_info.built_at
        index.build_info = replace(
            index.build_info,
            bootstrap=True,
            warm_start_from=built,
        )
        _mark_stale(index, self._clock, RuntimeError(
            "first index build has not completed yet; showing the index "
            f"built {built}, from before the restart"))
        return index

    def _restore_warm(self) -> tuple[BuildStage | None, str | None]:
        """Restore the last-good cache once; return its span and warm/cold.

        (None, None) when no restore was attempted this pass.
        """
        # Only the background builder calls this in serving mode, AFTER bind.
        # Disk reads, unpickling and compatibility renders can all be expensive.
        if not self._warm_pending:
            return None, None
        self._warm_pending = False
        started = self._monotonic()
        try:
            seed = self._warm_seed()
        except BaseException as exc:
            setattr(exc, "build_stages", (BuildStage(
                "warm_restore", self._monotonic() - started, "failed"),))
            raise
        if seed is not None:
            with self._lock:
                self._current = seed
        return (BuildStage("warm_restore", self._monotonic() - started, "ok"),
                "warm" if seed is not None else "cold")

    def _save_warm(self, index: Index) -> None:
        """Save the warm-start copy, at most every `WARM_SAVE_SECONDS`.

        Pickling the whole index builds a memo of every object in it, a
        transient roughly the size of the index itself; doing that after every
        3-minute rebuild kept the process at its peak and in swap
        (alpha-engine-config-I15010). The copy only serves the minutes after a
        restart, already marked stale, so an older one costs nothing.
        """
        if not self._warm_start_path:
            return
        now = self._monotonic()
        last = getattr(self, "_warm_saved_at", None)
        if last is not None and now - last < WARM_SAVE_SECONDS:
            return
        self._warm_saved_at = now
        from . import warm_start
        warm_start.save(index, self._warm_start_path, self._code_digest())

    def _blank_stale(self, exc: Exception, *, bootstrap: bool = False) -> Index:
        """An empty index carrying the reason it is empty.

        Shared by the two cases that have no index to serve yet — the first
        build FAILED, and the first build has not FINISHED. Both want the same
        thing: a surface that comes up and says what is wrong — but they are
        different findings (a deliberate, transient window versus a real
        defect), so `bootstrap` distinguishes them on the payload
        (alpha-engine-config-I9052 deliverable 2) rather than making a
        consumer infer the difference from `last_error`'s text.
        """
        # Local import: graph.py imports FROM this module (AdapterFetch,
        # BuildInfo), so a module-level import here would be circular.
        from .graph import Index

        index = Index()
        index.build_info = replace(
            index.build_info,
            built_at=now_iso(self._clock),
            refresh_seconds=self._refresh_seconds,
            bootstrap=bootstrap,
        )
        _mark_stale(index, self._clock, exc)
        return index

    @property
    def current(self) -> Index:
        with self._lock:
            return self._current

    def refresh_once(self) -> bool:
        """Rebuild and swap. Returns whether it worked.

        A failure does NOT raise and does not clear the surface: the previous
        index stays served and is marked (§2.3, §5.9). The exception's text
        goes on the marker rather than to a log nobody reads — the person who
        needs it is looking at the page.
        """
        started = self._monotonic()
        self._last_build_started = started
        warm: BuildStage | None = None
        restart_cache: str | None = None
        try:
            warm, restart_cache = self._restore_warm()
            fresh = self._builder()
        except Exception as exc:  # noqa: BLE001 - the marker IS the handling
            with self._lock:
                _mark_stale(self._current, self._clock, exc)
                self._current.build_info = replace(
                    self._current.build_info,
                    last_failed_stages=_with_warm(
                        warm, getattr(exc, "build_stages", ())))
                # A failed build ENDS the bootstrap window: it is no longer
                # "has not finished" but "failed", the distinction `bootstrap`
                # exists to carry (see `_blank_stale`). Left set, a warm-started
                # surface read "restarted and reloading" over every later
                # failure (I13239, codex 91fd3e1bd4e7adea).
                info = self._current.build_info
                if info.bootstrap or info.warm_start_from:
                    self._current.build_info = replace(
                        info, bootstrap=False, warm_start_from=None)
            return False
        _stamp(fresh, self._clock, self._refresh_seconds,
               build_seconds=self._monotonic() - started)
        fresh.build_info = replace(
            fresh.build_info,
            stages=_with_warm(warm, fresh.build_info.stages),
            restart_cache=restart_cache)
        with self._lock:
            self._current = fresh
            self._built_once = True
        self._save_warm(fresh)
        del fresh
        _release_memory()
        return True

    def start(self) -> None:
        if self._thread is not None:  # pragma: no cover - idempotent guard
            return
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _loop(self) -> None:
        # Build IMMEDIATELY when __init__ deferred it, rather than after the
        # first cadence wait. Waiting would leave the surface blank for
        # refresh_seconds on top of the build itself, which trades a port that
        # does not answer for a page that says nothing — a worse deal, because
        # the second one looks healthy.
        if not self._built_once:
            self.refresh_once()
        # Fixed-period scheduling, not build-then-wait (alpha-engine-config-
        # I9003): `next_start` is anchored on the START of the last build
        # (`_last_build_started`, set by whichever build actually ran — the
        # synchronous one in `__init__` or the one just above) and advances by
        # exactly `refresh_seconds` each pass, so a build shorter than the
        # cadence reproduces the declared cadence exactly instead of the old
        # `build_seconds + refresh_seconds` (measured live: 208-240s build +
        # 180s wait = ~330-420s between builds against a declared 180s cadence
        # — build+refresh, not the declared cadence, is this issue's title).
        # When a build overruns the cadence, `cadence_overrun` on the index
        # already says so (BuildInfo.cadence_overrun); the loop's own job is
        # to never fire a "catch-up" burst of back-to-back rebuilds for the
        # missed periods — that would look like a hang, not a fix — so it
        # skips forward to the next boundary still in the future.
        anchor = self._last_build_started
        if anchor is None:  # pragma: no cover - defensive; refresh_once above always sets it
            anchor = self._monotonic()
        next_start = anchor + self._refresh_seconds
        while True:
            wait_for = max(next_start - self._monotonic(), 0.0)
            if self._wait(wait_for):
                return
            self.refresh_once()
            next_start += self._refresh_seconds
            now = self._monotonic()
            if next_start <= now:
                periods_missed = int((now - next_start) // self._refresh_seconds) + 1
                next_start += periods_missed * self._refresh_seconds


def _with_warm(warm: BuildStage | None,
               stages: tuple[BuildStage, ...]) -> tuple[BuildStage, ...]:
    """The supervisor's own span in front of the builder's, never twice."""
    if warm is None:
        return tuple(stages)
    return (warm,) + tuple(st for st in stages if st.name != "warm_restore")


def _stamp(index: Index, clock: Callable[[], datetime], refresh_seconds: float,
           build_seconds: float | None = None) -> None:
    index.build_info = replace(
        index.build_info,
        built_at=now_iso(clock),
        refresh_seconds=refresh_seconds,
        build_seconds=build_seconds,
        stale_since=None,
        last_error=None,
        bootstrap=False,
        warm_start_from=None,
        last_failed_stages=(),
    )


def _mark_stale(index: Index, clock: Callable[[], datetime], exc: Exception) -> None:
    index.build_info = replace(
        index.build_info,
        stale_since=now_iso(clock),
        last_error=f"{type(exc).__name__}: {exc}",
    )


#: How often the warm-start copy is rewritten (see `Supervisor._save_warm`).
WARM_SAVE_SECONDS = 30 * 60


def _release_memory() -> None:
    """Hand the previous index and the build's garbage back to the OS.

    The old index is unreachable once the new one is swapped in, but CPython
    frees into glibc's heap, which keeps the pages; without a trim the process
    holds its build PEAK forever and the cgroup pushes it into swap
    (alpha-engine-config-I15010). `malloc_trim` is glibc-only; elsewhere this
    is just a collection.
    """
    import gc

    gc.collect()
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass

