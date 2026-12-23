"""The reading list's published files: ``index.json`` (what the console's bases read) and the week's markdown.

Keys and shapes are the old job's, so the console bases that read them do not change.
"""

from __future__ import annotations

from typing import cast

from .collect import Record
from .pick import RETIRED_SOURCE, is_done, picked_weeks

SCHEMA_VERSION = 1
#: ``summary.notes``: this job writes no model notes; the deterministic ``why`` line is shown.
NOTES = "unavailable: notes are not written by this job"
#: A list's identity, overridden by its config's ``list:`` block.
LIST_DEFAULTS: dict[str, str] = {"name": "reading-list", "title": "Reading list", "console_url": "",
                                 "edit_url_base": "", "sources_file": ""}


def spec(cfg: Record) -> dict[str, str]:
    block: Record = cfg.get("list") or {}
    return {**LIST_DEFAULTS, **{str(k): str(v) for k, v in block.items()}}


def row(it: Record, week: str | None = None, rank: int | None = None) -> Record:
    s: Record = it.get("signals") or {}
    return {
        "id": it["id"], "week": week or it.get("picked_week"), "rank": rank,
        "title": it["title"], "url": it["url"], "kind": it["kind"],
        "source": it["source_name"], "authors": it.get("authors") or "",
        "published": it.get("published") or "", "first_seen": it.get("first_seen"),
        "summary": it.get("summary") or "", "why": it.get("why") or "", "note": it.get("note") or "",
        "score": it.get("last_score"), "topics": ", ".join(it.get("topics") or []),
        "roles": ", ".join(it.get("roles") or []),
        "hf_upvotes": s.get("hf_upvotes"), "hn_points": s.get("hn_points"),
        "discussion": s.get("hn_url") or "",
        "status": "picked" if it.get("picked_week") else "backlog",
        "picked_weeks": ", ".join(picked_weeks(it)),
        "evergreen": bool(it.get("evergreen")),
        "weeks_in_backlog": it.get("weeks_in_backlog", 0),
    }


def build_index(state: Record, cfg: Record, week: str, picks: list[Record], status: list[Record],
                new_count: int, generated_at: str, done: set[str] | None) -> Record:
    items: Record = state["items"]
    current = [row(it, week, i + 1) for i, it in enumerate(picks)]
    this_week = {it["id"] for it in picks}
    history: list[Record] = []
    for wk in sorted(cast(list[Record], state["weeks"]), key=lambda w: w["week"], reverse=True):
        for i, iid in enumerate(wk["picks"]):
            it = items.get(iid)
            if it:
                history.append(row(it, wk["week"], i + 1))
    # Everything not done and not in this week's five, unticked past picks included.
    backlog = sorted((it for it in cast(list[Record], list(items.values()))
                      if not is_done(it, done) and it["id"] not in this_week
                      and it.get("source_key") != RETIRED_SOURCE),
                     key=lambda i: (-(i.get("last_score") or 0), i["id"]))
    sp = spec(cfg)
    roles: list[Record] = [{"week": week, "tier": t.get("tier", ""), "tier_weight": t.get("weight"),
                            "role": r["name"], "topics": ", ".join(r.get("topics", []))}
                           for t in cast(Record, cfg.get("roles") or {}).get("tiers", []) for r in t.get("roles", [])]
    return {
        "schema_version": SCHEMA_VERSION,
        "week": week,
        "generated_at": generated_at,
        "summary": {
            "week": week, "generated_at": generated_at, "picks": len(current),
            "new_this_week": new_count,
            "from_backlog": sum(1 for p in picks if not p.get("evergreen") and p.get("first_seen") != week),
            "build_picks": sum(1 for p in picks if p.get("evergreen")),
            "still_unread": sum(1 for p in picks if [w for w in picked_weeks(p) if w != week]),
            "marked_done": len(done & set(items)) if done is not None else "unknown",
            "backlog_size": len(backlog), "weeks_published": len(state["weeks"]),
            "sources_ok": sum(1 for s in status if s["ok"]), "sources_failed": sum(1 for s in status if not s["ok"]),
            "failed_sources": ", ".join(s["source"] for s in status if not s["ok"]) or "none",
            "notes": NOTES,
        },
        "profile": [{"week": week, "objective": " ".join(str(cfg.get("objective") or "").split()),
                     "sources_file": sp["edit_url_base"] + sp["sources_file"]}],
        "roles": roles,
        "current": current,
        "history": history,
        "backlog": [row(it) for it in backlog[: int(cfg["selection"].get("backlog_shown", 100))]],
        "sources": [{**s, "week": week} for s in status],
    }


def render_markdown(week: str, picks: list[Record], status: list[Record], cfg: Record) -> str:
    sp = spec(cfg)
    lines = [f"# {sp['title']}: week of {week}", "",
             f"Five picks from the backlog, ranked. Every pick says why. Console: {sp['console_url']}", ""]
    for i, it in enumerate(picks, 1):
        meta = " · ".join(x for x in (it["kind"], it["source_name"], it.get("authors"), it.get("published")) if x)
        lines += [f"{i}. **[{it['title']}]({it['url']})**  ", f"   {meta}  ", f"   _{it['why']}_  "]
        if it.get("summary"):
            lines.append(f"   {it['summary']}")
        disc = cast(Record, it.get("signals") or {}).get("hn_url")
        if disc:
            lines.append(f"   Discussion: {disc}")
        lines.append("")
    failed = [s for s in status if not s["ok"]]
    lines.append(f"Sources: {sum(1 for s in status if s['ok'])} answered, {len(failed)} failed"
                 + (": " + ", ".join(f"{s['source']} ({s['error']})" for s in failed) if failed else "") + ".")
    return "\n".join(lines) + "\n"

