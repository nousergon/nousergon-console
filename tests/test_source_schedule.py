from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from console.config import ConfigError, validate_config
from console.index.source_schedule import (
    HISTORY_WINDOW,
    MAX_REFRESH_SECONDS,
    MIN_REFRESH_SECONDS,
    SourceRefreshSchedule,
    scheduled_fetch,
)
from console.model.envelope import AdapterResult, AdapterStatus

BASE = datetime(2026, 8, 1, tzinfo=timezone.utc)


def _ok(name: str = "alpha", cadence: float | None = None) -> AdapterResult:
    return AdapterResult(
        name=name,
        status=AdapterStatus.OK,
        declared_cadence_seconds=cadence,
    )


def _failed(name: str = "alpha") -> AdapterResult:
    return AdapterResult(name=name, status=AdapterStatus.FAILED)


@pytest.mark.parametrize("value", [0, -1, 0.0, "5m", True, float("nan")])
def test_invalid_declared_refresh_fails_validation_naming_the_source(
    value: object,
) -> None:
    config = {
        "registry": {
            "name": "primary",
            "adapter": "yaml-directory",
            "refresh_seconds": value,
        }
    }

    with pytest.raises(ConfigError, match="primary"):
        validate_config(config)


def test_declared_refresh_is_used_before_derivation() -> None:
    schedule = SourceRefreshSchedule()
    schedule.declare("alpha", 600)
    for hour in range(4):
        schedule.observe("alpha", f"key-{hour}", BASE + timedelta(hours=hour))

    assert schedule.interval_seconds(
        "alpha", now=BASE + timedelta(hours=4)
    ) == 600


def test_first_cycle_is_due_and_a_success_pushes_the_interval_out() -> None:
    schedule = SourceRefreshSchedule()
    schedule.declare("alpha", 600)

    assert schedule.is_due("alpha")
    schedule.mark_refreshed("alpha", now=1000.0)
    assert not schedule.is_due("alpha", now=1599.0)
    assert schedule.is_due("alpha", now=1600.0)


def test_a_source_derives_the_average_gap_between_newest_key_changes() -> None:
    schedule = SourceRefreshSchedule()
    for hour in range(8):
        schedule.observe("feed", f"key-{hour}", BASE + timedelta(hours=hour))

    assert schedule.interval_seconds(
        "feed", now=BASE + timedelta(hours=7)
    ) == 3600.0


def test_derived_refresh_is_bounded_to_three_minutes_through_six_hours() -> None:
    fast = SourceRefreshSchedule()
    for second in range(5):
        fast.observe("fast", f"key-{second}", BASE + timedelta(seconds=second))
    assert fast.interval_seconds(
        "fast", now=BASE + timedelta(seconds=4)
    ) == MIN_REFRESH_SECONDS

    slow = SourceRefreshSchedule()
    for day in range(7):
        slow.observe("slow", f"key-{day}", BASE + timedelta(days=day))
    assert slow.interval_seconds(
        "slow", now=BASE + timedelta(days=6)
    ) == MAX_REFRESH_SECONDS


def test_insufficient_or_stale_history_uses_three_minutes() -> None:
    schedule = SourceRefreshSchedule()
    assert schedule.interval_seconds("missing", now=BASE) == MIN_REFRESH_SECONDS

    schedule.observe("single", "only-key", BASE)
    assert schedule.interval_seconds(
        "single", now=BASE + timedelta(minutes=1)
    ) == MIN_REFRESH_SECONDS

    schedule.observe("unchanged", "same-key", BASE)
    schedule.observe("unchanged", "same-key", BASE + timedelta(hours=1))
    assert schedule.interval_seconds(
        "unchanged", now=BASE + timedelta(hours=1)
    ) == MIN_REFRESH_SECONDS

    schedule.observe("old", "old-key", BASE)
    assert schedule.interval_seconds(
        "old", now=BASE + HISTORY_WINDOW + timedelta(seconds=1)
    ) == MIN_REFRESH_SECONDS


def test_a_failed_source_remains_due_and_is_not_marked_refreshed() -> None:
    schedule = SourceRefreshSchedule()
    schedule.declare("alpha", 600)

    assert schedule.record_result("alpha", _failed()) is False
    assert schedule.is_due("alpha", now=0.0)

    schedule.record_result("alpha", _ok())
    schedule.mark_refreshed("alpha", now=1000.0)
    schedule.mark_failed("alpha")
    assert schedule.is_due("alpha", now=1600.0)


def test_scheduled_fetch_retries_a_failed_source_on_the_next_cycle() -> None:
    now = [0.0]
    schedule = SourceRefreshSchedule(clock=lambda: now[0])
    calls: list[dict[str, object]] = []

    def fetch(config: dict[str, object]) -> AdapterResult:
        calls.append(config)
        return _failed()

    config = {"_name": "alpha", "path": "/tmp/alpha", "refresh_seconds": 60}
    scheduled_fetch("alpha", fetch, config, schedule=schedule)
    scheduled_fetch("alpha", fetch, config, schedule=schedule)

    assert len(calls) == 2


def test_scheduled_fetch_skips_a_not_due_source_and_uses_its_last_result() -> None:
    now = [0.0]
    schedule = SourceRefreshSchedule(clock=lambda: now[0])
    calls: list[dict[str, object]] = []

    def fetch(config: dict[str, object]) -> AdapterResult:
        calls.append(config)
        return _ok()

    config = {"_name": "alpha", "path": "/tmp/alpha", "refresh_seconds": 60}
    first, elapsed = scheduled_fetch("alpha", fetch, config, schedule=schedule)
    assert elapsed >= 0.0
    assert len(calls) == 1

    second, elapsed = scheduled_fetch("alpha", fetch, config, schedule=schedule)
    assert second is first
    assert elapsed == 0.0
    assert len(calls) == 1

    now[0] = 61.0
    scheduled_fetch("alpha", fetch, config, schedule=schedule)
    assert len(calls) == 2


def test_a_result_can_declare_its_own_cadence_for_later_cycles() -> None:
    now = [0.0]
    schedule = SourceRefreshSchedule(clock=lambda: now[0])
    calls: list[dict[str, object]] = []

    def fetch(config: dict[str, object]) -> AdapterResult:
        calls.append(config)
        return _ok(cadence=120.0)

    config = {"_name": "alpha", "path": "/tmp/alpha"}
    scheduled_fetch("alpha", fetch, config, schedule=schedule)
    scheduled_fetch("alpha", fetch, config, schedule=schedule)

    assert len(calls) == 1
    assert schedule.interval_seconds("alpha") == 120.0
