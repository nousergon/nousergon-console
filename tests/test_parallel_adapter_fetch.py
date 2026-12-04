"""Adapter reads run concurrently but fold into the index in declared order
(alpha-engine-config-I13625: serial reads put the first build at ~1460s)."""
from __future__ import annotations

import threading
import time
from typing import Callable

import pytest

from console import config as cfg_mod


def _all(jobs):
    return list(cfg_mod._fetch_iter(jobs))


def test_fetch_all_is_concurrent_and_ordered() -> None:
    n = cfg_mod.FETCH_WORKERS
    assert n > 1
    barrier = threading.Barrier(n, timeout=5)

    def make(i: int) -> Callable[[dict], int]:
        def fetch(_cfg: dict) -> int:
            barrier.wait()  # only passes if all n run at once
            time.sleep(0.01 * (n - i))  # finish out of order
            return i
        return fetch

    out = _all([(make(i), {}) for i in range(n)])
    assert [r for r, _ in out] == list(range(n))
    assert all(elapsed >= 0 for _, elapsed in out)


def test_fetch_all_propagates_first_failure_in_order() -> None:
    def ok(_c: dict) -> int:
        return 1

    def boom(_c: dict) -> int:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        _all([(ok, {}), (boom, {}), (ok, {})])


def test_fetch_all_empty_and_single() -> None:
    assert _all([]) == []
    (r, _), = _all([(lambda c: 7, {})])
    assert r == 7


def test_results_are_handed_over_without_running_ahead_of_the_consumer() -> None:
    """At most FETCH_WORKERS reads are started ahead of the result being
    folded, so the build never holds every adapter's result at once."""
    import threading
    started: list[int] = []
    lock = threading.Lock()

    def make(i: int):
        def fetch(_c):
            with lock:
                started.append(i)
            return i
        return fetch

    n = 12
    gen = cfg_mod._fetch_iter([(make(i), {}) for i in range(n)])
    for expect in range(n):
        (r, _) = next(gen)
        assert r == expect
        with lock:
            assert len(started) <= expect + 1 + cfg_mod.FETCH_WORKERS
