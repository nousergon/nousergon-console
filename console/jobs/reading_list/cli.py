"""``nousergon-console reading-list``: build one week of a reading list, dry-run.

Reads the list's config, a local ``state.json`` and the console's tick store
(``{"marks": {id: {"done": true}}}``), collects the live sources, picks the
week's five and prints the week's markdown. With ``--out DIR`` it writes
``state.json``, ``index.json`` and ``week-<date>.md`` there. It writes nothing
else: no object store, no message, no model call.

Without ``--ticks`` (or with an unreadable one) what is done is unknown, so no
past pick comes back this week.

``--publish`` reads and writes the object store instead (``publish.py``).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import pathlib
import sys
from collections.abc import Mapping
from typing import cast

from nousergon_lib.yaml_strict import UnreadableError, load_private

from ...index.ticks import parse_marks
from ...render.json import dumps as wire_dumps
from . import collect, pick, render
from .collect import Record

_LOG = logging.getLogger(__name__)
_PACIFIC = "America/Los_Angeles"


def load_config(path: pathlib.Path) -> Record:
    """One list's config. ``inherit: {file, keys}`` copies top-level keys it does
    not set from a sibling config (the watch list scores with the reading list's
    roles and topics, edited in one place)."""
    cfg = cast(Record, load_private(path))
    inherit: Record = cfg.get("inherit") or {}
    if inherit:
        base = cast(Record, load_private(path.parent / str(inherit["file"])))
        for k in inherit.get("keys", []):
            if k not in cfg and k in base:
                cfg[k] = base[k]
    return cfg


def load_done(path: pathlib.Path | None) -> set[str] | None:
    """Ids ticked done, or ``None`` when that cannot be known."""
    if path is None:
        return None
    try:
        marks = parse_marks(path.read_bytes(), str(path))
    except (OSError, ValueError) as exc:
        _LOG.warning("reading_list ticks outcome=unreadable error=%s", type(exc).__name__)
        return None
    return {k for k, v in marks.items() if v.get("done")}


def build_week(cfg: Record, state: Record, week_end: dt.date, live: list[Record], status: list[Record],
               now: dt.datetime, done: set[str] | None) -> Record:
    """Everything after collection: mutate ``state``; return the picks, index and markdown."""
    week = week_end.isoformat()
    if pick.lookback_days(cfg, state) == pick.backfill_days(cfg):
        state["backfilled_days"] = pick.backfill_days(cfg)
    new_count = pick.merge_live(state, live, week)
    pick.sync_evergreen(state, cfg, week)
    pick.retire_focus(state)
    pick.expire(state, cfg, week_end)
    picks = pick.select(state, cfg, week, week_end, done)
    for it in picks:
        it["why"] = pick.why_line(it, week)
    stamp = now.isoformat(timespec="seconds")
    state["weeks"] = [w for w in state["weeks"] if w["week"] != week]
    state["weeks"].append({"week": week, "picks": [p["id"] for p in picks], "published_at": stamp})
    state["schema_version"] = render.SCHEMA_VERSION
    return {"picks": picks, "index": render.build_index(state, cfg, week, picks, status, new_count, stamp, done),
            "markdown": render.render_markdown(week, picks, status, cfg)}


def unpick(state: Record, week: str) -> None:
    """``--force``: this week's picks compete again."""
    for it in cast(Record, state["items"]).values():
        weeks = [w for w in pick.picked_weeks(it) if w != week]
        if len(weeks) != len(pick.picked_weeks(it)):
            it["picked_weeks"], it["picked_week"] = weeks, (weeks[-1] if weeks else None)


def collect_and_build(cfg: Record, state: Record, week_end: dt.date, now: dt.datetime,
                      done: set[str] | None) -> Record | None:
    """Collect the live sources and build the week, or ``None`` when every source failed.

    Nothing may be written then: a published week would make the retry a no-op."""
    since = week_end - dt.timedelta(days=pick.lookback_days(cfg, state))
    floor = week_end - dt.timedelta(days=pick.backfill_days(cfg))
    pending = cast(dict[str, str], state.get("source_pending", {}))
    reach = {sid: max(floor, dt.date.fromisoformat(day)) for sid, day in pending.items()}
    live, status = collect.collect_all(cfg, collect.http_get, since, week_end, reach)
    if not any(s["ok"] for s in status):
        return None
    lost = sorted(sid for sid, day in pending.items() if dt.date.fromisoformat(day) < floor)
    state["source_pending"] = catch_up(pending, status)
    built = build_week(cfg, state, week_end, live, status, now, done)
    if lost:  # kept with the week, so a rerun of a published week reports it again
        state["weeks"][-1]["lost"] = lost
    return {**built, "status": status, "lost": lost}


def catch_up(pending: Mapping[str, str], status: list[Record]) -> dict[str, str]:
    """Each failed source keeps the first day it has not yet delivered; a good run clears it.

    The next run collects that source from that day, so a failed week costs a
    delay, not the week's items (bounded by ``backfill_days``)."""
    out = dict(pending)
    for row in status:
        if row["ok"]:
            out.pop(str(row["source"]), None)
        else:
            out.setdefault(str(row["source"]), str(row["since"]))
    return out


def run(args: argparse.Namespace) -> int:
    from zoneinfo import ZoneInfo

    now = dt.datetime.now(dt.UTC)
    week_end = (dt.date.fromisoformat(args.week) if args.week
                else pick.week_of(now.astimezone(ZoneInfo(_PACIFIC)).date()))
    if week_end.weekday() != 6:
        print(f"--week must be a Sunday, got {week_end}", file=sys.stderr)
        return 2
    try:
        cfg = load_config(pathlib.Path(args.config))
    except UnreadableError as exc:  # its message names the file and line, never the content
        print(exc, file=sys.stderr)
        return 2
    if args.publish:
        from . import publish  # it builds the week with this module's functions

        return publish.run(cfg, args, week_end, now)
    name, week = render.spec(cfg)["name"], week_end.isoformat()
    state_path = pathlib.Path(args.state) if args.state else None
    if state_path and not state_path.exists() and args.out:
        print(f"--state {state_path} does not exist; a run that writes starts from the real state", file=sys.stderr)
        return 2
    state: Record = (json.loads(state_path.read_text()) if state_path and state_path.exists()
                     else {"schema_version": render.SCHEMA_VERSION, "items": {}, "weeks": []})
    if any(w["week"] == week for w in state["weeks"]):
        if not args.force:
            print(f"{name}: week of {week} already published; nothing to do (--force re-picks it)")
            return 0
        unpick(state, week)
    done = load_done(pathlib.Path(args.ticks) if args.ticks else None)
    out = collect_and_build(cfg, state, week_end, now, done)
    if out is None:
        print(f"{name}: every live source failed; nothing written, rerun to retry", file=sys.stderr)
        return 1
    print(out["markdown"], end="")
    if args.out:
        d = pathlib.Path(args.out)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"week-{week}.md").write_text(out["markdown"])
        (d / "index.json").write_text(wire_dumps(out["index"]))
        (d / "state.json").write_text(wire_dumps(state))  # last: a failure before here leaves the week unpublished
    _LOG.info("reading_list week list=%s week=%s picks=%d sources_failed=%d done_known=%s",
              name, week, len(out["picks"]), out["index"]["summary"]["sources_failed"], done is not None)
    return 0


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:  # pyright: ignore[reportPrivateUsage] -- argparse's subparser type
    p = sub.add_parser("reading-list", help="build one week of a reading list (writes only --out, or with --publish the store)")
    p.add_argument("--config", default=argparse.SUPPRESS, required=True, help="the list's YAML config")
    p.add_argument("--state", help="local state.json to start from (default: an empty backlog)")
    p.add_argument("--ticks", help="local tick store JSON; without it, no past pick returns")
    p.add_argument("--week", help="Sunday YYYY-MM-DD (default: this week's, Pacific)")
    p.add_argument("--force", action="store_true", help="re-pick a week the state already holds")
    p.add_argument("--out", help="directory to write state.json, index.json and week-<date>.md into")
    p.add_argument("--publish", action="store_true",
                   help="read state and ticks from the store, publish the week and a run_check record")
    p.add_argument("--cadence-minutes", type=int, help="with --publish: minutes between scheduled runs")
    p.add_argument("--grace-minutes", type=int, help="with --publish: minutes a run may be late")
