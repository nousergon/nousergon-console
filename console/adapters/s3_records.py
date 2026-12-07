"""s3-records adapter — configurable-kind entities from S3 JSON/CSV bodies.

Generic over "an S3-compatible prefix whose objects carry zero, one, or many
per-instance records, each projected onto a **configured** entity kind"
(`config.example.yaml`'s `s3-records` block). This is the adapter for a source
the console does not control the shape of but that already carries everything
a row needs — one legacy dashboard's per-artifact JSON/CSV, read the same way
its own consumer reads it, never mutated in place (nousergon-console#54).

Three source shapes are covered by ONE adapter because they are the same
underlying pattern — "a key's body names zero-or-more records" — with three
different ways a body expresses that:

- **Whole-body** (no ``records_path``/``array_fields``): the object IS the one
  record (`consolidated/{date}/eod_report.json` → one Cycle per date).
- **List-of-dicts** (``records_path``, a dotted path to a JSON array of
  objects): fan out one entity per list item (`order_book_rationale`'s
  ``tickers`` array → one Decision per ticker).
- **Top-level list** (``records_path: "$"``): the body itself is a JSON array
  of objects, one entity per item (a ``metrics.json`` of MetricRecords).
- **Grouped** (``records_path`` containing a ``*`` segment, plus
  ``group_field``): a ``*`` iterates a DICT at that point in the path rather
  than indexing a named key, injecting its key under ``group_field`` into
  every record it reaches — covers a nested dict-then-array
  (``"tiles.*.components"``: a report card's per-tile MetricRecords, the
  tile name injected onto each) and a dict OF records
  (``"loops.*"``: an apply-audit's per-loop outcomes, the loop id injected)
  with one mechanism, since neither is a JSON array at any single dotted
  path the plain ``records_path`` case above can reach
  (`nousergon-console#57`). A dict of plain VALUES (a broker statement's
  ``positions: {"ANF": 255}``) needs ``value_field`` too: it names the field
  each scalar is carried under (``positions.*``, ``group_field: symbol``,
  ``value_field: shares`` → one record per symbol). Without it a scalar is
  skipped, because nothing names its field.
- **Parallel arrays** (``array_fields``, a list of equal-length array field
  names): zip index-wise into one record per index (`optimizer_shadow`'s
  ``tickers``/``target_weights``/… arrays → one Decision per ticker with no
  per-ticker object in the source at all).
- **CSV** (``format: csv``): each row is a record (`trades_full.csv` → one Run
  per trade). The whole file is a record list; ``records_path``/``array_fields``
  do not apply.
- **Listing only** (``format: object``): the body is never read; the key, its
  last-modified stamp and the key pattern's named groups are the one record
  (a dated markdown report → one Run per date). ``records_path``/
  ``array_fields`` are refused.
  With ``body: text`` the object's text is carried beside that record as
  ``detail["document"]`` and shown on the entity page (``body: markdown``
  carries it the same way and the page renders it as markdown); ``window_days`` has a
  list of the rows open on its last N days with an archive one link away.
- **JSON Lines** (``format: jsonl``): each non-blank line of a body is one
  JSON object and one record — a Firehose delivery of one event per line
  (`alpha-engine-config-I12323`'s alert log). The prefix is read as a
  Hive-style date-partitioned tree (``{prefix}dt=YYYY-MM-DD/``) and only the
  last ``days`` partitions are listed, newest ``max_objects`` objects read, so
  a log that grows forever is never listed whole. A line that is not a JSON
  object is skipped and COUNTED (``malformed_lines:N`` in ``unavailable``);
  it never drops its neighbours or the source. An empty window is zero rows
  and an OK source, not a failure.

``keep_days: N`` holds only the last N days: a key last written before the
cutoff is not read, and a record whose as-of is older is dropped. ``keep_days:
all`` keeps every key and requires a non-empty ``keep_reason``. A row with
no date is kept. It bounds a source whose history grows every day, which the
index otherwise holds in full, twice during each rebuild (I15010).

Every field beyond id/state/provenance is declared in config (§5.8) — a
``{field_name: {path, unit, render, baseline}}`` map resolved against the
merged record+body structure — so nothing about a specific source's business
meaning (which JSON key means what) is compiled into this module. The
``question`` config key (`console-policy.md` §4.4) is carried through as a
synthetic ``text`` declared field so the pane renders it without any
kind-specific rendering code.

``label_template`` (any format) names a row for a reader without touching its
id: formatted against the ``id_template`` names plus ``date_fields`` (declared
dates, optionally shifted by ``offset_days``, that take a ``strftime`` spec),
it is carried as ``detail["label"]``, shown by a list in place of the id and
as the entity page's heading. The id stays the link.

``job_label`` (any format) names the JOB a run belongs to, formatted against
the same names: a run list folds each job to its newest run and names that row
by its job, and this replaces the bare id before ``@``
(``director:plan@<cycle>`` folds to "Evening plan", not ``director:plan``). It
is carried as ``detail["job_label"]``. It may instead be a map from job id
to name, for one adapter that mints several jobs (``{"director:plan":
"Evening plan", "director:run": "Nightly run record"}``).

**Component/Run state** comes from ``state_field`` (a dotted path, or an
ordered list of them where the first non-null value wins), resolved in
this order: an optional ``state_map`` translating the source's own vocabulary
(``{"passed": "HEALTHY", "failed": "FAILED"}``) into
`observability-policy.md` §8.3's thirteen, then a direct match on a state name.
Three outcomes stay three facts (§5.5): **no value** renders ``UNREPORTED``
(nothing reported), a value **nothing can interpret** renders ``DEGRADED``
(something reported, uninterpretable — a finding), and a ``state_map`` entry
naming a state that does not exist also renders ``DEGRADED``, because a typo in
the map must never read as healthy.

**One adapter, one source shape (§2.3).** Three sibling adapters implementing
this same shape — ``object-store-records``, ``dated-snapshot`` and this one —
were built within an hour by concurrent sessions on 2026-08-10, none able to see
another's in-flight branch. Consolidated onto this module by Brian's ruling of
2026-08-11 (`nousergon-console#79`): ``object-store-records``' explicit key list
is a ``key_pattern`` matching one literal, and ``dated-snapshot``'s ``state_map``
is folded in above. Two record-shaped adapters remain deliberately separate and
are NOT candidates to fold here — see `docs/adapters.md` for the boundary test.

Hermetic: listing and body-reading are two injectable callables so tests run
over recorded fixtures with no live bucket (groom-sweep §8.1).
"""
from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Callable, cast

from ..model.entity import (
    DOCUMENT_DETAIL, DOCUMENT_MARKDOWN, JOB_LABEL_DETAIL, LABEL_DETAIL, WINDOW_DETAIL, Edge, Entity, Provenance,
)
from ..index.build import now_iso
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass
from ..model.kinds import Kind
from ..records_shape import (
    build_fields, flat_context, get_path, parse_jsonl, project, resolve_dates,
    resolve_facets, resolve_id, resolve_label, resolve_state, select,
    valid_date_fields,
)
from .. import calendar_cadence
from .object_store import _parse_cadence  # second adoption, one repo — see below
from ..trading_calendar import TradingDayChecker
from ..aws import client as _aws_client
from ..s3_body_cache import BODY_CACHE, listing_tag, response_tag

#: A dashboard's own read of its S3 artifacts is an OBSERVATION (§2.5): it
#: says what the artifact currently contains, never a decision about it.
CLAIM_CLASS = ClaimClass.OBSERVATION

name = "s3-records"
#: Fully generic over `kind` — every §2.1 kind is reachable depending on config.
produces = ("component", "run", "cycle", "artifact", "signal", "decision", "incident")

#: (key, last_modified_iso_or_None)
StoredObject = tuple[str, str | None]
StoreLister = Callable[[str, str], list[StoredObject]]
#: A body reader takes (bucket, key) and returns the decoded body: a dict for
#: JSON, or the raw text for CSV. Raises when the object is unreadable.
BodyReader = Callable[[str, str], object]
#: A text reader takes (bucket, key) and returns the body as UTF-8 text, never
#: parsed. Used by `format: object` with `body: text` or `body: markdown`, and
#: by `format: jsonl`, whose body this adapter splits into lines itself.
TextReader = Callable[[str, str], str]


def fetch(
    config: dict[str, object],
    lister: StoreLister | None = None,
    reader: BodyReader | None = None,
    now: datetime | None = None,
    text_reader: TextReader | None = None,
    trading_day_checker: TradingDayChecker | None = None,
    reuse: bool | None = None,
) -> AdapterResult:
    # Reuse an unchanged source's last result (alpha-engine-config-I15468):
    # on by default only for the production S3 path, where a lister was not
    # injected; tests opt in with reuse=True.
    if reuse is None:
        reuse = lister is None
    bucket_raw = config.get("bucket")
    prefix_raw = config.get("prefix", "")
    pattern_raw = config.get("key_pattern")
    kind = _resolve_kind(config.get("kind"))
    if not bucket_raw or not pattern_raw or kind is None:
        missing = [n for n, v in (("bucket", bucket_raw), ("key_pattern", pattern_raw)) if not v]
        if kind is None:
            missing.append("kind")
        return _failed(config, tuple(missing) or ("all",))
    if not isinstance(bucket_raw, str) or not isinstance(pattern_raw, str):
        return _failed(config, ("bucket",) if not isinstance(bucket_raw, str) else ("key_pattern",))
    bucket: str = bucket_raw
    pattern: str = pattern_raw
    prefix: str = str(prefix_raw) if isinstance(prefix_raw, str) else ""

    fmt_raw = config.get("format", "json")
    fmt: str = str(fmt_raw) if fmt_raw is not None else "json"
    if fmt in (OBJECT_FORMAT, JSONL_FORMAT) and (config.get("records_path")
                                                 or config.get("array_fields")):
        # A listing entry is ONE record, and a JSON Lines line is ONE record.
        # A fan-out these formats never perform is a config typo, not
        # something to guess around.
        return _failed(config, ("format",))
    jsonl_bounds: tuple[int, int, str] | None = None
    if fmt == JSONL_FORMAT:
        jsonl_bounds, bad_bounds = _jsonl_bounds(config)
        if bad_bounds:
            return _failed(config, bad_bounds)
    body_mode_raw = config.get("body")
    body_mode: str | None = str(body_mode_raw) if body_mode_raw is not None else None
    if body_mode is not None and (fmt != OBJECT_FORMAT or body_mode not in BODY_MODES):
        # `body` carries a document beside a listing record; on a parsed
        # format the body already IS the record, and an unknown mode is a typo.
        return _failed(config, ("body",))
    window_days_raw = config.get("window_days")
    window_days: int | None = None
    if window_days_raw is not None:
        if (isinstance(window_days_raw, bool)
                or not isinstance(window_days_raw, int)
                or window_days_raw < 1):
            return _failed(config, ("window_days",))
        window_days = window_days_raw
    keep_days_raw = config.get("keep_days")
    keep_reason = config.get("keep_reason")
    keep_days: int | None = None
    if keep_days_raw == "all":
        if not isinstance(keep_reason, str) or not keep_reason.strip():
            return _failed(config, ("keep_reason",))
    elif keep_days_raw is not None:
        if (isinstance(keep_days_raw, bool)
                or not isinstance(keep_days_raw, int)
                or keep_days_raw < 1):
            return _failed(config, ("keep_days",))
        keep_days = keep_days_raw
    label_template_raw = config.get("label_template")
    label_template: str | None = None
    if label_template_raw is not None:
        if not isinstance(label_template_raw, str) or not label_template_raw.strip():
            return _failed(config, ("label_template",))
        label_template = label_template_raw
    job_label_raw = config.get("job_label")
    if job_label_raw is not None and not _valid_job_label(job_label_raw):
        return _failed(config, ("job_label",))
    date_fields_raw = config.get("date_fields")
    if date_fields_raw is not None and not valid_date_fields(date_fields_raw):
        # Dates exist only to be formatted into a label; a typo in their
        # declaration must fail loudly, not render every row by its id.
        return _failed(config, ("date_fields",))
    # `format: object` reads no body at all, and `format: jsonl` reads its
    # body as text: neither needs the parsing reader.
    needs_reader = fmt not in (OBJECT_FORMAT, JSONL_FORMAT)
    needs_text = bool(body_mode) or fmt == JSONL_FORMAT
    if (lister is None or (needs_reader and reader is None)
            or (needs_text and text_reader is None)):
        default_lister, default_reader, default_text = _default_s3()
        lister = lister or default_lister
        reader = reader or default_reader
        text_reader = text_reader or default_text
        missing = [n for n, v in (("lister", lister), ("reader", reader))
                   if v is None and (n == "lister" or needs_reader)]
        if needs_text and text_reader is None:
            missing.append("text_reader")
        if missing:
            return _failed(config, tuple(missing))

    # After the guard above, lister is guaranteed non-None.
    # reader is non-None when needs_reader; text_reader is non-None when needs_text.
    assert lister is not None
    resolved_lister: StoreLister = lister
    resolved_reader: BodyReader | None = reader
    resolved_text: TextReader | None = text_reader

    regex = re.compile(pattern)
    now = now or datetime.now(timezone.utc)
    cadence = _row_cadence(config, now, trading_day_checker)
    if isinstance(cadence, tuple) and isinstance(cadence[0], str):
        return _failed(config, cadence)
    cadence_seconds, declared_cadence_seconds, staleness_factor = cadence
    source_label = f"s3://{bucket}/{prefix}"
    # `keep_days`: rows older than this are not held at all (I15010). The
    # index is resident twice during a rebuild, so a source's whole history
    # costs memory on every pass; a key last written before the cutoff is not
    # even read.
    cutoff = now - timedelta(days=keep_days) if keep_days is not None else None

    capped = False
    try:
        if jsonl_bounds is not None:
            objects, capped = _list_partitions(resolved_lister, bucket, prefix, regex,
                                               jsonl_bounds, now)
        else:
            objects = resolved_lister(bucket, prefix)
    except Exception:
        return AdapterResult(
            claim_class=CLAIM_CLASS, fetched_at=now_iso(), name=config.get("_name", name),
            status=AdapterStatus.FAILED, unavailable=("source",),
        )

    reuse_key = _reuse_key(config) if reuse else None
    # Only the keys this source would read count: many sources list a shared
    # prefix (ops/checks/ holds ~14,000 keys), and a write anywhere under it
    # must not invalidate a source whose own keys did not change.
    matched = [o for o in objects if regex.search(o[0])] if reuse_key else []
    source_name = str(config.get("_name", name))
    if reuse_key is not None:
        hit = _REUSE.lookup(source_name, reuse_key, matched, now)
        if hit is not None:
            return replace(hit, fetched_at=now_iso())

    entities: list[Entity] = []
    edges: list[Edge] = []
    partial = False
    unlabelled = False
    malformed = 0
    seen_ids: set[str] = set()

    for key, last_modified in objects:
        m = regex.search(key)
        if not m:
            continue
        if cutoff is not None and _older_than(last_modified, cutoff):
            continue
        groups = {k: v for k, v in m.groupdict().items() if v is not None}
        if fmt == OBJECT_FORMAT:
            # The listing entry IS the record: no body is fetched or parsed.
            body: object = _listing_record(key, last_modified, groups)
        elif fmt == JSONL_FORMAT:
            assert resolved_text is not None  # needs_text=True → guarded above
            try:
                body, bad = parse_jsonl(resolved_text(bucket, key))
            except Exception:
                partial = True
                continue
            malformed += bad
        else:
            assert resolved_reader is not None  # needs_reader=True → guarded above
            try:
                body = resolved_reader(bucket, key)
            except Exception:
                partial = True
                continue

        try:
            records, body_root = _project(body, fmt, config)
        except (TypeError, ValueError, KeyError):
            # A body that does not match its declared shape is a finding about
            # THIS key, not a reason to drop the whole adapter's pass (§2.3).
            partial = True
            continue

        key_entities: list[Entity] = []
        for record in records:
            mapped = _one_entity(
                record, body_root, groups, kind, key, bucket, source_label,
                last_modified, staleness_factor, cadence_seconds, now, config,
            )
            if mapped is None:
                partial = True
                continue
            if cutoff is not None and _older_than(mapped.provenance.as_of, cutoff):
                continue
            if fmt == JSONL_FORMAT:
                # Firehose delivers at least once: the same event can land in
                # two objects. One event is one row, whichever object held it.
                if mapped.id in seen_ids:
                    continue
                seen_ids.add(mapped.id)
            if label_template and LABEL_DETAIL not in mapped.detail:
                unlabelled = True
            if job_label_raw and JOB_LABEL_DETAIL not in mapped.detail:
                unlabelled = True
            if body_mode:
                assert resolved_text is not None  # needs_text=True → guarded above
                body_max_raw = config.get("body_max_bytes", DEFAULT_BODY_MAX_BYTES)
                body_max = body_max_raw if isinstance(body_max_raw, int) else DEFAULT_BODY_MAX_BYTES
                mapped, readable = _with_document(
                    mapped, bucket, key, resolved_text, body_max, body_mode)
                partial = partial or not readable
            if window_days is not None:
                mapped = replace(mapped, detail={**mapped.detail,
                                                 WINDOW_DETAIL: window_days})
            key_entities.append(mapped)
        entities.extend(key_entities)

        cid = groups.get("component_id")
        if cid:
            # The component produces the document (§3.3, §6) — declared even
            # when the fan-out below is empty.
            edges.append(Edge(source=cid, rel="produces", target=key))
            # alpha-engine-config-I8768: a grouped/list-of-dicts/parallel-array
            # body fans ONE key out into MANY entities whose ids are never
            # `key` itself — the edge above alone left every one of them with
            # zero inbound edges. Each record's own id is already this
            # adapter's own read (`mapped.id`, from the SAME record the entity
            # above was built from), so pointing at it invents no identifier
            # (§2.3). Skipped when the id already equals the key (the
            # whole-body, one-entity-per-key case) — that is the edge above.
            edges.extend(
                Edge(source=cid, rel="produces", target=e.id)
                for e in key_entities
                if e.id != key
            )

    if isinstance(declared_cadence_seconds, (int, float)):
        # The index stamps the source cadence onto every provenance that has
        # none (`graph._stamp_source_cadence`), which made a NEW Entity per row
        # on every rebuild. Stamped here, once, the index's stamp is a no-op
        # and a reused result's entities are shared by the old and new index.
        entities = [_with_cadence(e, declared_cadence_seconds) for e in entities]
    result = AdapterResult(
        claim_class=CLAIM_CLASS,
        fetched_at=now_iso(),
        declared_cadence_seconds=declared_cadence_seconds,
        name=config.get("_name", name),
        status=AdapterStatus.OK,
        entities=tuple(entities),
        edges=tuple(edges),
        unavailable=(("body",) if partial else ()) + (("label",) if unlabelled else ())
        + ((f"malformed_lines:{malformed}",) if malformed else ())
        + (("max_objects",) if capped else ()),
    )
    if reuse_key is not None and not partial:
        # A pass that could not read every body is re-read next time.
        _REUSE.store(source_name, reuse_key, matched, result, now, _reuse_expiry(
            result.entities, now,
            float(cadence_seconds) if isinstance(cadence_seconds, (int, float)) else None,
            float(staleness_factor) if isinstance(staleness_factor, (int, float)) else 1.0,
            capped=_calendar_cadence(config)))
    return result


#: The longest a CALENDAR-cadence source's parsed result is reused while its
#: keys are unchanged: its row ceiling moves with `now` (trading days,
#: weekends, deadlines) in ways the expiry below does not model. A flat
#: cadence is modelled exactly by the fresh-to-stale flip, so it is bounded
#: only by that and the next UTC midnight (the `keep_days` cutoff).
REUSE_MAX_SECONDS = 30 * 60


def _calendar_cadence(config: dict[str, object]) -> bool:
    raw = config.get("cadence")
    return (isinstance(raw, str)
            and raw.strip().lower() in calendar_cadence.KNOWN_SYMBOLS)


def _reuse_key(config: dict[str, object]) -> str | None:
    # Not an emission: a cache key. `repr` of the sorted top level is stable
    # for one loaded config, and any change to it is a different key.
    try:
        return repr(sorted(config.items(), key=lambda kv: str(kv[0])))
    except Exception:  # noqa: BLE001 - an unkeyable config is never reused
        return None


def _with_cadence(ent: Entity, cadence_seconds: float) -> Entity:
    if ent.provenance.cadence_seconds is not None:
        return ent
    return replace(ent, provenance=replace(
        ent.provenance, cadence_seconds=float(cadence_seconds)))


def _reuse_expiry(entities: tuple[Entity, ...], now: datetime,
                  cadence_seconds: float | None,
                  staleness_factor: float, *, capped: bool = True) -> datetime:
    """When a result parsed at `now` stops being what a re-parse would give.

    Row state can depend on `now` (`records_shape.resolve_state`: fresh until
    its age passes cadence x staleness factor), so the result expires at the
    first such flip, at the next UTC midnight (day-keyed cadences and
    cutoffs), and, for a calendar cadence (`capped`), never later than
    `REUSE_MAX_SECONDS`.
    """
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0,
                                                 microsecond=0)
    expiry = (min(now + timedelta(seconds=REUSE_MAX_SECONDS), tomorrow)
              if capped else tomorrow)
    if cadence_seconds is None:
        return expiry
    for ent in entities:
        if ent.state != "fresh" or not ent.provenance.as_of:
            continue
        try:
            stamp = datetime.fromisoformat(
                str(ent.provenance.as_of).replace("Z", "+00:00"))
        except ValueError:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        flip = stamp + timedelta(seconds=cadence_seconds * staleness_factor)
        if flip < expiry:
            expiry = flip
    return expiry


class _ResultReuse:
    """Last parsed result per source, valid while its own keys are unchanged.

    Two full indexes used to be resident for most of every 3-minute rebuild,
    because every source was re-parsed into new objects although almost none
    had changed (alpha-engine-config-I15468). Returning the SAME result object
    lets the index being built share its entities with the one being served.
    One entry per source name, so a miss replaces rather than accumulates.
    """

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._entries: dict[str, tuple[str, tuple[StoredObject, ...], AdapterResult,
                                       datetime]] = {}
        #: hit / miss counts by reason since start, for the deploy readout.
        self.stats: dict[str, int] = {}

    def _count(self, outcome: str) -> None:
        self.stats[outcome] = self.stats.get(outcome, 0) + 1

    def lookup(self, source: str, key: str, objects: list[StoredObject],
               now: datetime) -> AdapterResult | None:
        with self._lock:
            entry = self._entries.get(source)
            if entry is None:
                self._count("miss_new")
                return None
            config_key, listing, result, expiry = entry
            reason = ("miss_config" if config_key != key
                      else "miss_expired" if now >= expiry
                      else "miss_listing" if listing != tuple(objects) else "")
            if reason:
                del self._entries[source]
                self._count(reason)
                return None
            self._count("hit")
            return result

    def store(self, source: str, key: str, objects: list[StoredObject],
              result: AdapterResult, now: datetime, expiry: datetime) -> None:
        del now  # kept for call-site symmetry; expiry carries the time
        with self._lock:
            self._entries[source] = (key, tuple(objects), result, expiry)

    def summary(self) -> dict[str, object]:
        with self._lock:
            return {"entries": len(self._entries), **self.stats}

    def export(self) -> dict[str, tuple[str, tuple[StoredObject, ...], AdapterResult,
                                        datetime]]:
        """The entries, for the warm-start pickle. Pickled in the SAME dump as
        the index, so a restored entry and the restored index share their
        entities, and the first build after a restart reuses them instead of
        holding a second full copy beside the served one."""
        with self._lock:
            return dict(self._entries)

    def restore(self, entries: object) -> int:
        """Seed from a warm-start pickle; malformed input restores nothing."""
        if not isinstance(entries, dict):
            return 0
        good: dict[str, tuple[str, tuple[StoredObject, ...], AdapterResult,
                              datetime]] = {}
        for source, entry in cast("dict[object, object]", entries).items():
            if (isinstance(source, str) and isinstance(entry, tuple)
                    and len(cast("tuple[object, ...]", entry)) == 4):
                key, listing, result, expiry = cast(
                    "tuple[object, object, object, object]", entry)
                if (isinstance(key, str) and isinstance(listing, tuple)
                        and isinstance(result, AdapterResult)
                        and isinstance(expiry, datetime)):
                    good[source] = (key, cast("tuple[StoredObject, ...]", listing),
                                    result, expiry)
        with self._lock:
            for source, entry in good.items():
                self._entries.setdefault(source, entry)
        return len(good)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.stats.clear()


_REUSE = _ResultReuse()
BODY_CACHE.extra_summary["result_reuse"] = _REUSE.summary


def _row_cadence(
    config: dict[str, object],
    now: datetime,
    trading_day_checker: TradingDayChecker | None,
) -> tuple[float | None, float | None, float] | tuple[str, ...]:
    """`(row ceiling seconds, declared cadence seconds, staleness factor)`, or
    the names of the keys that make the declaration unusable.

    A flat `cadence` (`7d`, `1h`, `300`) is a fixed ceiling, as it always was.
    A calendar SYMBOL (`saturday_sf`, `weekday_sf`, `eod_sf`, `continuous`,
    `event_driven`) goes through `calendar_cadence`, the module
    `object-store`, `declared-registry`, `yaml-directory` and
    `document-fields` already share (alpha-engine-config-I13052), with the
    same optional `sla_minutes_after_cron`, `interval_minutes`,
    `run_calendar` and `active_hours_utc`; its ceiling is valid as of `now`,
    so a weekday row is not stale over a weekend. A symbol that cannot be
    translated (`event_driven`, no reachable trading calendar) leaves the
    row `no-cadence-declared`, never assumed fresh.

    `deadline: {weekday, hour_utc}` beside `saturday_sf` makes a weekly row
    stale exactly at that instant (`calendar_cadence.
    weekly_deadline_ceiling_minutes`). The ceiling is then exact, so a
    `staleness_factor` other than 1 beside it is refused: it would move the
    declared deadline. The adapter's own `declared_cadence_seconds` is the
    symbol's nominal period (7 days for `saturday_sf`), never the
    `now`-dependent ceiling.
    """
    raw = config.get("cadence")
    deadline_raw = config.get("deadline")
    factor_raw = config.get("staleness_factor", 1.5)
    factor: float = float(factor_raw) if isinstance(factor_raw, (int, float)) else 1.5
    symbol = str(raw).strip().lower() if isinstance(raw, str) else ""
    if symbol not in calendar_cadence.KNOWN_SYMBOLS:
        if deadline_raw is not None:
            return ("deadline",)
        flat = _parse_cadence(raw)
        return flat, flat, factor
    nominal = calendar_cadence.nominal_period_minutes(
        symbol, config.get("interval_minutes"))
    declared = nominal * 60.0 if nominal else None
    if deadline_raw is not None:
        deadline = calendar_cadence.parse_weekly_deadline(deadline_raw)
        if symbol != calendar_cadence.SATURDAY_SF or deadline is None:
            return ("deadline",)
        sf_raw = config.get("staleness_factor", 1.0)
        sf_val: float = float(sf_raw) if isinstance(sf_raw, (int, float)) else 1.0
        if sf_val != 1.0:
            return ("staleness_factor",)
        minutes = calendar_cadence.weekly_deadline_ceiling_minutes(*deadline, now=now)
        return minutes * 60.0, declared, 1.0
    minutes = calendar_cadence.effective_cadence_minutes(
        symbol, now=now, trading_day_checker=trading_day_checker,
        sla_minutes_after_cron=config.get("sla_minutes_after_cron"),
        interval_minutes=config.get("interval_minutes"),
        run_calendar=config.get("run_calendar"),
        active_hours_utc=config.get("active_hours_utc"),
    )
    return (minutes * 60.0 if minutes is not None else None), declared, factor


#: `format: jsonl` (alpha-engine-config-I12323). A body is UTF-8 JSON Lines,
#: one JSON object per line, each one record — the shape a Firehose delivery
#: stream writes when every event is followed by a newline. The prefix is a
#: Hive-style date-partitioned tree, `{prefix}{partition_key}=YYYY-MM-DD/`,
#: and the read is BOUNDED on both axes: only the last `days` UTC partitions
#: (today included) are listed, and only the newest `max_objects` matching
#: objects are read. A log that is appended to forever is therefore never
#: listed whole, and a burst day cannot turn one rebuild into thousands of
#: GETs; a read the object cap cut short says so (`max_objects`).
JSONL_FORMAT = "jsonl"
DEFAULT_JSONL_DAYS = 7
DEFAULT_JSONL_MAX_OBJECTS = 500
#: The ceilings a declaration may raise the bounds to. Past these the read is
#: no longer the bounded one this format promises.
MAX_JSONL_DAYS = 90
MAX_JSONL_OBJECTS = 5000
DEFAULT_PARTITION_KEY = "dt"


def _positive_int(value: object, ceiling: int) -> bool:
    return (not isinstance(value, bool) and isinstance(value, int)
            and 1 <= value <= ceiling)


def _jsonl_bounds(config: dict[str, object]) -> tuple[tuple[int, int, str], tuple[str, ...]]:
    """`((days, max_objects, partition_key), malformed_keys)` for
    `format: jsonl`. A malformed key FAILS the source rather than silently
    widening or narrowing the read."""
    days_raw = config.get("days", DEFAULT_JSONL_DAYS)
    max_objects_raw = config.get("max_objects", DEFAULT_JSONL_MAX_OBJECTS)
    partition_key_raw = config.get("partition_key", DEFAULT_PARTITION_KEY)
    bad = tuple(n for n, ok in (
        ("days", _positive_int(days_raw, MAX_JSONL_DAYS)),
        ("max_objects", _positive_int(max_objects_raw, MAX_JSONL_OBJECTS)),
        ("partition_key", isinstance(partition_key_raw, str)
         and bool(partition_key_raw.strip()) and "/" not in partition_key_raw),
    ) if not ok)
    days = days_raw if isinstance(days_raw, int) else DEFAULT_JSONL_DAYS
    max_objects = max_objects_raw if isinstance(max_objects_raw, int) else DEFAULT_JSONL_MAX_OBJECTS
    partition_key = partition_key_raw if isinstance(partition_key_raw, str) else DEFAULT_PARTITION_KEY
    return (days, max_objects, partition_key), bad


def _list_partitions(lister: StoreLister, bucket: str, prefix: str,
                     regex: re.Pattern[str], bounds: tuple[int, int, str],
                     now: datetime,
                     ) -> tuple[list[StoredObject], bool]:
    """The newest `max_objects` matching objects across the last `days`
    date partitions, newest first, and whether that cap dropped any.

    One listing per partition prefix, so the read never enumerates a day
    outside the window. A partition that does not exist yet lists empty —
    which is how a log that is not live yet reads: zero rows, not an error.
    A listing that RAISES fails the whole source, as for every other format.
    """
    days, max_objects, partition_key = bounds
    today = now.astimezone(timezone.utc).date()
    found: list[StoredObject] = []
    for back in range(days):
        day = (today - timedelta(days=back)).isoformat()
        found.extend(o for o in lister(bucket, f"{prefix}{partition_key}={day}/")
                     if regex.search(o[0]))
    # Newest first by the listing's own stamp, then by key: Firehose names
    # carry the delivery time, so key order is arrival order within a day.
    found.sort(key=lambda o: (o[1] or "", o[0]), reverse=True)
    return found[:max_objects], len(found) > max_objects


#: `format: object` (alpha-engine-config-I11816). The record is the LISTING
#: entry — the key, its last-modified stamp and the key pattern's named groups
#: — and the body is never read. This is for a source whose body is not a
#: record at all (a markdown report, a run log), where what a row can honestly
#: say is "this was published, for this date, at this time", and the reader
#: follows the evidence link for the content. Without it the default reader
#: `json.loads` such a body, fails, and the key is dropped as unreadable.
#:
#: `object-store` already lists without reading, but it mints an Artifact per
#: key with a fixed facet set and a cadence-staleness state, so every past
#: day's report would render `stale` forever. Here the kind, id, state and
#: facets stay config declarations like every other s3-records source, so a
#: dated series can be a Run per `job@date` and collapse to its newest row.
OBJECT_FORMAT = "object"


#: `body: text` (with `format: object` only). The listing entry is still the
#: record, and the object's text is carried beside it as `detail["document"]`
#: so the entity page shows the report itself: an `s3://` evidence link is not
#: something a browser can open. Read through the same ETag cache as every
#: other body, so an unchanged report is not re-downloaded on each rebuild.
BODY_TEXT = "text"
#: `body: markdown`: carried exactly as `body: text` is, with the document's
#: `format` declared as markdown so the entity page renders it (headings,
#: tables, links) instead of showing the raw text. The rendering — raw HTML
#: off, http(s)/relative links only — is the renderer's, not this adapter's.
BODY_MARKDOWN = DOCUMENT_MARKDOWN
BODY_MODES = (BODY_TEXT, BODY_MARKDOWN)
#: The largest document carried whole; a longer one is cut at this many bytes
#: and says so (`truncated`), never silently shortened. Override per source
#: with `body_max_bytes`.
DEFAULT_BODY_MAX_BYTES = 512 * 1024
#: `window_days` (`WINDOW_DETAIL`): the source declares that a list of its
#: rows opens on its last N days, newest first, with every row one link away.
#: Carried on each row, the same way `pane` and `question` are: the rows
#: declare their own dashboard, so no menu or pane registry is edited.


def _with_document(ent: Entity, bucket: str, key: str, text_reader: TextReader,
                   max_bytes: int, body_mode: str = BODY_TEXT) -> tuple[Entity, bool]:
    """`ent` with its object's text attached, and whether it could be read.

    An unreadable body keeps the row (the listing says the report exists) and
    records the failure as a named source finding, so the page says "could not
    read" rather than showing an empty document (§5.5).
    """
    try:
        text = text_reader(bucket, key)
    except Exception as exc:  # noqa: BLE001 - surfaced as a finding, not swallowed
        finding: dict[str, object] = {"condition": f"unreadable ({type(exc).__name__})"}
        return replace(ent, detail={**ent.detail, "document_source": finding}), False
    raw = text.encode("utf-8")
    truncated = len(raw) > max_bytes
    if truncated:
        text = raw[:max_bytes].decode("utf-8", errors="ignore")
    doc: dict[str, object] = {
        "text": text, "bytes": len(raw), "truncated": truncated, "format": body_mode,
    }
    return replace(ent, detail={**ent.detail, DOCUMENT_DETAIL: doc}), True


def _older_than(stamp: str | None, cutoff: datetime) -> bool:
    """Whether an ISO stamp (date or datetime) is before `cutoff`. A missing
    or unparseable stamp is kept: absence of a date is not evidence of age."""
    if not stamp:
        return False
    try:
        ts = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    return ts < cutoff


def _listing_record(key: str, last_modified: str | None,
                    groups: dict[str, str]) -> dict[str, object]:
    """The one record a `format: object` key carries. Named groups win over
    the two listing fields only if a pattern names a group `key` or
    `last_modified`, which is the pattern author's explicit choice."""
    return {"key": key, "last_modified": last_modified, **groups}


def _failed(config: dict[str, object], missing: tuple[str, ...]) -> AdapterResult:
    return AdapterResult(
        claim_class=CLAIM_CLASS, fetched_at=now_iso(), name=config.get("_name", name),
        status=AdapterStatus.FAILED, unavailable=missing,
    )


def _resolve_kind(raw: object) -> Kind | None:
    if not raw:
        return None
    try:
        return Kind(str(raw))
    except ValueError:
        return None


def _project(
    body: object, fmt: str, config: dict[str, object],
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Turn one key's body into (records, body_root) per the declared shape.
    Thin wrapper over the shared grammar (`console/records_shape.py`) — this
    adapter's only job is picking the config keys off ITS config dict; the
    grammar itself is shared with the `s3-records` driver (§2.3).
    """
    if fmt == OBJECT_FORMAT:
        # A whole-body projection of the synthetic listing record.
        fmt = "json"
    if fmt == JSONL_FORMAT:
        # Already split into records; each line stands alone, so there is no
        # body root. `limit`/`order` bound the lines of ONE object, exactly as
        # they bound one CSV body's rows.
        limit_raw = config.get("limit")
        order_raw = config.get("order")
        limit: int | None = limit_raw if isinstance(limit_raw, int) else None
        order: str | None = str(order_raw) if isinstance(order_raw, str) else None
        return select(body, limit, order), {}
    records_path_raw = config.get("records_path")
    array_fields_raw = config.get("array_fields")
    group_field_raw = config.get("group_field")
    limit_raw2 = config.get("limit")
    order_raw2 = config.get("order")
    value_field_raw = config.get("value_field")
    records_path: str | None = (
        str(records_path_raw) if isinstance(records_path_raw, str) else None
    )
    array_fields: list[object] | None = (
        array_fields_raw if isinstance(array_fields_raw, list) else None
    )
    group_field: str | None = (
        str(group_field_raw) if isinstance(group_field_raw, str) else None
    )
    limit2: int | None = limit_raw2 if isinstance(limit_raw2, int) else None
    order2: str | None = str(order_raw2) if isinstance(order_raw2, str) else None
    # Pass value_field through as-is so project() can validate it; a non-str
    # value triggers the same error path as a misconfigured scalar value_field.
    return project(body, fmt, records_path, array_fields, group_field, limit2,
                   order2, value_field_raw)


def _one_entity(
    record: dict[str, object],
    body_root: dict[str, object],
    groups: dict[str, str],
    kind: Kind,
    key: str,
    bucket: str,
    source_label: str,
    last_modified: str | None,
    staleness_factor: float,
    cadence_seconds: float | None,
    now: datetime,
    config: dict[str, object],
) -> Entity | None:
    path_root: dict[str, object] = {**body_root, **record}
    context = flat_context(groups, body_root, record)

    id_template_raw = config.get(
        "id_template", "{" + "}{".join(groups) + "}" if groups else "")
    id_template: str = str(id_template_raw) if id_template_raw is not None else ""
    entity_id = resolve_id(id_template, context)
    if entity_id is None:
        return None

    as_of_field_raw = config.get("as_of_field")
    as_of_field: str | None = (
        str(as_of_field_raw) if isinstance(as_of_field_raw, str) else None
    )
    as_of: str | None
    if as_of_field:
        path_val = get_path(path_root, as_of_field)
        as_of = str(path_val) if path_val is not None else last_modified
    else:
        as_of = last_modified

    evidence_template_raw = config.get("evidence_template")
    evidence_template: str | None = (
        str(evidence_template_raw) if isinstance(evidence_template_raw, str) else None
    )
    evidence = (
        evidence_template.format(**context) if evidence_template
        else f"s3://{bucket}/{key}"
    )

    state = resolve_state(
        kind, config.get("state_field"), config.get("state_default"),
        config.get("state_map"), path_root, as_of, cadence_seconds,
        staleness_factor, now,
    )

    fields_out = build_fields(path_root, config.get("fields"), config.get("question"))

    # Facets are what §2.2 filters on uniformly across the whole index, so they
    # are a different thing from declared `fields` (§5.8), which are rendered.
    # Folded in from `object-store-records` during the I79 consolidation — it
    # was that adapter's second real capability, alongside its explicit key
    # list. The grammar (path facets, spelled-out `{path:}`, and literal
    # `{value:}` facets that stamp a source's own identity on every record)
    # lives in `records_shape.resolve_facets`, shared with the driver (§2.3).
    facets = resolve_facets(config.get("facets"), path_root)

    detail: dict[str, object] = {"fields": fields_out, "key": key}
    label_template_raw = config.get("label_template")
    label_template: str | None = (
        str(label_template_raw) if isinstance(label_template_raw, str) else None
    )
    job_label_raw = config.get("job_label")
    if label_template_raw or job_label_raw:
        # A row's reader-facing name (`label_template`, with `date_fields`
        # for dates the key does not spell, such as a cycle's next day). The
        # id stays the source's identifier and the URL; only what a list and
        # the entity page SHOW changes. Unresolvable: the row keeps its id.
        # `job_label` names the run's job the same way, for the folded row a
        # run list shows per job (alpha-engine-config-I11805).
        dates = resolve_dates(config.get("date_fields"), {**context, **path_root})
        job_label: str | None = None
        if isinstance(job_label_raw, dict):
            # One adapter minting several jobs names each by its job id (the
            # id before `@`); a job the map does not name keeps its id.
            mapped_jl = job_label_raw.get(entity_id.split("@", 1)[0])
            job_label = str(mapped_jl) if isinstance(mapped_jl, str) else None
        elif isinstance(job_label_raw, str):
            job_label = job_label_raw
        for template, slot in (
            (label_template, LABEL_DETAIL), (job_label, JOB_LABEL_DETAIL)
        ):
            if not template:
                continue
            resolved_name = (
                resolve_label(template, context, dates) if dates is not None else None
            )
            if resolved_name is not None:
                detail[slot] = resolved_name

    return Entity(
        kind=kind,
        id=entity_id,
        state=state,
        provenance=Provenance(source=source_label, as_of=as_of, evidence=evidence),
        facets=facets,
        detail=detail,
    )


def _valid_job_label(job_label: object) -> bool:
    """A `job_label` is a non-blank format string, or a non-empty map from a
    job id (the id before `@`) to one."""
    def _ok(value: object) -> bool:
        return isinstance(value, str) and bool(value.strip())
    if isinstance(job_label, dict):
        return bool(job_label) and all(
            _ok(k) and isinstance(k, str) and "@" not in k and _ok(v)
            for k, v in job_label.items()
        )
    return _ok(job_label)


def _default_s3() -> tuple[StoreLister | None, BodyReader | None, TextReader | None]:
    """boto3-backed lister, body reader and text reader when the optional AWS
    extra is installed."""
    try:
        import boto3  # pyright: ignore[reportMissingModuleSource] — optional aws extra; not installed in CI
        from botocore.exceptions import BotoCoreError, ClientError  # pyright: ignore[reportMissingModuleSource] — optional aws extra; not installed in CI
    except ImportError:
        return None, None, None

    def lister(bucket: str, prefix: str) -> list[StoredObject]:
        client = _aws_client("s3")
        out: list[StoredObject] = []
        tags: dict[str, str | None] = {}
        token: str | None = None
        while True:
            kwargs: dict[str, object] = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = client.list_objects_v2(**kwargs)
            for obj in page.get("Contents") or []:
                obj_key = obj.get("Key") or ""
                lm = obj.get("LastModified")
                stamp: str | None = (
                    lm.isoformat() if hasattr(lm, "isoformat") else (str(lm) if lm else None)
                )
                out.append((obj_key, stamp))
                tags[obj_key] = listing_tag(obj)
            if not page.get("IsTruncated"):
                break
            token_raw = page.get("NextContinuationToken")
            token = str(token_raw) if token_raw is not None else None
        # Only a COMPLETE listing reaches here (a failed page raises), so a key
        # it omits is gone and its cached body is dropped with it.
        BODY_CACHE.observe_listing(bucket, prefix, tags)
        return out

    def raw_bytes(bucket: str, key: str) -> bytes:
        client = _aws_client("s3")

        def get() -> tuple[bytes, str | None]:
            resp = client.get_object(Bucket=bucket, Key=key)
            return resp["Body"].read(), response_tag(resp)

        try:
            # An unchanged ETag since the last listing reuses the last body.
            return BODY_CACHE.read(bucket, key, get)
        except (BotoCoreError, ClientError):
            raise

    def reader(bucket: str, key: str) -> object:
        raw = raw_bytes(bucket, key)
        if key.endswith(".csv"):
            return raw.decode("utf-8")
        return json.loads(raw.decode("utf-8"))

    def text_reader(bucket: str, key: str) -> str:
        return raw_bytes(bucket, key).decode("utf-8")

    return lister, reader, text_reader
