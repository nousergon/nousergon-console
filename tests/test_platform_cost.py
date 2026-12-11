from __future__ import annotations

import json
import time
import tracemalloc
from pathlib import Path
from typing import cast

import pytest

from console import platform_cost


def _no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CACHE_DIRECTORY", raising=False)


def test_records_one_fetch_per_source(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_cache(monkeypatch)
    platform_cost.reset()
    platform_cost.begin_source("alpha")
    platform_cost.note_list_call()
    platform_cost.note_get_call()
    platform_cost.note_get_bytes(4096)
    platform_cost.end_source("alpha", wall_seconds=1.25, cpu_seconds=0.5, entities=7)

    data = platform_cost.payload(now=time.time())
    assert data["sources"] == [
        {
            "source": "alpha",
            "wall_seconds": 1.25,
            "cpu_seconds": 0.5,
            "list_calls": 1,
            "get_calls": 1,
            "get_bytes": 4096,
            "entities": 7,
            "cost": 1.75,
        }
    ]


def test_sources_are_sorted_by_cost(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_cache(monkeypatch)
    platform_cost.reset()
    platform_cost.record_source("slow", 3.0, 1.0, 1, 0, 0)
    platform_cost.record_source("fast", 0.5, 0.1, 1, 0, 0)

    assert [row["source"] for row in platform_cost.sources_snapshot()] == [
        "slow",
        "fast",
    ]


def test_percentiles() -> None:
    empty: list[float] = []
    assert platform_cost.percentile(empty, 50.0) == 0.0
    assert platform_cost.p50([4.0]) == 4.0
    assert platform_cost.percentile([1.0, 2.0, 3.0, 4.0], 50.0) == pytest.approx(2.5)
    hundred = [float(value) for value in range(1, 101)]
    assert platform_cost.percentile(hundred, 95.0) == pytest.approx(95.05)
    assert platform_cost.p95(hundred) == pytest.approx(95.05)


def test_routes_report_last_hour_and_last_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_cache(monkeypatch)
    platform_cost.reset()
    now = time.time()
    monkeypatch.setattr(platform_cost.time, "time", lambda: now - 7200.0)
    platform_cost.record_request("/old", 90.0, 10)
    monkeypatch.setattr(platform_cost.time, "time", lambda: now - 60.0)
    platform_cost.record_request("/cacheable", 10.0, 100)
    platform_cost.record_request("/cacheable", 30.0, 200)

    routes = platform_cost.routes_snapshot(now)
    assert [row["route"] for row in routes["last_hour"]] == ["/cacheable"]
    hour = routes["last_hour"][0]
    assert hour["requests"] == 2
    assert hour["p50_ms"] == pytest.approx(20.0)
    assert hour["p95_ms"] == pytest.approx(29.0)
    assert hour["bytes"] == 300
    assert {row["route"] for row in routes["last_day"]} == {"/old", "/cacheable"}


def test_json_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_cache(monkeypatch)
    platform_cost.reset()
    platform_cost.record_request("/entities/x", 2.0, 42)

    data = platform_cost.payload(now=time.time())
    assert set(data) == {"generated_at", "sources", "routes", "process"}
    routes = cast(dict[str, object], data["routes"])
    assert set(routes) == {"last_hour", "last_day"}
    process = cast(dict[str, object], data["process"])
    assert set(process) == {
        "vm_rss_bytes",
        "vm_swap_bytes",
        "cgroup_memory_current_bytes",
        "cgroup_memory_events_high",
        "last_rebuild_seconds",
    }
    parsed = cast("dict[str, object]", json.loads(platform_cost.json_dumps(data)))
    assert parsed == data


def test_page_renders_with_no_data(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_cache(monkeypatch)
    platform_cost.reset()

    page = platform_cost.render_page(platform_cost.payload(now=time.time()))
    assert "<title>Platform cost</title>" in page
    assert "No rebuild has run yet." in page
    assert "No requests recorded yet." in page


def test_request_recording_stays_under_two_megabytes() -> None:
    platform_cost.reset()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for _ in range(1000):
            platform_cost.record_request("/entities/component", 3.0, 512)
        after = tracemalloc.get_traced_memory()[0]
    finally:
        tracemalloc.stop()

    assert after - before < 2 * 1024 * 1024


def test_cache_file_is_written_at_most_every_five_minutes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("CACHE_DIRECTORY", str(cache_dir))
    platform_cost.reset()

    platform_cost.payload(now=time.time())
    path = cache_dir / "platform-cost.json"
    assert path.exists()
    first = path.stat().st_mtime_ns
    platform_cost.payload(now=time.time())
    assert path.stat().st_mtime_ns == first
