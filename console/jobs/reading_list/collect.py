"""Live sources for the reading list: Hugging Face Daily Papers, Hacker News, RSS/Atom.

Ported from the weekly job's collectors, behaviour unchanged, so the picks made
from what this returns match the old job's. Pure: no write, no model call; the
network is one injectable ``fetch`` (``http_get`` by default).

Every source fails soft and is reported. A source that raises, answers in a
shape this code does not read, or answers with nothing at all for the whole
window is ``ok: False`` with the reason; a quiet week is never a silent success.

Feeds are parsed with the standard library's ElementTree (expat never resolves
external entities; the feeds are a declared list). ``feedparser``, the usual
Python feed library, was considered and not used: it would be a new dependency
for the same ~50 lines, and its normalised entries drop the YouTube
``media:statistics`` view count this list scores videos by.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import html
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET  # noqa: S405 -- curated feeds only, see parse_feed
from collections.abc import Callable, Mapping
from typing import Any, cast

from nousergon_lib import github_http

#: One source, item or status record: parsed YAML or JSON, so genuinely untyped.
Record = dict[str, Any]  # pyright: ignore[reportExplicitAny] -- parsed YAML/JSON
Fetch = Callable[[str], bytes]

USER_AGENT = "nousergon-reading-list/1.0 (+https://github.com/nousergon)"
HN_API = "https://hn.algolia.com/api/v1/search"
HF_API = "https://huggingface.co/api/daily_papers"
MAX_BODY_BYTES = 4_000_000

_LOG = logging.getLogger(__name__)


class SourceError(RuntimeError):
    """A source answered, but not with something this code can read as items."""


def http_get(url: str) -> bytes:
    """GET over https with the lib's transient retry; at most ``MAX_BODY_BYTES``."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})  # noqa: S310 -- safe_urlopen enforces https
    with github_http.safe_urlopen(req, timeout=20) as resp:
        return resp.read(MAX_BODY_BYTES)


def get_json(fetch: Fetch, url: str) -> Any:  # pyright: ignore[reportExplicitAny] -- raw JSON
    return json.loads(fetch(url).decode("utf-8"))


# ── Normalisation ───────────────────────────────────────────────────────────

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
_ARXIV = re.compile(r"arxiv\.org/(?:abs|pdf)/(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
_YOUTUBE = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|live/)|youtu\.be/)([\w-]{11})", re.I)


def clean_text(raw: str | None, limit: int = 320) -> str:
    text = _WS.sub(" ", html.unescape(_TAG.sub(" ", raw or ""))).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:.")
    return cut + "…"


def normalize_url(url: str) -> str:
    """One spelling per document, so a post found twice is one item."""
    m = _ARXIV.search(url)
    if m:
        return f"https://arxiv.org/abs/{m.group(1)}"
    m = _YOUTUBE.search(url)
    if m:  # youtu.be, embeds, timestamps and playlist params are one video
        return f"https://youtube.com/watch?v={m.group(1)}"
    p = urllib.parse.urlsplit(url.strip())
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
             if not k.lower().startswith(("utm_", "ref", "source"))]
    path = p.path.rstrip("/") or "/"
    host = p.netloc.lower().removeprefix("www.")
    return urllib.parse.urlunsplit(("https", host, path, urllib.parse.urlencode(query), ""))


def domain_of(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")


def parse_date(raw: str | None) -> dt.date | None:
    if not raw:
        return None
    raw = raw.strip()
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return email.utils.parsedate_to_datetime(raw).date()
    except (TypeError, ValueError):
        pass
    m = re.match(r"(\d{4}-\d{2}-\d{2})", raw)
    return dt.date.fromisoformat(m.group(1)) if m else None


# ── Feeds ───────────────────────────────────────────────────────────────────


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(el: ET.Element, *names: str) -> str | None:
    for child in el:
        if _local(child.tag) in names and (child.text or "").strip():
            return child.text
    return None


def _atom_link(el: ET.Element) -> str | None:
    fallback = None
    for child in el:
        if _local(child.tag) == "link":
            href = child.get("href")
            if href and child.get("rel", "alternate") == "alternate":
                return href
            fallback = fallback or href or (child.text or "").strip() or None
    return fallback


def _desc_text(el: ET.Element, *names: str) -> str | None:
    """A direct child's text, else the first descendant's: YouTube's Atom
    nests the description in ``media:group``."""
    direct = _child_text(el, *names)
    if direct:
        return direct
    for d in el.iter():
        if d is not el and _local(d.tag) in names and (d.text or "").strip():
            return d.text
    return None


def _views(el: ET.Element) -> int:
    """YouTube's ``media:statistics views``; 0 when the feed has none."""
    for d in el.iter():
        if _local(d.tag) == "statistics" and (d.get("views") or "").isdigit():
            return int(d.get("views") or 0)
    return 0


def parse_feed(body: bytes) -> list[Record]:
    """RSS 2.0 or Atom entries as {title, url, published, summary, authors, views}.

    ElementTree (expat) never resolves external entities; the feeds are a
    curated, declared list.
    """
    root = ET.fromstring(body)  # noqa: S314
    out: list[Record] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        url = _atom_link(el)
        title = _child_text(el, "title")
        if not url or not title:
            continue
        out.append({
            "title": clean_text(title, 200),
            "url": url.strip(),
            "published": parse_date(_child_text(el, "pubDate", "published", "updated", "date")),
            "summary": clean_text(_desc_text(el, "description", "summary", "content", "encoded")),
            "authors": clean_text(_child_text(el, "creator", "author") or _desc_text(el, "name"), 120),
            "views": _views(el),
        })
    return out


# ── Collectors: each returns (items, rows the source answered with) ─────────

Collected = tuple[list[Record], int]


def collect_feed(src: Record, fetch: Fetch, since: dt.date) -> Collected:
    entries = parse_feed(fetch(src["url"]))
    items: list[Record] = []
    for e in entries:
        if e["published"] is None or e["published"] < since:
            continue
        if "/shorts/" in e["url"]:  # a sub-minute clip is not a thing to study
            continue
        views = e.pop("views", 0)
        items.append({**e, "kind": src.get("kind", "post"), "signals": {"yt_views": views} if views else {}})
    return items, len(entries)


def collect_hf_daily_papers(src: Record, fetch: Fetch, since: dt.date, until: dt.date) -> Collected:
    by_id: dict[str, Record] = {}
    rows_seen = 0
    day = since
    while day <= until:
        rows = get_json(fetch, f"{HF_API}?date={day.isoformat()}")
        if not isinstance(rows, list):
            raise SourceError(f"daily_papers for {day} answered {type(rows).__name__}, not a list")
        for row in cast(list[Record], rows):
            rows_seen += 1
            paper: Record = row.get("paper") or {}
            pid = paper.get("id")
            if not pid:
                continue
            upvotes = int(paper.get("upvotes") or 0)
            authors = cast(list[Record], paper.get("authors") or [])
            prev = by_id.get(pid)
            if prev and prev["signals"]["hf_upvotes"] >= upvotes:
                continue
            by_id[pid] = {
                "title": clean_text(paper.get("title") or row.get("title"), 200),
                "url": f"https://arxiv.org/abs/{pid}",
                "published": parse_date(paper.get("publishedAt") or row.get("publishedAt")) or day,
                "summary": clean_text(paper.get("summary")),
                "authors": clean_text(", ".join(str(a.get("name", "")) for a in authors[:4]), 120),
                "kind": "paper",
                "signals": {"hf_upvotes": upvotes},
            }
        day += dt.timedelta(days=1)
    ranked = sorted((p for p in by_id.values() if p["signals"]["hf_upvotes"] >= src.get("min_upvotes", 0)),
                    key=lambda p: (-p["signals"]["hf_upvotes"], p["url"]))
    return ranked[: src.get("max_items", 15)], rows_seen


def _hn_hits(fetch: Fetch, params: str) -> list[Record]:
    body = get_json(fetch, f"{HN_API}?{params}")
    hits = cast(Record, body).get("hits") if isinstance(body, dict) else None
    if not isinstance(hits, list):
        raise SourceError("Hacker News search answered without a hits list")
    return cast(list[Record], hits)


def collect_hn_search(src: Record, fetch: Fetch, since: dt.date, until: dt.date) -> Collected:
    ts = int(dt.datetime.combine(since, dt.time(), tzinfo=dt.UTC).timestamp())
    end = int(dt.datetime.combine(until + dt.timedelta(days=1), dt.time(), tzinfo=dt.UTC).timestamp())
    min_points = int(src.get("min_points", 250))
    domains = [d.lower() for d in src.get("domains", [])]  # e.g. video hosts only, for the watch list
    by_url: dict[str, Record] = {}
    rows_seen = 0
    for q in src.get("queries", []):
        params = urllib.parse.urlencode({
            "query": q, "tags": "story", "hitsPerPage": 30,
            "numericFilters": f"created_at_i>{ts},created_at_i<{end},points>={min_points}",
        })
        for hit in _hn_hits(fetch, params):
            rows_seen += 1
            url = cast(str, hit.get("url") or f"https://news.ycombinator.com/item?id={hit.get('objectID')}")
            host = domain_of(url)
            if domains and not any(host == d or host.endswith("." + d) for d in domains):
                continue
            key = normalize_url(url)
            points = int(hit.get("points") or 0)
            if key in by_url and by_url[key]["signals"]["hn_points"] >= points:
                continue
            by_url[key] = {
                "title": clean_text(hit.get("title"), 200),
                "url": url,
                "published": parse_date(hit.get("created_at")),
                "summary": "",
                "authors": clean_text(hit.get("author"), 60),
                "kind": src.get("kind", "post"),
                "signals": {"hn_points": points, "hn_url": f"https://news.ycombinator.com/item?id={hit.get('objectID')}"},
                "source_key": f"hn:{host}",
                "source_name": f"{host} (via Hacker News)",
            }
    ranked = sorted(by_url.values(), key=lambda i: (-i["signals"]["hn_points"], i["url"]))
    return ranked[: src.get("max_items", 12)], rows_seen


def hn_points_for(url: str, fetch: Fetch) -> tuple[int, str | None]:
    params = urllib.parse.urlencode({"query": url, "restrictSearchableAttributes": "url",
                                     "tags": "story", "hitsPerPage": 5})
    best, link = 0, None
    for hit in _hn_hits(fetch, params):
        if normalize_url(hit.get("url") or "") != normalize_url(url):
            continue
        if int(hit.get("points") or 0) > best:
            best = int(hit["points"])
            link = f"https://news.ycombinator.com/item?id={hit.get('objectID')}"
    return best, link


def weekly_windows(since: dt.date, until: dt.date) -> list[tuple[dt.date, dt.date]]:
    """``since..until`` cut into 7-day windows, newest last. A source's
    ``max_items`` cap is per week, so a long backfill keeps each week's best
    instead of only the all-time top few."""
    out: list[tuple[dt.date, dt.date]] = []
    start = since
    while start <= until:
        end = min(start + dt.timedelta(days=6), until)
        out.append((start, end))
        start = end + dt.timedelta(days=1)
    return out


#: One windowed source's collector: (source, fetch, window start, window end).
Collector = Callable[[Record, Fetch, dt.date, dt.date], Collected]


def _per_week(collect: Collector, src: Record, fetch: Fetch, since: dt.date, until: dt.date) -> Collected:
    got: dict[str, Record] = {}
    rows = 0
    for a, b in weekly_windows(since, until):
        items, seen = collect(src, fetch, a, b)
        rows += seen
        for it in items:
            got.setdefault(normalize_url(it["url"]), it)
    return list(got.values()), rows


def _collect_one(src: Record, fetch: Fetch, since: dt.date, until: dt.date) -> Collected:
    kind = src["type"]
    if kind == "hf_daily_papers":
        return _per_week(collect_hf_daily_papers, src, fetch, since, until)
    if kind == "hn_search":
        return _per_week(collect_hn_search, src, fetch, since, until)
    if kind == "feed":
        return collect_feed(src, fetch, since)
    raise ValueError(f"unknown source type {kind!r}")


def failure_reason(exc: Exception) -> str:
    """Why a source failed, in words this code chose: the exception type, the
    HTTP status, or a ``SourceError``'s own message; never a raw exception text."""
    if isinstance(exc, SourceError):
        return f"SourceError: {exc}"
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTPError: status {exc.code}"
    return type(exc).__name__


def collect_all(cfg: Record, fetch: Fetch, since: dt.date, until: dt.date,
                since_by_source: Mapping[str, dt.date] | None = None) -> tuple[list[Record], list[Record]]:
    """Every live source, each fail-soft. Returns (items, per-source status).

    ``since_by_source`` reaches a source further back than ``since``: the day after
    its last good run, so a week it failed is collected on its next good run.
    A status row is ``{source, name, ok, items, error, lookup_errors, since}``.
    """
    items: list[Record] = []
    status: list[Record] = []
    hn_cap = int(cfg.get("hn_lookup_cap", 40))
    hn_lookups = 0
    for src in cfg.get("sources", []):
        sid, name = src["id"], src.get("name", src["id"])
        start = min(since, (since_by_source or {}).get(sid, since))
        try:
            got, rows = _collect_one(src, fetch, start, until)
            if rows == 0:
                raise SourceError(f"answered with no entries for {start}..{until}")
        except Exception as exc:  # noqa: BLE001 -- one dead feed never blocks the week
            error = failure_reason(exc)
            _LOG.warning("reading_list collect source=%s outcome=failed error=%s", sid, error)
            status.append({"source": sid, "name": name, "ok": False, "items": 0, "error": error,
                           "lookup_errors": 0, "since": start.isoformat()})
            continue
        lookup_errors = 0
        for it in got:
            it.setdefault("source", sid)
            it.setdefault("source_key", sid)
            it.setdefault("source_name", name)
            it["source_weight"] = float(src.get("weight", 0.5))
            if src["type"] == "feed" and hn_lookups < hn_cap:
                hn_lookups += 1
                try:
                    pts, link = hn_points_for(it["url"], fetch)
                except Exception:  # noqa: BLE001 -- popularity is optional; the item stays, the miss is counted
                    lookup_errors += 1
                    continue
                if pts:
                    it["signals"]["hn_points"] = pts
                    it["signals"]["hn_url"] = link
        items.extend(got)
        _LOG.info("reading_list collect source=%s outcome=ok items=%d rows=%d lookup_errors=%d",
                  sid, len(got), rows, lookup_errors)
        status.append({"source": sid, "name": name, "ok": True, "items": len(got), "error": "",
                       "lookup_errors": lookup_errors, "since": start.isoformat()})
    return items, status
