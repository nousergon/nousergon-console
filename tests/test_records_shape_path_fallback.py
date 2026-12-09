"""alpha-engine-config-I15802: a list of paths is an ordered fallback in a
label's `date_fields` and in a path facet, as it already is in `fields` and
`state_field`. The order book is labelled by the session it trades
(`session_date`, books from crucible-trader#200 on) and falls back to the
decision day (`trading_day`) that older books carry."""

from __future__ import annotations

from datetime import date

import pytest

from console.records_shape import resolve_dates, resolve_facets, resolve_label, valid_date_fields

_NEW_BOOK = {"trading_day": "2026-12-08", "session_date": "2026-12-09"}
_OLD_BOOK = {"trading_day": "2026-11-06", "session_date": None}
_FALLBACK = {"session": {"path": ["session_date", "trading_day"]}}


def test_a_list_path_is_a_valid_date_field() -> None:
    assert valid_date_fields(_FALLBACK)


@pytest.mark.parametrize("path", [[], ["session_date", ""], ["session_date", 3], None])
def test_an_empty_or_malformed_list_is_refused(path: object) -> None:
    assert not valid_date_fields({"session": {"path": path}})


def test_the_label_reads_the_session_date_when_the_book_has_one() -> None:
    dates = resolve_dates(_FALLBACK, _NEW_BOOK)
    assert dates == {"session": date(2026, 12, 9)}
    assert resolve_label("Order book {session:%Y-%m-%d}", {}, dates) == "Order book 2026-12-09"


def test_an_older_book_falls_back_to_its_key_day() -> None:
    assert resolve_dates(_FALLBACK, _OLD_BOOK) == {"session": date(2026, 11, 6)}


def test_a_single_path_behaves_as_before() -> None:
    assert resolve_dates({"d": {"path": "trading_day"}}, _NEW_BOOK) == {"d": date(2026, 12, 8)}
    assert resolve_dates({"d": {"path": "session_date"}}, _OLD_BOOK) is None


def test_a_facet_list_path_takes_the_first_present_value() -> None:
    spec = {"trading_day": {"path": ["session_date", "trading_day"]}}
    assert resolve_facets(spec, _NEW_BOOK) == {"trading_day": "2026-12-09"}
    assert resolve_facets(spec, _OLD_BOOK) == {"trading_day": "2026-11-06"}
    assert resolve_facets(spec, {}) == {}


def test_a_facet_list_path_still_translates_through_its_map() -> None:
    spec = {"part": {"path": ["missing", "action"], "map": {"enter": "held"}}}
    assert resolve_facets(spec, {"action": "enter"}) == {"part": "held"}
    assert resolve_facets(spec, {"action": "benchmark"}) == {}
