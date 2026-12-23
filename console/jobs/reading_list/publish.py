"""``nousergon-console reading-list --publish``: one week read from and written to the object store.

Reads the list's stored ``state.json`` and the console's tick store, builds the
week with the same engine as the dry run, and writes ``week-<date>.md``,
``index.json`` and then ``state.json`` under the list's ``prefix`` in the
operator's research bucket (``nousergon_lib.env``; the public code names no
bucket). The verdict is a ``nousergon_lib.run_check`` record with two keys:

- ``published``: the week is in the stored state (written now, or already);
  ``unknown`` when every live source failed and nothing was written;
- ``ticks``: what is done is known; ``unknown`` when the tick store is missing
  or unreadable, and then no past pick comes back this week.

Safe to rerun at any point: state.json is written last, and a week counts as
published only once it is there. A failure before it leaves the week
unpublished, so the next run collects and writes all three files again.
A missing or malformed stored state is an error, never a fresh backlog.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
from collections.abc import Callable, Mapping
from typing import Literal, cast

from nousergon_lib import env
from nousergon_lib.run_check import Measurement, run_check
from nousergon_lib.run_identity import new_run_id

from ...index import ticks
from ...render.json import dumps as wire_dumps
from . import cli, render
from .collect import Record

#: The bucket role the list's files and its check record live in.
BUCKET_ROLE = "research"
EXPECTED = ("published", "ticks")
#: Every key of a published list's ``list:`` block; ``done_label`` is the console page's word.
REQUIRED = ("name", "title", "console_url", "edit_url_base", "sources_file", "prefix", "done_store")
_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/._-]{0,511}$")

Getter = Callable[[str, str], "bytes | None"]
#: (bucket, key, body, content type) -> None.
Putter = Callable[[str, str, bytes, str], None]


class StateMissing(LookupError):
    """No stored state.json: starting a fresh backlog would overwrite the real one."""


class StateMalformed(ValueError):
    """The stored state.json is not a schema_version 1 state."""


def identity_errors(cfg: Record) -> list[str]:
    """Why this config cannot publish; empty when it can. Names keys, never values."""
    errors = ["focus: has ended and nothing reads it; delete the block"] if "focus" in cfg else []
    block = cfg.get("list")
    if not isinstance(block, Mapping):
        return [*errors, "the list: block is missing"]
    block = cast(Record, block)
    errors += [f"list.{k} is missing" for k in REQUIRED if not isinstance(block.get(k), str) or not block[k].strip()]
    errors += [f"list.{k} is not a known key" for k in sorted(map(str, block)) if k not in {*REQUIRED, "done_label"}]
    if errors:
        return errors
    if not re.fullmatch(r"[A-Za-z0-9._-]+", block["name"]):
        errors.append("list.name must be one path segment")
    if not (_KEY.match(block["prefix"]) and block["prefix"].endswith("/")):
        errors.append("list.prefix must be an object key prefix ending in /")
    if not (_KEY.match(block["done_store"]) and block["done_store"].endswith(".json")):
        errors.append("list.done_store must be the tick store's object key, ending in .json")
    return errors


def load_state(body: bytes | None) -> Record:
    if body is None:
        raise StateMissing("no stored state.json")
    doc = cast(object, json.loads(body.decode("utf-8")))
    state = cast(Record, doc) if isinstance(doc, dict) else {}
    weeks = cast(object, state.get("weeks"))
    if not (state.get("schema_version") == render.SCHEMA_VERSION and isinstance(state.get("items"), dict)
            and isinstance(weeks, list) and all(isinstance(w, dict) and isinstance(cast(Record, w).get("week"), str)
                                                for w in cast(list[object], weeks))):
        raise StateMalformed("state.json is not a schema_version 1 state")
    return state


def read_done(get: Getter, bucket: str, key: str) -> tuple[set[str] | None, str]:
    """Ids ticked done and a detail line; ``None`` (unknown) when the store is missing or unreadable."""
    try:
        body = get(bucket, key)
        if body is None:
            return None, "the tick store does not exist; no past pick returns this week"
        marks = ticks.parse_marks(body, "tick store")
    except Exception as exc:  # noqa: BLE001 - reported by type; the week ships on the no-return rule
        return None, f"the tick store could not be read ({type(exc).__name__}); no past pick returns this week"
    done = {k for k, v in marks.items() if v.get("done")}
    return done, f"{len(done)} marked done"


def _log(name: str, step: str, run_id: str, **fields: object) -> None:
    """One logfmt line per step. Printed: ``run_check`` withholds the text of this package's log records."""
    pairs = {"component": name, "step": step, "run_id": run_id, **fields}
    print(" ".join(f"{k}={v}" for k, v in pairs.items()), flush=True)


def _put(bucket: str, key: str, body: bytes, content_type: str) -> None:
    ticks._s3_put(bucket, key, body, content_type)  # pyright: ignore[reportPrivateUsage] -- the console's one S3 writer


def run(cfg: Record, args: argparse.Namespace, week_end: dt.date, now: dt.datetime,
        get: Getter | None = None, put: Putter | None = None) -> int:
    errors = identity_errors(cfg)
    if args.state or args.ticks or args.out:
        errors.append("--publish reads state and ticks from the store and writes there; drop --state, --ticks and --out")
    if not (args.cadence_minutes and args.grace_minutes and args.cadence_minutes > 0 and args.grace_minutes > 0):
        errors.append("--publish needs --cadence-minutes and --grace-minutes, each above 0")
    if errors:
        print("reading-list --publish refused: " + "; ".join(errors), file=sys.stderr)
        return 2
    try:
        bucket = env.resolve().bucket(BUCKET_ROLE)
    except env.EnvRegistryError as exc:
        print(f"reading-list --publish: no {BUCKET_ROLE} bucket ({type(exc).__name__}); set $NE_ENV_REGISTRY",
              file=sys.stderr)
        return 2
    get = get or ticks._s3_get  # pyright: ignore[reportPrivateUsage] -- the console's one S3 reader
    put = put or _put
    sp = render.spec(cfg)
    name, prefix, week = sp["name"], sp["prefix"], week_end.isoformat()
    max_age = dt.timedelta(minutes=args.cadence_minutes + args.grace_minutes)

    def measured(key: str, state: Literal["ok", "attention", "unknown"], detail: str) -> Measurement:
        return Measurement(key=key, state=state, detail=detail, observed_at=dt.datetime.now(dt.UTC),
                           max_age=max_age, final_at=now)

    def measure() -> list[Measurement]:
        run_id = new_run_id(now)
        state = load_state(get(bucket, f"{prefix}state.json"))
        done, ticks_detail = read_done(get, bucket, sp["done_store"])
        _log(name, "read", run_id, week=week, weeks_stored=len(state["weeks"]), ticks_known=done is not None)
        ticks_m = measured("ticks", "ok" if done is not None else "unknown", ticks_detail)
        stored = next((w for w in cast(list[Record], state["weeks"]) if w["week"] == week), None)
        if stored and not args.force:
            _log(name, "publish", run_id, outcome="already-published")
            lost = cast(list[str], stored.get("lost") or [])
            return [ticks_m, measured("published", "attention" if lost else "ok",
                                      f"week of {week} was published at {stored.get('published_at')}"
                                      + (f"; down longer than the backfill window, items older than it are lost: "
                                         f"{', '.join(lost)}" if lost else ""))]
        if stored:
            cli.unpick(state, week)
        out = cli.collect_and_build(cfg, state, week_end, now, done)
        if out is None:
            _log(name, "collect", run_id, outcome="every-source-failed")
            return [ticks_m, measured("published", "unknown", "every live source failed; nothing written, rerun to retry")]
        status = cast(list[Record], out["status"])
        failed = [str(s["source"]) for s in status if not s["ok"]]
        put(bucket, f"{prefix}week-{week}.md", out["markdown"].encode(), "text/markdown; charset=utf-8")
        put(bucket, f"{prefix}index.json", wire_dumps(out["index"]).encode(), "application/json")
        put(bucket, f"{prefix}state.json", wire_dumps(state).encode(), "application/json")  # last
        _log(name, "publish", run_id, outcome="published", picks=len(out["picks"]), sources_failed=len(failed))
        lost = cast(list[str], out["lost"])
        detail = (f"week of {week}: {len(out['picks'])} picks from {len(status) - len(failed)} of {len(status)}"
                  " sources" + (f"; failed, collected from where they stopped on their next good run: "
                                f"{', '.join(failed)}" if failed else "")
                  + (f"; down longer than the backfill window, items older than it are lost: {', '.join(lost)}"
                     if lost else ""))
        return [ticks_m, measured("published", "attention" if lost else "ok", detail)]

    return run_check(name, measure, label=sp["title"], expected=EXPECTED, bucket=bucket,
                     cadence_minutes=args.cadence_minutes, grace_minutes=args.grace_minutes, publish=True)
