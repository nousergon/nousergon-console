"""Per-source rebuild cost records (adapter, S3, and index size)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from console import config as cfg_mod
from console import rebuild_costs
from console.model.envelope import AdapterResult, AdapterStatus


@pytest.fixture(autouse=True)
def _clear_recorder() -> None:
    rebuild_costs.reset()


def test_concurrent_sources_attribute_their_own_s3_calls() -> None:
    ledger = rebuild_costs.SourceCostLedger()
    barrier = threading.Barrier(2)

    def fetch(source: str, lists: int, get_bytes: int) -> None:
        with rebuild_costs.measuring(source) as meter:
            barrier.wait()
            for _ in range(lists):
                rebuild_costs.note_s3_list()
            rebuild_costs.note_s3_get(get_bytes)
            barrier.wait()
        ledger.record(
            rebuild_costs.cost_from_result(
                source,
                None,
                wall_seconds=0.5,
                process_cpu_seconds=0.25,
                meter=meter,
            )
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(fetch, "alpha", 2, 11),
            pool.submit(fetch, "beta", 1, 7),
        ]
        for future in futures:
            future.result()

    alpha = ledger.latest("alpha")
    beta = ledger.latest("beta")
    assert alpha is not None and beta is not None
    assert (alpha.s3_list_calls, alpha.s3_get_calls, alpha.s3_get_bytes) == (2, 1, 11)
    assert (beta.s3_list_calls, beta.s3_get_calls, beta.s3_get_bytes) == (1, 1, 7)


class _FakeS3:
    def __init__(self) -> None:
        self.gets = 0
        self.forwarded = object()

    def get_object(self, **_kwargs: str) -> dict[str, int]:
        self.gets += 1
        return {"ContentLength": 11}

    def list_objects_v2(self, **_kwargs: str) -> dict[str, int]:
        return {"KeyCount": 0}


def test_cache_hit_does_not_count_an_s3_get() -> None:
    underlying = _FakeS3()
    client = rebuild_costs.instrument_s3_client("s3", underlying)
    cache: dict[str, dict[str, int]] = {}

    with rebuild_costs.measuring("cached") as miss:
        cache["key"] = client.get_object(Key="key")
    with rebuild_costs.measuring("cached") as hit:
        cached = cache["key"]
        assert cached["ContentLength"] == 11

    assert miss.s3_get_calls == 1
    assert miss.s3_get_bytes == 11
    assert hit.s3_get_calls == 0
    assert hit.s3_get_bytes == 0
    assert underlying.gets == 1
    assert rebuild_costs.instrument_s3_client("s3", client) is client
    assert rebuild_costs.instrument_s3_client("cloudwatch", underlying) is underlying
    assert client.forwarded is underlying.forwarded

    with rebuild_costs.measuring("listed") as listed:
        assert client.list_objects_v2(Bucket="b") == {"KeyCount": 0}
    assert listed.s3_list_calls == 1


def test_calls_outside_a_rebuild_are_ignored() -> None:
    rebuild_costs.note_s3_list()
    rebuild_costs.note_s3_get(9)
    assert rebuild_costs.active_meter() is None


def test_a_zero_byte_get_is_still_one_call() -> None:
    with rebuild_costs.measuring("zero") as meter:
        rebuild_costs.note_s3_get()
    assert (meter.s3_get_calls, meter.s3_get_bytes) == (1, 0)


def test_unusual_result_shapes_are_measured_without_failing() -> None:
    meter = rebuild_costs.SourceMeter("odd")
    value_status = SimpleNamespace(
        entities=[1, 2],
        claims=[1],
        status=SimpleNamespace(value="ok"),
        detail="fine",
    )
    cost = rebuild_costs.cost_from_result(
        "odd", value_status, wall_seconds=1.0, process_cpu_seconds=0.5, meter=meter
    )
    assert cost.ok is True
    assert cost.status == "ok"
    assert cost.entity_count == 2
    assert cost.claim_count == 1
    assert cost.error == "fine"

    weird = SimpleNamespace(entities=5, claims=7, status="DEGRADED", message="bad")
    weird_cost = rebuild_costs.cost_from_result(
        "odd", weird, wall_seconds=1.0, process_cpu_seconds=0.5, meter=meter
    )
    assert weird_cost.ok is False
    assert weird_cost.status == "degraded"
    assert weird_cost.entity_count == 0
    assert weird_cost.claim_count == 0
    assert weird_cost.error == "bad"

    named_error = SimpleNamespace(entities=(), status=None, error="broken")
    error_cost = rebuild_costs.cost_from_result(
        "odd", named_error, wall_seconds=1.0, process_cpu_seconds=0.5, meter=meter
    )
    assert error_cost.error == "broken"

    unpicklable = SimpleNamespace(entities=(threading.Lock(),), status=None)
    bad_size = rebuild_costs.cost_from_result(
        "odd", unpicklable, wall_seconds=1.0, process_cpu_seconds=0.5, meter=meter
    )
    assert bad_size.index_bytes == 0


def test_history_ignores_unnamed_sources_and_reports_when_empty() -> None:
    ledger = rebuild_costs.SourceCostLedger()
    ledger.record(rebuild_costs.SourceRebuildCost(""))

    assert ledger.latest("missing") is None
    assert ledger.window_total("missing") is None
    assert ledger.latest_all() == {}

    ledger.record(rebuild_costs.SourceRebuildCost("old"), at=0.0)
    assert ledger.window_total("old", now=4000.0) is None
    assert ledger.latest_all() == {}


def test_a_failed_fetch_keeps_its_measurements_and_failure_state() -> None:
    def boom(_config: dict[str, Any]) -> Any:
        rebuild_costs.note_s3_list()
        raise RuntimeError("source is down")

    with pytest.raises(RuntimeError):
        cfg_mod._timed_fetch(boom, {"name": "broken"})

    latest = rebuild_costs.RECORDER.latest("broken")
    assert latest is not None
    assert latest.ok is False
    assert latest.status == "failed"
    assert "source is down" in (latest.error or "")
    assert latest.s3_list_calls == 1
    assert latest.wall_seconds >= 0.0
    assert latest.process_cpu_seconds >= 0.0


def test_a_failed_adapter_result_is_recorded_as_a_failure() -> None:
    def down(_config: dict[str, Any]) -> AdapterResult:
        return AdapterResult(
            name="down", status=AdapterStatus.FAILED, unavailable=("nope",)
        )

    result, _ = cfg_mod._timed_fetch(down, {"name": "down"})

    assert result.status is AdapterStatus.FAILED
    latest = rebuild_costs.RECORDER.latest("down")
    assert latest is not None
    assert latest.ok is False
    assert latest.status == "failed"
    assert latest.error == "nope"


def test_history_keeps_the_latest_rebuild_and_sums_the_hour() -> None:
    ledger = rebuild_costs.SourceCostLedger()
    stale = rebuild_costs.SourceRebuildCost("src", wall_seconds=1000.0)
    first = rebuild_costs.SourceRebuildCost(
        "src",
        wall_seconds=10.0,
        process_cpu_seconds=1.0,
        s3_list_calls=2,
        s3_get_calls=3,
        s3_get_bytes=40,
        entity_count=5,
        claim_count=5,
        index_bytes=60,
    )
    second = rebuild_costs.SourceRebuildCost(
        "src",
        wall_seconds=5.0,
        process_cpu_seconds=2.0,
        s3_list_calls=1,
        s3_get_calls=1,
        s3_get_bytes=10,
        entity_count=2,
        claim_count=2,
        index_bytes=20,
    )
    failed = rebuild_costs.SourceRebuildCost(
        "src", wall_seconds=1.0, ok=False, status="failed", error="boom"
    )

    ledger.record(stale, at=0.0)
    ledger.record(first, at=5000.0)
    ledger.record(second, at=5100.0)
    ledger.record(failed, at=5200.0)

    assert ledger.latest("src") == failed
    total = ledger.window_total("src", now=5200.0)
    assert total is not None
    assert total.rebuilds == 3
    assert total.failures == 1
    assert total.wall_seconds == 16.0
    assert total.process_cpu_seconds == 3.0
    assert total.s3_list_calls == 3
    assert total.s3_get_calls == 4
    assert total.s3_get_bytes == 50
    assert total.entity_count == 7
    assert total.claim_count == 7
    assert total.index_bytes == 80
    assert ledger.latest_all() == {"src": failed}


def test_timed_fetch_records_the_configured_source() -> None:
    result = SimpleNamespace(entities=(1, 2), status=AdapterStatus.OK)

    def fetch(_config: dict[str, Any]) -> Any:
        return result

    got, elapsed = cfg_mod._timed_fetch(fetch, {"_name": "alpha"})

    assert got is result
    assert elapsed >= 0.0
    latest = rebuild_costs.RECORDER.latest("alpha")
    assert latest is not None
    assert latest.ok is True
    assert latest.entity_count == 2
    assert latest.claim_count == 2
    assert latest.index_bytes > 0
