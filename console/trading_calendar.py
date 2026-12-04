"""Shared trading-day check — injectable, defaulting to `pandas-market-calendars`
when the optional `calendar` extra is installed (`console-policy.md` §2.3).

Lifted out of `console/adapters/pipeline_reliability.py` on its second adopter
(`console/calendar_cadence.py`, alpha-engine-config-I7050) per
`shared-code-policy.md`'s second-adoption trigger: one trading-day check,
reused, rather than two copies that drift.

Deliberately NOT `krepis.trading_calendar` / `nousergon_lib`: this repo is a
standalone public tool with zero fleet-specific dependencies (README "generic
over sources"; the `aws` extra is the only precedent for an optional
dependency, and it names no vendor's business logic). A private deployment
that wants the fleet's own calendar injects its own `trading_day_checker`
callable instead of relying on this default.
"""
from __future__ import annotations

from collections.abc import Sized
from typing import Callable, Protocol, cast

#: date string (YYYY-MM-DD) -> is this a trading day. Injectable so tests run
#: hermetically with no live calendar library (groom-sweep §8.1).
TradingDayChecker = Callable[[str], bool]


class _Calendar(Protocol):
    def valid_days(self, *, start_date: str, end_date: str) -> Sized: ...


class _CalendarModule(Protocol):
    def get_calendar(self, name: str) -> _Calendar: ...


def default_trading_day_checker() -> TradingDayChecker | None:
    """NYSE trading-day check.

    Dates inside the shipped table's range (`nyse_closures`, 2015 to 2035)
    are answered from it with no third-party import: pandas and numpy cost
    the console about 85 MB of its memory cap (alpha-engine-config-I15010).
    A date outside the range falls back to `pandas-market-calendars` when the
    optional `calendar` extra is installed. With neither, `None`: callers
    declare themselves unable rather than assume every day is a trading day.
    """
    from . import nyse_closures

    library: list[TradingDayChecker | None] = []

    def checker(date_str: str) -> bool:
        day = date_str[:10]
        if nyse_closures.FIRST <= day <= nyse_closures.LAST:
            from datetime import date

            if date.fromisoformat(day).weekday() >= 5:
                return False
            return day not in nyse_closures.CLOSED
        if not library:
            library.append(_library_checker())
        fallback = library[0]
        if fallback is None:
            from datetime import date

            return date.fromisoformat(day).weekday() < 5
        return fallback(day)

    return checker


def _library_checker() -> TradingDayChecker | None:
    """`pandas-market-calendars`-backed check, for dates outside the table."""
    try:
        import pandas_market_calendars as mcal
    except ImportError:
        return None

    # The optional library has no local typing information; describe only
    # the calendar API used here.
    calendar = cast(_CalendarModule, mcal).get_calendar("XNYS")
    _cache: dict[str, bool] = {}

    def checker(date_str: str) -> bool:
        if date_str not in _cache:
            valid = calendar.valid_days(start_date=date_str, end_date=date_str)
            _cache[date_str] = len(valid) > 0
        return _cache[date_str]

    return checker
