"""The NYSE trading-day check answers from a shipped table, with no pandas
import (alpha-engine-config-I15010), and falls back to the optional library
only outside the table's range."""
from __future__ import annotations

import sys
from types import ModuleType

import pytest

from console import nyse_closures
from console.trading_calendar import default_trading_day_checker


def test_table_answers_without_importing_the_library(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", None)
    checker = default_trading_day_checker()
    assert checker is not None
    assert checker("2026-08-14") is True          # Friday
    assert checker("2026-08-15") is False         # Saturday
    assert checker("2026-12-25") is False         # Christmas
    assert checker("2026-11-26") is False         # Thanksgiving
    assert checker("2026-11-27") is True          # early close is a session
    assert checker("2025-01-09") is False         # special closure
    assert checker("2026-07-03T13:00:00Z") is False  # observed Independence Day


def test_table_covers_its_declared_range() -> None:
    assert min(nyse_closures.CLOSED) >= nyse_closures.FIRST
    assert max(nyse_closures.CLOSED) <= nyse_closures.LAST
    assert len(nyse_closures.CLOSED) > 150


def test_outside_the_range_uses_the_library_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calendar_calls: list[str] = []

    class FakeCalendar:
        def valid_days(self, *, start_date: str, end_date: str) -> list[str]:
            return [] if start_date == "2040-01-02" else [start_date]

    def get_calendar(name: str) -> FakeCalendar:
        calendar_calls.append(name)
        return FakeCalendar()

    module = ModuleType("pandas_market_calendars")
    setattr(module, "get_calendar", get_calendar)
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", module)

    checker = default_trading_day_checker()
    assert checker is not None
    assert checker("2026-08-14") is True
    assert calendar_calls == []                    # in range: no library
    assert checker("2040-01-02") is False
    assert checker("2040-01-03") is True
    assert calendar_calls == ["XNYS"]              # built once


def test_outside_the_range_without_the_library_is_weekdays(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "pandas_market_calendars", None)
    checker = default_trading_day_checker()
    assert checker is not None
    assert checker("2040-01-02") is True           # Monday
    assert checker("2040-01-07") is False          # Saturday
