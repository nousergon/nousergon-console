"""Per-source costs of an index rebuild.

Every configured source is fetched concurrently during a rebuild.  This module
keeps one record for each source's most recent rebuild and a rolling one-hour
sum, including the S3 calls made on that source's behalf.  Counting is
thread-local: a worker thread only ever attributes calls to the source it is
currently measuring, so concurrent fetches cannot borrow each other's numbers.
"""

from __future__ import annotations

import math
import pickle
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

#: The rolling window over which rebuild costs are summed.
WINDOW_SECONDS = 3600.0


@dataclass(frozen=True)
class SourceRebuildCost:
    """What one rebuild of one configured source cost."""

    source: str
    wall_seconds: float = 0.0
    process_cpu_seconds: float = 0.0
    s3_list_calls: int = 0
    s3_get_calls: int = 0
    s3_get_bytes: int = 0
    entity_count: int = 0
    claim_count: int = 0
    index_bytes: int = 0
    ok: bool = True
    status: str = "ok"
    error: str | None = None


@dataclass(frozen=True)
class SourceCostSum:
    """The sum of one source's rebuilds inside the rolling window."""

    source: str
    window_seconds: float
    rebuilds: int
    failures: int
    wall_seconds: float
    process_cpu_seconds: float
    s3_list_calls: int
    s3_get_calls: int
    s3_get_bytes: int
    entity_count: int
    claim_count: int
    index_bytes: int


class SourceMeter:
    """S3 counters for one source on the current thread."""

    __slots__ = ("source", "s3_list_calls", "s3_get_calls", "s3_get_bytes")

    def __init__(self, source: str) -> None:
        self.source = source
        self.s3_list_calls = 0
        self.s3_get_calls = 0
        self.s3_get_bytes = 0


class _MeterStack(threading.local):
    stack: list[SourceMeter]

    def __init__(self) -> None:
        self.stack = []


_STACK = _MeterStack()


@contextmanager
def measuring(source: str) -> Iterator[SourceMeter]:
    """Attribute S3 calls on this thread to ``source`` for the block."""
    meter = SourceMeter(source)
    _STACK.stack.append(meter)
    try:
        yield meter
    finally:
        popped = _STACK.stack.pop()
        if popped is not meter:  # pragma: no cover - protects thread state
            raise RuntimeError("source cost meters were popped out of order")


def active_meter() -> SourceMeter | None:
    """The meter for the source being fetched on this thread, if any."""
    stack = _STACK.stack
    return stack[-1] if stack else None


def note_s3_list() -> None:
    """Record one S3 LIST call against the active source, if there is one."""
    meter = active_meter()
    if meter is not None:
        meter.s3_list_calls += 1


def note_s3_get(bytes_read: int = 0) -> None:
    """Record one S3 GET call and its payload size against the active source."""
    meter = active_meter()
    if meter is not None:
        meter.s3_get_calls += 1
        if bytes_read > 0:
            meter.s3_get_bytes += bytes_read


def _status_name(status: Any) -> str:
    if status is None:
        return "ok"
    name = getattr(status, "name", None)
    if isinstance(name, str):
        return name.lower()
    value = getattr(status, "value", None)
    if isinstance(value, str):
        return value.lower()
    return str(status)


def _entities(result: Any) -> tuple[Any, ...]:
    entities = getattr(result, "entities", ())
    if isinstance(entities, tuple):
        return entities
    try:
        return tuple(entities)
    except TypeError:
        return ()


def _claim_count(result: Any, entity_count: int) -> int:
    claims = getattr(result, "claims", None)
    if claims is None:
        # An AdapterResult carries one claim per entity, so the counts agree
        # until an adapter grows an explicit claims collection.
        return entity_count
    try:
        return len(claims)
    except TypeError:
        return entity_count


def _pickled_size(entities: tuple[Any, ...]) -> int:
    try:
        return len(pickle.dumps(entities, protocol=pickle.HIGHEST_PROTOCOL))
    except (pickle.PickleError, TypeError, AttributeError, RecursionError):
        return 0


def _result_error(result: Any) -> str | None:
    for attr in ("error", "detail", "message"):
        value = getattr(result, attr, None)
        if value:
            return str(value)
    unavailable = getattr(result, "unavailable", ())
    if unavailable:
        return "; ".join(str(item) for item in unavailable)
    return None


def cost_from_result(
    source: str,
    result: Any,
    *,
    wall_seconds: float,
    process_cpu_seconds: float,
    meter: SourceMeter,
    error: BaseException | None = None,
) -> SourceRebuildCost:
    """Build a source record from a fetch result (or its failure)."""
    entities = _entities(result)
    status = _status_name(getattr(result, "status", None))
    ok = error is None and status == "ok"
    if error is not None:
        status = "failed"
        message: str | None = f"{type(error).__name__}: {error}"
    else:
        message = _result_error(result)
    return SourceRebuildCost(
        source=source,
        wall_seconds=wall_seconds,
        process_cpu_seconds=process_cpu_seconds,
        s3_list_calls=meter.s3_list_calls,
        s3_get_calls=meter.s3_get_calls,
        s3_get_bytes=meter.s3_get_bytes,
        entity_count=len(entities),
        claim_count=_claim_count(result, len(entities)),
        index_bytes=_pickled_size(entities),
        ok=ok,
        status=status,
        error=message,
    )


class SourceCostLedger:
    """Thread-safe history of per-source rebuild costs."""

    def __init__(self, window_seconds: float = WINDOW_SECONDS) -> None:
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._history: dict[str, deque[tuple[float, SourceRebuildCost]]] = {}

    def record(self, cost: SourceRebuildCost, at: float | None = None) -> None:
        """Append a rebuild record and drop anything older than the window."""
        if not cost.source:
            return
        when = time.monotonic() if at is None else at
        with self._lock:
            history = self._history.setdefault(
                cost.source, deque[tuple[float, SourceRebuildCost]]()
            )
            history.append((when, cost))
            self._prune(history, when)

    def _prune(
        self, history: deque[tuple[float, SourceRebuildCost]], now: float
    ) -> None:
        cutoff = now - self.window_seconds
        while history and history[0][0] < cutoff:
            history.popleft()

    def latest(self, source: str) -> SourceRebuildCost | None:
        """The most recent rebuild of ``source``, if one was recorded."""
        with self._lock:
            history = self._history.get(source)
            return history[-1][1] if history else None

    def latest_all(self) -> dict[str, SourceRebuildCost]:
        """The most recent rebuild of every source seen in the window."""
        with self._lock:
            return {
                source: history[-1][1]
                for source, history in self._history.items()
                if history
            }

    def window_total(self, source: str, now: float | None = None) -> SourceCostSum | None:
        """The one-hour sum for ``source``, or None when it has no records."""
        when = time.monotonic() if now is None else now
        with self._lock:
            history = self._history.get(source)
            if not history:
                return None
            self._prune(history, when)
            if not history:
                return None
            costs = [cost for _, cost in history]
        return SourceCostSum(
            source=source,
            window_seconds=self.window_seconds,
            rebuilds=len(costs),
            failures=sum(1 for cost in costs if not cost.ok),
            wall_seconds=math.fsum(cost.wall_seconds for cost in costs),
            process_cpu_seconds=math.fsum(
                cost.process_cpu_seconds for cost in costs
            ),
            s3_list_calls=sum(cost.s3_list_calls for cost in costs),
            s3_get_calls=sum(cost.s3_get_calls for cost in costs),
            s3_get_bytes=sum(cost.s3_get_bytes for cost in costs),
            entity_count=sum(cost.entity_count for cost in costs),
            claim_count=sum(cost.claim_count for cost in costs),
            index_bytes=sum(cost.index_bytes for cost in costs),
        )

    def reset(self) -> None:
        """Forget every recorded rebuild. For tests, and for nothing else."""
        with self._lock:
            self._history.clear()


class CountingS3Client:
    """A transparent S3 client wrapper that notes LIST and GET calls."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def list_objects_v2(self, **kwargs: Any) -> Any:
        note_s3_list()
        return self._client.list_objects_v2(**kwargs)

    def get_object(self, **kwargs: Any) -> Any:
        response = self._client.get_object(**kwargs)
        length = 0
        if isinstance(response, dict):
            content_length = response.get("ContentLength", 0)
            if isinstance(content_length, int) and content_length > 0:
                length = content_length
        note_s3_get(length)
        return response


def instrument_s3_client(service: str, client: Any) -> Any:
    """Wrap S3 clients so their calls reach the active source meter."""
    if service != "s3" or isinstance(client, CountingS3Client):
        return client
    return CountingS3Client(client)


#: The process-wide ledger the rebuild path records into.
RECORDER: SourceCostLedger = SourceCostLedger()


def reset() -> None:
    """Forget every recorded rebuild. For tests, and for nothing else."""
    RECORDER.reset()
