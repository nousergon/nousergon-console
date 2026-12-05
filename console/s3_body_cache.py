"""Reuse an S3 object's body while its LIST entry says it has not changed.

WHY THIS EXISTS
---------------
The index rebuilds every ``refresh_seconds`` (180 s on the fleet), and every
rebuild re-downloaded every body under every listed prefix — ~228 GETs a pass,
~110k a day, for objects most of which change a few times a day. The adapters
that read bodies (``checks-envelope``, ``s3-records``) already LIST the prefix
first, and a LIST entry carries each key's ETag. An unchanged ETag means an
unchanged body, so the previous pass's bytes are the current bytes and the GET
buys nothing (`alpha-engine-config-I11792`).

THE THREE RULES THAT KEEP IT HONEST
-----------------------------------
- **Only a LIST can make a body reusable.** ``read`` serves cached bytes only
  when the most recent listing of that key carried the SAME tag the bytes were
  stored under. A key that was never listed is always fetched.
- **A key gone from the listing is gone from the cache.** ``observe_listing``
  drops every cached entry under the listed prefix that the listing no longer
  names, so a deleted object can never be rendered from memory (§5.5 — absence
  renders as itself).
- **Process memory only.** Nothing is persisted; a restart starts cold. The
  console renders, it never owns (CONTRIBUTING) — this is a transport saving,
  not a store.
- **Bounded in bytes.** The cache holds at most ``max_bytes`` of bodies and
  drops the least recently read first. Unbounded, it grew with every listed
  prefix until the service sat on its 300 MB systemd cap and stopped answering
  (2026-12-03/04). An evicted body is simply fetched again; a single body
  larger than the whole budget is never cached.

Raw bytes are cached, not decoded bodies: each caller decodes its own copy, so
no adapter can mutate what the next pass reads.
"""
from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from datetime import datetime

from . import platform_cost

#: (raw body bytes, the tag S3 returned with them — or None when it gave none)
Fetched = tuple[bytes, "str | None"]


def listing_tag(obj: Mapping[str, object]) -> str | None:
    """The change token for one ``list_objects_v2`` ``Contents`` entry.

    ETag when present (it changes with the content); otherwise LastModified
    plus Size, which changes on every rewrite. ``None`` means the entry says
    nothing usable, and the key is then always fetched.
    """
    etag = obj.get("ETag")
    if etag:
        return f"etag:{etag}"
    lm, size = obj.get("LastModified"), obj.get("Size")
    if lm is None or size is None:
        return None
    stamp = lm.isoformat() if isinstance(lm, datetime) else str(lm)
    return f"lm:{stamp}|{size}"


def response_tag(resp: Mapping[str, object]) -> str | None:
    """The same token, read off a ``get_object`` response.

    Stored with the bytes instead of the LISTED tag so that an object rewritten
    between the LIST and the GET is filed under its NEW tag — the next listing
    then matches it, rather than the new bytes masquerading as the old version.
    """
    etag = resp.get("ETag")
    if etag:
        return f"etag:{etag}"
    lm, size = resp.get("LastModified"), resp.get("ContentLength")
    if lm is None or size is None:
        return None
    stamp = lm.isoformat() if isinstance(lm, datetime) else str(lm)
    return f"lm:{stamp}|{size}"


#: Default byte budget for cached bodies. Was 24 MB; since s3_records reuses
#: an unchanged source's parsed result (console #375, #378), about 75% of
#: source reads never touch a body, so the cache mostly held bytes nobody
#: re-read while the service sat at its 300 MB MemoryHigh (readout
#: 2026-12-05 02:18Z: 25 MB cached, memory.events high 20,235 in 100 min).
DEFAULT_MAX_BYTES = 8 * 1024 * 1024


def _max_bytes_from_env() -> int:
    raw = os.environ.get("CONSOLE_BODY_CACHE_MAX_BYTES", "")
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_BYTES
    return value if value >= 0 else DEFAULT_MAX_BYTES


def _vm_rss_kb() -> int | None:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _heap_profile() -> dict[str, object]:
    """Where the process's memory sits: glibc's in-use versus free heap, the
    Python allocator's live blocks, and the gc-tracked object types holding
    the most (shallow) bytes. Cheap enough for a five-minute cadence; it
    exists to name what fills the console past its cap (I15010)."""
    import ctypes
    import gc
    import sys

    out: dict[str, object] = {"py_blocks": sys.getallocatedblocks()}
    try:
        class _MallInfo2(ctypes.Structure):
            _fields_ = [(n, ctypes.c_size_t) for n in (
                "arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks",
                "fsmblks", "uordblks", "fordblks", "keepcost")]
        libc = ctypes.CDLL("libc.so.6")
        libc.mallinfo2.restype = _MallInfo2
        info = libc.mallinfo2()
        out["malloc"] = {"heap": info.arena, "mmap": info.hblkhd,
                         "in_use": info.uordblks, "free": info.fordblks}
    except (OSError, AttributeError):
        pass
    counts: dict[str, list[int]] = {}
    for obj in gc.get_objects():
        row = counts.setdefault(type(obj).__name__, [0, 0])
        row[0] += 1
        row[1] += sys.getsizeof(obj, 0)
    top = sorted(counts.items(), key=lambda kv: kv[1][1], reverse=True)[:12]
    out["gc_types"] = [[name, n, size] for name, (n, size) in top]
    return out


class ListedBodyCache:
    """Bodies keyed by (bucket, key), valid only against the latest listing."""

    def __init__(self, max_bytes: int | None = None) -> None:
        self._lock = threading.Lock()
        self._listed: dict[tuple[str, str], str | None] = {}
        self._bodies: OrderedDict[tuple[str, str], tuple[str, bytes]] = OrderedDict()
        self._bytes = 0
        self.max_bytes = _max_bytes_from_env() if max_bytes is None else max_bytes
        #: keys per listed (bucket, prefix): what each source makes the index read
        self._prefix_keys: dict[tuple[str, str], int] = {}
        self._summary_written = float("-inf")
        #: Other in-process readouts written into the same summary file
        #: (e.g. s3_records' result reuse hit rate).
        self.extra_summary: dict[str, Callable[[], object]] = {}

    def summary(self) -> dict[str, object]:
        """Keys and cached bytes per listed prefix, largest first.

        Written beside the process (see ``maybe_write_summary``) so a deploy can
        print which sources the index reads most before it restarts the
        service (alpha-engine-config-I15010).
        """
        with self._lock:
            rows: list[dict[str, str | int]] = []
            for (bucket, prefix), keys in self._prefix_keys.items():
                cached = sum(len(v[1]) for (b, k), v in self._bodies.items()
                             if b == bucket and k.startswith(prefix))
                rows.append({"bucket": bucket, "prefix": prefix, "keys": keys,
                             "cached_bytes": cached})
            total = self._bytes
        rows.sort(key=lambda r: (int(r["keys"]), int(r["cached_bytes"])), reverse=True)
        return {"cached_bytes": total, "max_bytes": self.max_bytes,
                "listed_keys": sum(int(r["keys"]) for r in rows), "prefixes": rows}

    def maybe_write_summary(self, every_seconds: float = 300.0) -> None:
        """Write ``summary()`` to $CACHE_DIRECTORY at most every few minutes."""
        directory = os.environ.get("CACHE_DIRECTORY")
        now = time.monotonic()
        if not directory or now - self._summary_written < every_seconds:
            return
        self._summary_written = now
        try:
            body = self.summary()
            body["written_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            body["vm_rss_kb"] = _vm_rss_kb()
            body["heap"] = _heap_profile()
            for name, read in list(self.extra_summary.items()):
                body[name] = read()
            path = os.path.join(directory, "body-cache-summary.json")
            tmp = path + ".tmp"
            from .render.json import dumps  # lazy: render imports adapters
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(dumps(body))
            os.replace(tmp, path)
        except OSError:
            pass

    @property
    def cached_bytes(self) -> int:
        """Total size of the bodies held now."""
        return self._bytes

    def _drop_body(self, bk: tuple[str, str]) -> None:
        old = self._bodies.pop(bk, None)
        if old is not None:
            self._bytes -= len(old[1])

    def _store_body(self, bk: tuple[str, str], tag: str, raw: bytes) -> None:
        self._drop_body(bk)
        if len(raw) > self.max_bytes:
            return
        self._bodies[bk] = (tag, raw)
        self._bytes += len(raw)
        while self._bytes > self.max_bytes and self._bodies:
            _, (_, evicted) = self._bodies.popitem(last=False)
            self._bytes -= len(evicted)

    def observe_listing(self, bucket: str, prefix: str,
                        tags: dict[str, str | None]) -> None:
        """Record one COMPLETE listing of ``prefix``; forget what it omits."""
        platform_cost.note_list_call()
        with self._lock:
            for bk in [bk for bk in self._listed
                       if bk[0] == bucket and bk[1].startswith(prefix)
                       and bk[1] not in tags]:
                del self._listed[bk]
            for bk in [bk for bk in self._bodies
                       if bk[0] == bucket and bk[1].startswith(prefix)
                       and bk[1] not in tags]:
                self._drop_body(bk)
            for key, tag in tags.items():
                self._listed[(bucket, key)] = tag
            self._prefix_keys[(bucket, prefix)] = len(tags)
        self.maybe_write_summary()

    def read(self, bucket: str, key: str, fetch: Callable[[], Fetched]) -> bytes:
        """Cached bytes when the latest listed tag matches them, else ``fetch()``."""
        bk = (bucket, key)
        with self._lock:
            listed = self._listed.get(bk)
            hit = self._bodies.get(bk)
            if hit is not None:
                self._bodies.move_to_end(bk)
        if listed is not None and hit is not None and hit[0] == listed:
            return hit[1]
        platform_cost.note_get_call()
        raw, tag = fetch()
        platform_cost.note_get_bytes(len(raw))
        with self._lock:
            if tag is not None and bk in self._listed:
                self._store_body(bk, tag, raw)
            else:
                self._drop_body(bk)
        return raw

    def clear(self) -> None:
        """Drop everything. For tests."""
        with self._lock:
            self._listed.clear()
            self._bodies.clear()
            self._bytes = 0
            self._prefix_keys.clear()


#: One per process — shared by every body-reading adapter, keyed by bucket.
BODY_CACHE = ListedBodyCache()
