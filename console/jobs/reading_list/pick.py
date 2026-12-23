"""The reading list's backlog and its weekly five: merge, expire, score, select, explain.

Ported from the weekly job, behaviour unchanged (a parity test holds it to the
old job's picks). Deterministic: no model call.

``score = w.source*source_prior + w.signal*popularity + w.topic*interest +
w.freshness*recency``, topic interest scaled by the best role tier listing the
topic. Selection is greedy by score under the list's ``selection`` caps: papers,
one per source, build (evergreen) slots, one long item (``cooldown_kind``) per
cooldown. What is ticked done on the console leaves the pool; an unticked past
pick competes again. When the ticks cannot be read (``done is None``) no past
pick returns, because re-proposing something already read is the worse error.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
import urllib.parse
from typing import cast

from .collect import Record, normalize_url, parse_date


#: Items from the ended ``focus:`` block: kept while a published week names
#: them, never in the pool, the backlog, expiry or the long-item cooldown.
RETIRED_SOURCE = "focus"


def item_id(url: str) -> str:
    return hashlib.sha1(normalize_url(url).encode()).hexdigest()[:12]  # noqa: S324 -- an id, not security


def strip_tracking(url: str) -> str:
    """The URL as linked: same document, without utm_/ref tracking params."""
    p = urllib.parse.urlsplit(url.strip())
    query = [(k, v) for k, v in urllib.parse.parse_qsl(p.query)
             if not k.lower().startswith(("utm_", "ref", "source"))]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(query), p.fragment))


def picked_weeks(it: Record) -> list[str]:
    """Every week the item was proposed, oldest first (older state carries only ``picked_week``)."""
    weeks: list[object] = list(it.get("picked_weeks") or ([it["picked_week"]] if it.get("picked_week") else []))
    return [str(w) for w in weeks]


def week_of(today: dt.date) -> dt.date:
    """The Sunday on or before ``today``: the week's name."""
    return today - dt.timedelta(days=(today.weekday() - 6) % 7)


def backfill_days(cfg: Record) -> int:
    sel: Record = cfg["selection"]
    return int(sel.get("backfill_days", sel.get("first_run_lookback_days", 30)))


def lookback_days(cfg: Record, state: Record) -> int:
    """The first run (and any deepening) reaches back ``backfill_days``; later runs one week."""
    backfill = backfill_days(cfg)
    return backfill if int(state.get("backfilled_days", 0)) < backfill else 7


# ── Backlog ─────────────────────────────────────────────────────────────────


def merge_live(state: Record, live: list[Record], week: str) -> int:
    """Upsert live items into the backlog. Returns how many are new."""
    items: Record = state["items"]
    new = 0
    for it in live:
        iid = item_id(it["url"])
        published = it["published"].isoformat() if isinstance(it["published"], dt.date) else it["published"]
        if iid in items:
            cur: Record = items[iid]
            for k, v in cast(Record, it["signals"]).items():
                if isinstance(v, int):
                    cur["signals"][k] = max(int(cur["signals"].get(k) or 0), v)
                elif v:
                    cur["signals"].setdefault(k, v)
            # A curated feed names the item better than an HN domain does.
            if cur.get("source_key", "").startswith("hn:") and not it.get("source_key", "").startswith("hn:"):
                for k in ("source", "source_key", "source_name", "source_weight", "summary", "authors"):
                    if it.get(k):
                        cur[k] = it[k]
            if not cur.get("summary") and it.get("summary"):
                cur["summary"] = it["summary"]
            continue
        new += 1
        items[iid] = {
            "id": iid, "url": strip_tracking(it["url"]), "title": it["title"], "kind": it["kind"],
            "source": it["source"], "source_key": it["source_key"], "source_name": it["source_name"],
            "source_weight": it["source_weight"], "authors": it.get("authors") or "",
            "published": published, "summary": it.get("summary") or "",
            "signals": dict(it["signals"]), "evergreen": False,
            "first_seen": week, "picked_week": None, "weeks_in_backlog": 0,
        }
    return new


def sync_evergreen(state: Record, cfg: Record, week: str) -> None:
    """The config is the evergreen pool's source of truth; picked ones are kept."""
    items: Record = state["items"]
    declared: set[str] = set()
    for e in cfg.get("evergreen", []):
        iid = item_id(e["url"])
        declared.add(iid)
        cur: Record = items.get(iid, {})
        items[iid] = {
            **cur,  # keeps what the job wrote: picked_weeks, note, why, scores
            "id": iid, "url": e["url"], "title": e["title"], "kind": e.get("kind", "book"),
            "source": "evergreen", "source_key": "evergreen", "source_name": "Evergreen pool",
            "source_weight": 1.0, "authors": e.get("authors", ""), "published": None,
            "summary": e.get("summary", ""), "signals": {"priority": float(e.get("priority", 0.5))},
            "topics_declared": list(e.get("topics", [])), "evergreen": True,
            "first_seen": cur.get("first_seen", week), "picked_week": cur.get("picked_week"),
            "weeks_in_backlog": cur.get("weeks_in_backlog", 0),
        }
    for iid, it in list(items.items()):
        if it.get("evergreen") and iid not in declared and not it.get("picked_week"):
            del items[iid]


def retire_focus(state: Record) -> None:
    """What the old job did once its ``focus:`` block was removed: an unpicked
    focus item leaves, and every item loses its ``focus`` flag."""
    items: Record = state["items"]
    for iid, it in list(items.items()):
        if it.get("source_key") == RETIRED_SOURCE and not it.get("picked_week"):
            del items[iid]
        else:
            it.pop("focus", None)


def expire(state: Record, cfg: Record, week_end: dt.date) -> int:
    days = int(cfg["selection"].get("live_expiry_days", 180))
    items: Record = state["items"]
    gone = 0
    for iid, it in list(items.items()):
        if it.get("evergreen") or it.get("picked_week") or it.get("source_key") == RETIRED_SOURCE:
            continue
        seen = parse_date(it.get("published")) or parse_date(it.get("first_seen")) or week_end
        if (week_end - seen).days > days:
            del items[iid]
            gone += 1
    return gone


# ── Scoring ─────────────────────────────────────────────────────────────────

Topics = dict[str, tuple[float, re.Pattern[str]]]


def compile_topics(cfg: Record) -> Topics:
    out: Topics = {}
    for name, t in cast(Record, cfg.get("topics") or {}).items():
        alts = "|".join(re.escape(str(k).lower()) for k in t.get("keywords", []))
        out[name] = (float(t.get("weight", 0.5)), re.compile(rf"(?<![a-z0-9])(?:{alts})(?![a-z0-9])"))
    return out


def _tiers(cfg: Record) -> list[Record]:
    return cast(Record, cfg.get("roles") or {}).get("tiers", [])


def tier_weights(cfg: Record) -> dict[str, float]:
    """{topic: best tier weight among the roles listing it}."""
    out: dict[str, float] = {}
    for tier in _tiers(cfg):
        w = float(tier.get("weight", 1.0))
        for role in tier.get("roles", []):
            for t in role.get("topics", []):
                out[t] = max(out.get(t, 0.0), w)
    return out


def roles_for(topic_names: list[str], cfg: Record) -> list[str]:
    """The roles an item builds toward, primary tier first, in declared order."""
    out: list[str] = []
    for tier in _tiers(cfg):
        for role in tier.get("roles", []):
            if set(role.get("topics", [])) & set(topic_names) and role["name"] not in out:
                out.append(role["name"])
    return out


def topics_of(item: Record, topics: Topics) -> list[str]:
    if item.get("topics_declared"):
        return [t for t in item["topics_declared"] if t in topics]
    text = f"{item.get('title', '')} {item.get('summary', '')}".lower()
    return [name for name, (_, rx) in topics.items() if rx.search(text)]


def popularity(item: Record) -> float:
    s: Record = item.get("signals") or {}
    if item.get("evergreen"):
        return float(s.get("priority", 0.5))
    vals: list[float] = []
    if s.get("hf_upvotes"):
        vals.append(math.log1p(s["hf_upvotes"]) / math.log1p(150))
    if s.get("hn_points"):
        vals.append(math.log1p(s["hn_points"]) / math.log1p(600))
    views = int(s.get("yt_views") or 0)
    if views:
        vals.append(math.log1p(views) / math.log1p(500_000))
    return min(1.0, max(vals, default=0.0))


def score_item(item: Record, cfg: Record, topics: Topics, week_end: dt.date) -> None:
    """Set ``last_score``, ``score_parts``, ``topics`` and ``roles`` on the item."""
    sel: Record = cfg["selection"]
    names = topics_of(item, topics)
    tier_w = tier_weights(cfg)
    unlisted = float(cast(Record, cfg.get("roles") or {}).get("unlisted_factor", 1.0 if not tier_w else 0.5))
    weights = sorted((topics[n][0] * tier_w.get(n, unlisted) for n in names), reverse=True)
    topic = min(1.0, weights[0] + 0.1 * (len(weights) - 1)) if weights else 0.0
    if item.get("evergreen"):
        fresh = float(sel.get("evergreen_freshness", 0.5))
    else:
        seen = parse_date(item.get("published")) or parse_date(item.get("first_seen")) or week_end
        fresh = 0.5 ** (max(0, (week_end - seen).days) / float(sel.get("freshness_half_life_days", 42)))
    parts = {"source": round(float(item.get("source_weight", 0.5)), 3), "signal": round(popularity(item), 3),
             "topic": round(topic, 3), "freshness": round(fresh, 3)}
    item["last_score"] = round(sum(float(sel["weights"][k]) * v for k, v in parts.items()), 4)
    item["score_parts"], item["topics"], item["roles"] = parts, names, roles_for(names, cfg)


# ── Selection ───────────────────────────────────────────────────────────────


def _long_recent(state: Record, week_end: dt.date, cooldown_weeks: int, kind: str) -> bool:
    """A long item (a book; a course, on the watch list) was first picked within the cooldown."""
    for it in cast(Record, state["items"]).values():
        if it.get("source_key") == RETIRED_SOURCE:
            continue
        weeks = picked_weeks(it)
        pw = parse_date(weeks[0]) if weeks else None
        if it.get("kind") == kind and pw and (week_end - pw).days < 7 * cooldown_weeks:
            return True
    return False


def is_done(it: Record, done: set[str] | None) -> bool:
    """Out of the pool for good: ticked; or, with the ticks unreadable, any past pick."""
    return it["id"] in done if done is not None else bool(it.get("picked_week"))


def select(state: Record, cfg: Record, week: str, week_end: dt.date, done: set[str] | None) -> list[Record]:
    sel: Record = cfg["selection"]
    topics = compile_topics(cfg)
    n = int(sel.get("picks_per_week", 5))
    long_kind = str(sel.get("cooldown_kind", "book"))
    long_blocked = _long_recent(state, week_end, int(sel.get("book_cooldown_weeks", 4)), long_kind)
    cands: list[Record] = []
    for it in cast(Record, state["items"]).values():
        if (is_done(it, done) or it.get("source_key") == RETIRED_SOURCE
                or (it.get("kind") == long_kind and long_blocked)):
            continue
        score_item(it, cfg, topics, week_end)
        cands.append(it)
    cands.sort(key=lambda i: (-i["last_score"], i["id"]))

    picks: list[Record] = []
    counts: dict[str, int] = {}
    sources: set[str] = set()
    caps: Record = sel.get("max_per_kind") or {}  # e.g. podcast episodes on the watch list

    def fits(it: Record, per_source: bool = True) -> bool:
        kind = str(it["kind"])
        cap = caps.get(kind)
        return not (
            any(p["id"] == it["id"] for p in picks)
            or (it.get("evergreen") and sum(1 for p in picks if p.get("evergreen")) >= int(sel.get("max_build", 2)))
            or (kind == "paper" and counts.get("paper", 0) >= int(sel.get("max_papers", 2)))
            or (cap is not None and counts.get(kind, 0) >= int(str(cap)))
            or (kind == long_kind and counts.get(long_kind, 0) >= 1)
            or (per_source and it["source_key"] in sources))

    def take(it: Record) -> None:
        picks.append(it)
        it["slot"] = "build" if it.get("evergreen") else "current"
        counts[it["kind"]] = counts.get(it["kind"], 0) + 1
        sources.add(it["source_key"])

    build = int(sel.get("build_slots", 1))
    for it in cands:
        if sum(1 for p in picks if p["slot"] == "build") >= build:
            break
        if it.get("evergreen") and fits(it):
            take(it)
    for per_source in (True, False):  # a thin week relaxes source diversity only
        for it in cands:
            if len(picks) >= n:
                break
            if fits(it, per_source):
                take(it)

    picks.sort(key=lambda i: (-i["last_score"], i["id"]))
    picked = {p["id"] for p in picks}
    for it in cands:
        if it["id"] not in picked:
            it["weeks_in_backlog"] = int(it.get("weeks_in_backlog", 0)) + 1
    for it in picks:
        weeks = picked_weeks(it)
        if week not in weeks:
            weeks.append(week)
        it["picked_weeks"], it["picked_week"] = weeks, week
    return picks


def why_line(it: Record, week: str) -> str:
    """The deterministic reason a pick was made, shown under it."""
    earlier = [w for w in picked_weeks(it) if w != week]
    if earlier:
        bits = [f"Still unread (first picked week of {earlier[0]})"]
    elif it.get("evergreen"):
        bits = [f"Build your chops ({it['kind']})"]
    elif it.get("first_seen") == week:
        bits = ["New this week"]
    else:
        bits = [f"From the backlog (first seen week of {it['first_seen']})"]
    s: Record = it.get("signals") or {}
    if s.get("hf_upvotes"):
        bits.append(f"{s['hf_upvotes']} Hugging Face upvotes")
    if s.get("hn_points"):
        bits.append(f"{s['hn_points']} Hacker News points")
    if it.get("roles"):
        bits.append("for: " + ", ".join(it["roles"][:3]))
    if it.get("topics"):
        bits.append("topics: " + ", ".join(it["topics"]))
    bits.append(f"score {it['last_score']:.2f}")
    return " · ".join(bits)
