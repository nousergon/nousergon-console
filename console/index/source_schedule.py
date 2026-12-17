"""Per-source refresh scheduling for console adapter fetches.

A configured source may declare how often it should be read.  When it does not,
the console derives an interval from observations of the source's newest key:
the average gap between changes seen over the preceding seven days, clamped to
three minutes through six hours.  A source with fewer than two observed changes
has no usable history and falls back to the three-minute floor.

The schedule is independent per source.  A source is due on its first cycle and
once its interval has elapsed since its last successful read.  A failed read
never advances that successful timestamp, so the source stays eligible for the
next cycle.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, cast

#: A source is never scheduled more aggressively than this.
MIN_REFRESH_SECONDS = 180.0
#: Nor less aggressively than this.
MAX_REFRESH_SECONDS = 6.0 * 60.0 * 60.0
#: Observations older than this no longer describe the source's current rate.
HISTORY_WINDOW = timedelta(days=7)

#: Keys a configured source may use to declare its refresh interval.
DECLARED_REFRESH_KEYS = ("refresh_seconds", "cadence_seconds")
#: Config sections whose entries are configured sources.
SOURCE_SECTIONS = ("registry", "registries", "adapters")

_MISSING = object()


@dataclass(frozen=True)
class NewestKeyObservation:
    """One sighting of a source's newest key."""

    key: str
    at: datetime


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _source_name(entry: Mapping[str, object], ordinal: int) -> str:
    for key in ("name", "_name", "adapter", "kind"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return f"source-{ordinal}"


def validate_declared_refresh(source: str, value: object) -> float:
    """Return a declared interval, or raise with the source identified."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"source {source!r}: refresh interval must be a positive number "
            f"of seconds, got {value!r}"
        )
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0.0:
        raise ValueError(
            f"source {source!r}: refresh interval must be a positive number "
            f"of seconds, got {value!r}"
        )
    return seconds


def _validate_entry(name: str, entry: Mapping[str, object]) -> None:
    for key in DECLARED_REFRESH_KEYS:
        if key in entry and entry[key] is not None:
            validate_declared_refresh(name, entry[key])


def _entries(section: object) -> list[Mapping[str, object]]:
    if isinstance(section, Mapping):
        return [cast("Mapping[str, object]", section)]
    if isinstance(section, Sequence) and not isinstance(section, (str, bytes)):
        return [
            cast("Mapping[str, object]", item)
            for item in section
            if isinstance(item, Mapping)
        ]
    return []


def validate_source_refreshes(config: Mapping[str, object]) -> None:
    """Validate every declared source refresh interval in ``config``."""

    ordinal = 0
    for section_name in SOURCE_SECTIONS:
        for entry in _entries(config.get(section_name)):
            ordinal += 1
            name = _source_name(entry, ordinal)
            _validate_entry(name, entry)

            raw_adapter_config = entry.get("config")
            if not isinstance(raw_adapter_config, Mapping):
                continue
            adapter_config = cast("Mapping[str, object]", raw_adapter_config)
            _validate_entry(name, adapter_config)

            keys = adapter_config.get("keys")
            if not isinstance(keys, Sequence) or isinstance(keys, (str, bytes)):
                continue
            for key_ordinal, raw_key_entry in enumerate(keys, start=1):
                if not isinstance(raw_key_entry, Mapping):
                    continue
                key_entry = cast("Mapping[str, object]", raw_key_entry)
                key_name = _source_name(key_entry, key_ordinal)
                if key_name.startswith("source-"):
                    key_name = f"{name}/keys[{key_ordinal}]"
                _validate_entry(key_name, key_entry)


class SourceRefreshSchedule:
    """Track which configured sources are due to be read again."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._declared: dict[str, float] = {}
        self._observations: dict[str, list[NewestKeyObservation]] = {}
        self._last_success: dict[str, float] = {}
        self._cached: dict[str, Any] = {}

    def declare(self, source: str, seconds: object) -> float:
        """Record a source's declared interval, validating it."""

        interval = validate_declared_refresh(source, seconds)
        with self._lock:
            self._declared[source] = interval
        return interval

    def has_declared(self, source: str) -> bool:
        with self._lock:
            return source in self._declared

    def has_observations(self, source: str) -> bool:
        with self._lock:
            return bool(self._observations.get(source))

    def observe(
        self,
        source: str,
        key: str,
        at: datetime | float | None = None,
    ) -> None:
        """Record the newest key seen for ``source`` at ``at`` (or now)."""

        if at is None:
            moment = _utc(self._wall_clock())
        elif isinstance(at, datetime):
            moment = _utc(at)
        else:
            moment = datetime.fromtimestamp(at, tz=timezone.utc)

        with self._lock:
            observations = [
                observation
                for observation in self._observations.get(source, ())
                if moment - observation.at <= HISTORY_WINDOW
            ]
            observations.append(NewestKeyObservation(key=key, at=moment))
            observations.sort(key=lambda observation: observation.at)
            self._observations[source] = observations

    def _derived_interval(self, source: str, now: datetime) -> float:
        with self._lock:
            observations = list(self._observations.get(source, ()))

        recent = [
            observation
            for observation in observations
            if now - observation.at <= HISTORY_WINDOW
            and observation.at <= now
        ]
        changes: list[datetime] = []
        previous_key: str | None = None
        for observation in recent:
            if previous_key is None or observation.key != previous_key:
                changes.append(observation.at)
            previous_key = observation.key

        if len(changes) < 2:
            return MIN_REFRESH_SECONDS
        gaps = [
            (later - earlier).total_seconds()
            for earlier, later in zip(changes, changes[1:])
            if later > earlier
        ]
        if not gaps:
            return MIN_REFRESH_SECONDS
        derived = sum(gaps) / len(gaps)
        return min(max(derived, MIN_REFRESH_SECONDS), MAX_REFRESH_SECONDS)

    def interval_seconds(
        self, source: str, now: datetime | None = None
    ) -> float:
        """The declared interval, or the one derived from observed changes."""

        with self._lock:
            declared = self._declared.get(source)
        if declared is not None:
            return declared
        return self._derived_interval(source, _utc(now or self._wall_clock()))

    def is_due(self, source: str, now: float | None = None) -> bool:
        """True on the first cycle and once the source's interval elapses."""

        instant = self._clock() if now is None else now
        with self._lock:
            last_success = self._last_success.get(source)
        if last_success is None:
            return True
        return instant - last_success >= self.interval_seconds(source)

    def mark_refreshed(self, source: str, now: float | None = None) -> None:
        instant = self._clock() if now is None else now
        with self._lock:
            self._last_success[source] = instant

    def mark_failed(self, source: str) -> None:
        """A failure leaves the last successful refresh untouched."""

        # `last_success` is deliberately not advanced: the next cycle retries.
        with self._lock:
            self._cached.pop(source, None)

    def remember_result(self, source: str, result: Any) -> None:
        with self._lock:
            self._cached[source] = result

    def cached_result(self, source: str) -> Any:
        with self._lock:
            return self._cached.get(source, _MISSING)

    def record_result(self, source: str, result: Any) -> bool:
        """Record a successful or failed read.  Returns True when successful."""

        status = getattr(result, "status", None)
        if getattr(status, "name", "") == "FAILED":
            self.mark_failed(source)
            return False

        declared = getattr(result, "declared_cadence_seconds", None)
        if declared is not None and not self.has_declared(source):
            self.declare(source, declared)
        newest_key = _newest_key(result)
        if newest_key is not None:
            self.observe(source, newest_key)
        self.mark_refreshed(source)
        self.remember_result(source, result)
        return True


def _newest_key(result: Any) -> str | None:
    value = getattr(result, "newest_key", None)
    if value is None and isinstance(result, Mapping):
        value = result.get("newest_key")
    return value if isinstance(value, str) and value else None


def _declared_from_config(config: Mapping[str, Any]) -> object | None:
    for key in ("_refresh_seconds", *DECLARED_REFRESH_KEYS):
        if key in config and config[key] is not None:
            return config[key]
    return None


def _identity(name: str, config: Mapping[str, Any]) -> str:
    for key in ("path", "config_path", "url", "repo", "prefix", "bucket"):
        value = config.get(key)
        if isinstance(value, str) and value:
            return f"{name}:{value}"
    return name


_DEFAULT_SCHEDULE = SourceRefreshSchedule()


def current_source_schedule() -> SourceRefreshSchedule:
    return _DEFAULT_SCHEDULE


def reset_source_schedule() -> None:
    """Discard all process-local scheduling state (used between test cases)."""

    global _DEFAULT_SCHEDULE
    _DEFAULT_SCHEDULE = SourceRefreshSchedule()


def scheduled_fetch(
    name: object,
    fetch: Callable[[dict[str, Any]], Any],
    config: dict[str, Any],
    *,
    schedule: SourceRefreshSchedule | None = None,
) -> tuple[Any, float]:
    """Fetch ``config`` only when its source is due.

    A source with no declaration, no learned cadence and no observations keeps
    the old read-every-cycle behaviour: there is nothing yet from which to
    schedule it.  Once any of those exist, cached results satisfy not-due
    cycles.
    """

    active = schedule or _DEFAULT_SCHEDULE
    fallback = str(name) if isinstance(name, str) and name else "source"
    source = _identity(
        str(config.get("_name") or fallback),
        config,
    )

    declared = _declared_from_config(config)
    if declared is not None:
        active.declare(source, declared)

    has_basis = active.has_declared(source) or active.has_observations(source)
    if has_basis and not active.is_due(source):
        cached = active.cached_result(source)
        if cached is not _MISSING:
            return cached, 0.0

    started = time.monotonic()
    try:
        result = fetch(config)
    except Exception:
        active.mark_failed(source)
        raise
    elapsed = time.monotonic() - started
    active.record_result(source, result)
    return result, elapsed
