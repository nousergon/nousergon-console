"""In-process accounting for what the console costs to run.

Two kinds of numbers live here:

* one record per adapter source for the latest rebuild (wall time, CPU time,
  S3 LIST/GET calls, GET bytes and entities produced), and
* a bounded ring buffer of request samples used to report p50/p95 render
  milliseconds and response bytes for the last hour and the last day.

Everything is standard library only and the buffers are bounded, so a busy
console cannot grow this module without limit.
"""

from __future__ import annotations

import html
import json
import math
import os
import threading
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import cast

_HOUR_SECONDS = 60.0 * 60.0
_DAY_SECONDS = 24.0 * _HOUR_SECONDS
_MAX_REQUEST_SAMPLES = 8192
_CACHE_WRITE_SECONDS = 5.0 * 60.0
_CACHE_FILE = "platform-cost.json"


@dataclass(frozen=True, slots=True)
class SourceCost:
    """The cost of one adapter fetch in the latest rebuild."""

    source: str
    wall_seconds: float
    cpu_seconds: float
    list_calls: int
    get_calls: int
    get_bytes: int
    entities: int

    @property
    def cost(self) -> float:
        """Sort key: CPU and wall time weigh the same."""
        return self.wall_seconds + self.cpu_seconds

    def as_dict(self) -> dict[str, object]:
        row: dict[str, object] = {
            "source": self.source,
            "wall_seconds": round(self.wall_seconds, 6),
            "cpu_seconds": round(self.cpu_seconds, 6),
            "list_calls": self.list_calls,
            "get_calls": self.get_calls,
            "get_bytes": self.get_bytes,
            "entities": self.entities,
            "cost": round(self.cost, 6),
        }
        return row


@dataclass(frozen=True, slots=True)
class RouteCost:
    """Aggregated request cost for one route over one time window."""

    route: str
    requests: int
    p50_ms: float
    p95_ms: float
    bytes: int

    @property
    def cost(self) -> float:
        """Sort key: the tail latency is the render cost worth chasing."""
        return self.p95_ms

    def as_dict(self) -> dict[str, object]:
        row: dict[str, object] = {
            "route": self.route,
            "requests": self.requests,
            "p50_ms": round(self.p50_ms, 3),
            "p95_ms": round(self.p95_ms, 3),
            "bytes": self.bytes,
            "cost": round(self.cost, 3),
        }
        return row


@dataclass(frozen=True, slots=True)
class _RequestSample:
    at: float
    route: str
    milliseconds: float
    size: int


class _Counters:
    """Per-thread S3 counters for the adapter currently being fetched."""

    __slots__ = ("list_calls", "get_calls", "get_bytes")

    def __init__(self) -> None:
        self.list_calls = 0
        self.get_calls = 0
        self.get_bytes = 0

    def reset(self) -> None:
        self.list_calls = 0
        self.get_calls = 0
        self.get_bytes = 0


_source_lock = threading.Lock()
_sources: dict[str, SourceCost] = {}
_last_rebuild_seconds: float | None = None

_request_lock = threading.Lock()
_requests: deque[_RequestSample] = deque(maxlen=_MAX_REQUEST_SAMPLES)

_cache_lock = threading.Lock()
_last_cache_write = float("-inf")

_counters_var: ContextVar[_Counters | None] = ContextVar(
    "platform_cost_counters", default=None
)


def _counters() -> _Counters:
    counters = _counters_var.get()
    if counters is None:
        counters = _Counters()
        _counters_var.set(counters)
    return counters


def reset() -> None:
    """Forget recorded cost; used by tests and by a clean rebuild."""
    global _last_rebuild_seconds, _last_cache_write
    with _source_lock:
        _sources.clear()
    with _request_lock:
        _requests.clear()
    _counters_var.set(_Counters())
    _last_rebuild_seconds = None
    _last_cache_write = float("-inf")


def begin_rebuild() -> None:
    """Start a fresh per-source table for a rebuild."""
    global _last_rebuild_seconds
    with _source_lock:
        _sources.clear()
    _last_rebuild_seconds = None


def record_rebuild(seconds: float) -> None:
    global _last_rebuild_seconds
    _last_rebuild_seconds = float(seconds)


def begin_source(source: str) -> None:
    """Reset the S3 counters and attribute them to ``source`` on this thread."""
    counters = _counters()
    counters.reset()


def record_source(
    source: str,
    wall_seconds: float,
    cpu_seconds: float,
    entities: int,
    list_calls: int,
    get_calls: int,
    get_bytes: int,
) -> None:
    record = SourceCost(
        source=source,
        wall_seconds=float(wall_seconds),
        cpu_seconds=float(cpu_seconds),
        list_calls=int(list_calls),
        get_calls=int(get_calls),
        get_bytes=int(get_bytes),
        entities=int(entities),
    )
    with _source_lock:
        _sources[source] = record


def end_source(
    source: str,
    wall_seconds: float,
    cpu_seconds: float,
    entities: int,
) -> None:
    """Record the fetch that ::func:`begin_source` started."""
    counters = _counters()
    record_source(
        source,
        wall_seconds,
        cpu_seconds,
        entities,
        counters.list_calls,
        counters.get_calls,
        counters.get_bytes,
    )


def note_list_call() -> None:
    """Count one S3 LIST page for the current source."""
    _counters().list_calls += 1


def note_get_call() -> None:
    """Count one S3 GET for the current source."""
    _counters().get_calls += 1


def note_get_bytes(count: int) -> None:
    """Count body bytes returned by one S3 GET for the current source."""
    _counters().get_bytes += int(count)


def record_request(route: str, milliseconds: float, size: int) -> None:
    """Append one completed response to the bounded request ring buffer."""
    sample = _RequestSample(
        at=time.time(),
        route=route,
        milliseconds=float(milliseconds),
        size=int(size),
    )
    with _request_lock:
        _requests.append(sample)


def percentile(values: list[float], pct: float) -> float:
    """Linear-interpolated percentile, or 0.0 for an empty sample."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    fraction = rank - low
    return ordered[low] + (ordered[high] - ordered[low]) * fraction


def p50(values: list[float]) -> float:
    return percentile(values, 50.0)


def p95(values: list[float]) -> float:
    return percentile(values, 95.0)


def _route_costs(now: float, window_seconds: float) -> list[RouteCost]:
    with _request_lock:
        samples = list(_requests)
    grouped: dict[str, list[_RequestSample]] = {}
    for sample in samples:
        if now - sample.at <= window_seconds:
            grouped.setdefault(sample.route, []).append(sample)
    rows: list[RouteCost] = []
    for route, group in grouped.items():
        times = [sample.milliseconds for sample in group]
        rows.append(
            RouteCost(
                route=route,
                requests=len(group),
                p50_ms=p50(times),
                p95_ms=p95(times),
                bytes=sum(sample.size for sample in group),
            )
        )
    rows.sort(key=lambda row: (-row.cost, row.route))
    return rows


def sources_snapshot() -> list[dict[str, object]]:
    with _source_lock:
        records = list(_sources.values())
    records.sort(key=lambda record: (-record.cost, record.source))
    return [record.as_dict() for record in records]


def routes_snapshot(now: float | None = None) -> dict[str, list[dict[str, object]]]:
    current = time.time() if now is None else now
    return {
        "last_hour": [row.as_dict() for row in _route_costs(current, _HOUR_SECONDS)],
        "last_day": [row.as_dict() for row in _route_costs(current, _DAY_SECONDS)],
    }


def _status_bytes(field: str) -> int | None:
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith(field + ":"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except (OSError, ValueError):
        return None
    return None


def _read_int(path: str) -> int | None:
    try:
        with open(path, encoding="utf-8") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def _cgroup_memory_current() -> int | None:
    for path in (
        "/sys/fs/cgroup/memory.current",
        "/sys/fs/cgroup/memory/memory.usage_in_bytes",
    ):
        value = _read_int(path)
        if value is not None:
            return value
    return None


def _cgroup_high_events() -> int | None:
    events = "/sys/fs/cgroup/memory.events"
    try:
        with open(events, encoding="utf-8") as handle:
            for line in handle:
                name, _, value = line.partition(" ")
                if name == "high":
                    return int(value.strip())
    except (OSError, ValueError):
        pass
    # cgroup v1 has no ``high``; failcnt is the nearest equivalent counter.
    return _read_int("/sys/fs/cgroup/memory/memory.failcnt")


def process_snapshot() -> dict[str, object]:
    with _source_lock:
        last_rebuild = _last_rebuild_seconds
    result: dict[str, object] = {
        "vm_rss_bytes": _status_bytes("VmRSS"),
        "vm_swap_bytes": _status_bytes("VmSwap"),
        "cgroup_memory_current_bytes": _cgroup_memory_current(),
        "cgroup_memory_events_high": _cgroup_high_events(),
        "last_rebuild_seconds": (
            None if last_rebuild is None else round(last_rebuild, 6)
        ),
    }
    return result


def _write_cache(data: dict[str, object]) -> None:
    global _last_cache_write
    directory = os.environ.get("CACHE_DIRECTORY")
    if not directory:
        return
    now = time.monotonic()
    with _cache_lock:
        if now - _last_cache_write < _CACHE_WRITE_SECONDS:
            return
        _last_cache_write = now
        try:
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(directory, _CACHE_FILE)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, separators=(",", ":"))
            os.replace(tmp, path)
        except OSError:
            return


def payload(now: float | None = None) -> dict[str, object]:
    current = time.time() if now is None else now
    data: dict[str, object] = {
        "generated_at": datetime.fromtimestamp(
            current, tz=timezone.utc
        ).isoformat(),
        "sources": sources_snapshot(),
        "routes": routes_snapshot(current),
        "process": process_snapshot(),
    }
    _write_cache(data)
    return data


def json_dumps(data: dict[str, object] | None = None) -> str:
    return json.dumps(payload() if data is None else data, separators=(",", ":"))


def snapshot(now: float | None = None) -> dict[str, object]:
    """The document both representations serve; alias for :func:`payload`."""
    return payload(now)


def _format_seconds(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "n/a"
    return f"{float(value):.3f}s"


def _format_millis(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "n/a"
    return f"{float(value):.1f}ms"


def _format_bytes(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "n/a"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024.0 or unit == "GiB":
            return f"{size:.1f}{unit}" if unit != "B" else f"{int(size)}B"
        size /= 1024.0
    return f"{size:.1f}GiB"


def _format_count(value: object) -> str:
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(int(value))
    return "n/a"


def _table(headers: list[str], rows: list[list[str]], empty: str) -> str:
    parts = ["<table>", "<thead><tr>"]
    parts.extend(f"<th>{html.escape(header)}</th>" for header in headers)
    parts.append("</tr></thead><tbody>")
    if not rows:
        parts.append(
            f'<tr><td colspan="{len(headers)}">{html.escape(empty)}</td></tr>'
        )
    for row in rows:
        parts.append("<tr>")
        parts.extend(f"<td>{html.escape(cell)}</td>" for cell in row)
        parts.append("</tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


def render_page(data: dict[str, object] | None = None) -> str:
    """Render the platform-cost page; safe with no recorded data."""
    if data is None:
        data = payload()
    raw_sources = data.get("sources")
    sources: list[dict[str, object]]
    if isinstance(raw_sources, list):
        sources = cast("list[dict[str, object]]", raw_sources)
    else:
        sources = []
    raw_routes = data.get("routes")
    routes: dict[str, list[dict[str, object]]]
    if isinstance(raw_routes, dict):
        routes = cast("dict[str, list[dict[str, object]]]", raw_routes)
    else:
        routes = {}
    raw_process = data.get("process")
    process: dict[str, object]
    if isinstance(raw_process, dict):
        process = cast("dict[str, object]", raw_process)
    else:
        process = {}

    source_rows = [
        [
            str(row.get("source", "")),
            _format_seconds(row.get("wall_seconds")),
            _format_seconds(row.get("cpu_seconds")),
            _format_count(row.get("list_calls")),
            _format_count(row.get("get_calls")),
            _format_bytes(row.get("get_bytes")),
            _format_count(row.get("entities")),
            _format_seconds(row.get("cost")),
        ]
        for row in sources
    ]
    route_headers = ["Route", "Requests", "p50", "p95", "Response bytes", "Cost"]
    hour_rows = [
        [
            str(row.get("route", "")),
            _format_count(row.get("requests")),
            _format_millis(row.get("p50_ms")),
            _format_millis(row.get("p95_ms")),
            _format_bytes(row.get("bytes")),
            _format_millis(row.get("cost")),
        ]
        for row in routes.get("last_hour", [])
    ]
    day_rows = [
        [
            str(row.get("route", "")),
            _format_count(row.get("requests")),
            _format_millis(row.get("p50_ms")),
            _format_millis(row.get("p95_ms")),
            _format_bytes(row.get("bytes")),
            _format_millis(row.get("cost")),
        ]
        for row in routes.get("last_day", [])
    ]

    generated = html.escape(str(data.get("generated_at", "")))
    body = [
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">",
        "<title>Platform cost</title>",
        "<style>body{font:14px/1.4 system-ui,sans-serif;margin:2rem;}"
        "table{border-collapse:collapse;margin:0 0 1.5rem;}"
        "th,td{border:1px solid #ccc;padding:.25rem .5rem;text-align:left;}"
        "th{background:#f3f3f3;}</style></head><body>",
        "<h1>Platform cost</h1>",
        f"<p>Generated {generated}</p>",
        "<h2>Sources (latest rebuild)</h2>",
        _table(
            [
                "Source",
                "Wall",
                "CPU",
                "S3 LIST",
                "S3 GET",
                "GET bytes",
                "Entities",
                "Cost",
            ],
            source_rows,
            "No rebuild has run yet.",
        ),
        "<h2>Routes &mdash; last hour</h2>",
        _table(route_headers, hour_rows, "No requests recorded yet."),
        "<h2>Routes &mdash; last day</h2>",
        _table(route_headers, day_rows, "No requests recorded yet."),
        "<h2>Process</h2>",
        "<dl>",
        f"<dt>VmRSS</dt><dd>{_format_bytes(process.get('vm_rss_bytes'))}</dd>",
        f"<dt>VmSwap</dt><dd>{_format_bytes(process.get('vm_swap_bytes'))}</dd>",
        "<dt>cgroup memory.current</dt>"
        f"<dd>{_format_bytes(process.get('cgroup_memory_current_bytes'))}</dd>",
        "<dt>cgroup memory.events high</dt>"
        f"<dd>{_format_count(process.get('cgroup_memory_events_high'))}</dd>",
        "<dt>Last rebuild</dt>"
        f"<dd>{_format_seconds(process.get('last_rebuild_seconds'))}</dd>",
        "</dl></body></html>",
    ]
    return "".join(body)
