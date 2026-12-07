"""The `records` source SHAPE — read once, used at two layers (§2.3).

A body's fan-out grammar — whole-body / list-of-dicts `records_path` (or a
top-level array, `records_path: "$"`) /
grouped `*` fan-out with `group_field` / parallel `array_fields` / CSV rows —
plus per-record id minting (`id_template`), declared-field extraction
(`fields`, §5.8) and domain-state resolution (`state_field`/`state_map`,
`console-policy.md`'s "otherwise the value itself" convention) is ONE grammar
with two callers:

- `console/adapters/s3_records.py` (**adapter** direction): the console's own
  config names a whole prefix to enumerate; many keys, many bodies.
- `console/drivers/s3_records.py` (**driver** direction, `nousergon-console#98`):
  one descriptor names one document; one body.

Both callers read the identical grammar on the identical body shape, so this
module is the ONE place it is implemented. Forking it — writing the grammar a
second time inside the driver because it "is just a document read, not a
prefix scan" — is exactly the §2.3 defect this module's own PR history exists
to avoid (`nousergon-console#79`'s adapter consolidation, one layer up).

Everything here is pure: no I/O, no AWS, no config resolution. Both callers
own their own source access (listing a prefix vs. reading one declared
document) and pass this module a parsed JSON/CSV body plus the shape's own
declared knobs.
"""
from __future__ import annotations

import csv
import io
import json
from datetime import date, datetime, timedelta, timezone
from collections.abc import Mapping
from typing import TypeAlias, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .model.kinds import COMPONENT_STATE_KINDS, Kind, State

# A JSON-compatible scalar value (the leaves of any JSON tree).
JsonScalar: TypeAlias = str | int | float | bool | None
# A JSON-compatible value: scalars, objects, and arrays thereof.
# The list / dict arms reference JsonValue itself, so we spell them out one
# level deep and annotate the recursive positions with object — basedpyright's
# recursive TypeAlias support requires Python 3.12 `type` syntax, which we
# cannot use at our declared floor of 3.11.  `object` at the leaves is safe
# because every actual JSON value satisfies it and every consumer narrows with
# isinstance before using the value.
JsonValue: TypeAlias = JsonScalar | list[object] | dict[str, object]


def get_path(obj: object, path: str) -> object:
    """Dotted-path lookup: `a.b.c` -> obj[a][b][c]. None on any missing hop."""
    cur: object = obj
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


#: `records_path` value naming the body itself as the record list: a top-level
#: JSON array of objects, one record per item. `$` is the JSONPath root; no
#: dotted key can collide with it (`get_path` would look up a key named `$`).
ROOT_RECORDS_PATH = "$"


class RecordsSelectorError(ValueError):
    """A declared `limit`/`order` selector that cannot be honoured.

    A subclass of ValueError so both callers' existing "this body did not
    match its declared shape" handling still catches it, while a caller that
    wants to say *the SELECTOR is wrong, not the body* can tell them apart.
    """


def select(records: list[dict[str, object]], limit: object, order: object) -> list[dict[str, object]]:
    """Bound a fan-out to `limit` records from one declared end (§2.3).

    `alpha-engine-config-I9618`. Without this, a `records` source over a
    growing series mints one entity per record forever: `eod_pnl.csv` is 120
    trading sessions today and grows ~250/year, and every one of them would
    become a permanent console entity. A binding that cannot say *how many*
    and *which end* is not bindable at all.

    `order` is REQUIRED whenever `limit` is set, and has no default. Which end
    of a series a bounded window keeps is not inferable from the fact that it
    is bounded — a `limit: 30` that silently took the OLDEST 30 sessions would
    publish a number that is true about a window nobody asked for, which is
    the failure mode `console-policy.md`'s row contract exists to prevent. So
    it is declared, and its absence RAISES rather than picking one.

    - `order: "last"`  — the final `limit` records (a trailing window).
    - `order: "first"` — the leading `limit` records.

    Absent `limit`, the records pass through untouched: the unbounded fan-out
    stays the default for the bodies that are legitimately fixed-size (a
    report card's tiles, a leaderboard's arms).
    """
    if limit is None:
        if order is not None:
            raise RecordsSelectorError(
                f"`order: {order!r}` declared without a `limit` — an order on "
                f"an unbounded fan-out selects nothing and is a typo, not a "
                f"no-op"
            )
        return records
    try:
        n = int(limit)  # pyright: ignore[reportArgumentType]  # limit is a raw config scalar; int() is the intended narrowing gate
    except (TypeError, ValueError):
        raise RecordsSelectorError(f"`limit` must be an integer, got {limit!r}") from None
    if n <= 0:
        raise RecordsSelectorError(
            f"`limit` must be a positive integer, got {n} — a binding that "
            f"declares zero records is a binding that should not be declared"
        )
    if order is None:
        raise RecordsSelectorError(
            "`limit` requires an explicit `order` of 'last' or 'first' — which "
            "end of the series a bounded window keeps is declared, never guessed"
        )
    if order not in ("last", "first"):
        raise RecordsSelectorError(
            f"`order` must be 'last' or 'first', got {order!r}"
        )
    return records[-n:] if order == "last" else records[:n]


def project(body: str | bytes | dict[str, object] | list[object],
            fmt: str,
            records_path: str | None,
            array_fields: list[str] | None,
            group_field: str | None,
            limit: object = None,
            order: object = None,
            value_field: str | None = None,
            ) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Turn one body into (records, body_root) per the declared shape.

    `limit`/`order` bound the fan-out — see `select`. They are applied HERE,
    inside the one grammar both the adapter and the driver read, so neither
    caller can end up with a different notion of what a bounded window is
    (§2.3). A caller that omits them gets the unbounded behaviour it had.

    `value_field` applies only under a `*` in `records_path`: it names the
    field a SCALAR reached there is carried under, so a dict of plain values
    (``{"positions": {"ANF": 255}}`` with ``positions.*``, ``group_field:
    symbol``, ``value_field: shares``) fans out to one record per key. Without
    it a scalar is skipped, as before, because nothing names its field.

    ``body_root`` is what field paths resolve against for whole-body /
    body-level fields; each record is merged on top of it per-entity (record
    wins on key collision) so a per-record field and a body-level field are
    both reachable through the same ``path`` syntax.

    Raises `TypeError`/`ValueError`/`KeyError` on a body that does not match
    its declared shape — the caller's job to turn that into a per-key/per-
    binding finding rather than a crash that empties everything else it reads
    (§2.3).
    """
    if fmt == "csv":
        text = body if isinstance(body, str) else body.decode("utf-8")  # pyright: ignore[reportAttributeAccessIssue]  # body is str|bytes here; bytes has .decode
        rows: list[dict[str, object]] = list(csv.DictReader(io.StringIO(text)))
        return select(rows, limit, order), {}

    parsed: object = json.loads(body) if isinstance(body, (str, bytes)) else body
    if records_path == ROOT_RECORDS_PATH:
        # The body itself is the record list (a top-level JSON array, e.g. a
        # producer's `metrics.json` of MetricRecords). Declared, never
        # inferred: a whole-body source whose producer starts writing a list
        # still fails loud below rather than silently fanning out. There is
        # no enclosing object, so body-level fields resolve against nothing.
        if not isinstance(parsed, list):
            raise TypeError(
                f"records_path {ROOT_RECORDS_PATH!r} needs a top-level JSON array"
            )
        return select([r for r in parsed if isinstance(r, dict)],
                      limit, order), {}
    if not isinstance(parsed, dict):
        if isinstance(parsed, list):
            raise TypeError(
                "records body is a top-level JSON array; declare "
                f"records_path: {ROOT_RECORDS_PATH!r} to read one record per item"
            )
        raise TypeError("records body must be a JSON object")

    if records_path:
        parts = str(records_path).split(".")
        if "*" in parts:
            if value_field is not None and not (
                    isinstance(value_field, str) and value_field):
                raise TypeError("value_field must be a non-empty string")
            return select(_explode_grouped(parsed, parts, group_field, value_field),
                          limit, order), parsed
        raw_list = get_path(parsed, records_path)
        if not isinstance(raw_list, list):
            raise TypeError(f"records_path {records_path!r} is not a list")
        return select([r for r in raw_list if isinstance(r, dict)],
                      limit, order), parsed
    if array_fields:
        arrays = [parsed.get(f) for f in array_fields]
        if any(not isinstance(a, list) for a in arrays):
            raise TypeError("array_fields must all name JSON arrays")
        rows2: list[dict[str, object]] = [
            {field: cast(list[object], values)[i]
             for field, values in zip(array_fields, arrays)}
            for i in range(min(len(cast(list[object], a)) for a in arrays))
        ]
        return select(rows2, limit, order), parsed
    # Whole-body mode: the object IS the one record. A `limit` here is a
    # declaration about a fan-out that does not exist, so it still validates
    # (and still raises on a malformed selector) rather than being ignored.
    return select([{}], limit, order), parsed


def parse_jsonl(body: str | bytes) -> tuple[list[dict[str, object]], int]:
    """Split a JSON Lines body into `(records, malformed)`.

    Every non-blank line must be one JSON OBJECT. A line that does not parse,
    or parses to anything but an object, is skipped and counted, never
    raised: one torn or foreign line in a log of hundreds is a finding about
    that line, and failing the whole body would hide every good line beside
    it (§2.3). Blank lines (a trailing newline, a delimiter) are not records
    and are not counted.
    """
    text = body if isinstance(body, str) else bytes(body).decode("utf-8")
    records: list[dict[str, object]] = []
    malformed = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            parsed: object = json.loads(line)
        except ValueError:
            malformed += 1
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
        else:
            malformed += 1
    return records, malformed


def _explode_grouped(cur: dict[str, object], parts: list[str],
                      group_field: str | None,
                      value_field: str | None = None) -> list[dict[str, object]]:
    """Resolve a `records_path` containing a `*` segment. `*` iterates a
    dict's keys — rather than indexing a named key like every other segment —
    injecting each key under `group_field` into every record reached beneath
    it. The terminal value may be a list (each dict item becomes one record)
    or a dict (a dict-of-records: each VALUE becomes one record, its key
    injected the same way `*` injects one mid-path) — both are "a dict names
    several records" at different depths, so one walk covers both. With
    `value_field`, a scalar terminal reached under a `*` becomes the record
    ``{value_field: scalar}`` (a dict of plain values, one record per key)."""
    out: list[dict[str, object]] = []
    _walk_grouped(cur, parts, group_field, out, value_field)
    return out


def _walk_grouped(cur: object, parts: list[str], group_field: str | None,
                   out: list[dict[str, object]], value_field: str | None = None,
                   under_star: bool = False) -> None:
    if not parts:
        if isinstance(cur, dict):
            out.append(cur)
        elif isinstance(cur, list):
            out.extend(item for item in cur if isinstance(item, dict))
        elif value_field and under_star:
            out.append({value_field: cur})
        return
    part, rest = parts[0], parts[1:]
    if part == "*":
        if not isinstance(cur, dict):
            return
        for key, value in cur.items():
            before = len(out)
            _walk_grouped(value, rest, group_field, out, value_field, True)
            for rec in out[before:]:
                rec.setdefault(group_field or "group", key)
        return
    if isinstance(cur, dict) and part in cur:
        _walk_grouped(cur[part], rest, group_field, out, value_field, under_star)


def flat_context(groups: dict[str, str], body_root: dict[str, object],
                 record: dict[str, object]) -> dict[str, object]:
    """The scalar namespace `id_template`/`evidence_template` format against:
    key-pattern capture groups, then body-level scalars, then record scalars
    (record wins on collision — the same precedence `project`'s merged
    ``path_root`` uses for field lookups)."""
    return {
        **groups,
        **{k: v for k, v in body_root.items() if not isinstance(v, (dict, list))},
        **{k: v for k, v in record.items() if not isinstance(v, (dict, list))},
    }


def resolve_id(id_template: str, context: dict[str, object]) -> str | None:
    """Mint one entity id from the declared template. None on a template
    naming a field this record/body does not carry, or an empty result —
    both render as "no entity for this record", never a crash."""
    if not id_template:
        return None
    try:
        entity_id = str(id_template).format(**context)
    except (KeyError, IndexError):
        return None
    return entity_id or None


def valid_date_fields(date_fields: object) -> bool:
    """Whether a `date_fields` declaration has the one shape it may have:
    ``{name: {path: <dotted path>, offset_days: <int, default 0>}}``."""
    if not isinstance(date_fields, dict):
        return False
    for name, spec in date_fields.items():
        if not isinstance(name, str) or not name or not isinstance(spec, dict):
            return False
        if not isinstance(spec.get("path"), str) or not spec["path"]:
            return False
        offset = spec.get("offset_days", 0)
        if isinstance(offset, bool) or not isinstance(offset, int):
            return False
        if set(spec) - {"path", "offset_days"}:
            return False
    return True


def resolve_dates(date_fields: dict[str, dict[str, object]] | None,
                  path_root: dict[str, object]) -> dict[str, date] | None:
    """Each declared date field as a `datetime.date`, shifted by its
    ``offset_days``: what a label template formats with a ``strftime`` spec
    (``{published:%a %-m/%-d}``). The value at ``path`` is an ISO date or
    timestamp; only its date part is read. None when any declared field is
    absent or not a date, so a label never renders half-resolved."""
    out: dict[str, date] = {}
    for name, spec in (date_fields or {}).items():
        raw = get_path(path_root, str(spec["path"]))
        if raw is None:
            return None
        try:
            day = date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None
        offset = spec.get("offset_days", 0)
        out[name] = day + timedelta(days=int(offset) if isinstance(offset, int) else 0)
    return out


def resolve_label(label_template: str, context: dict[str, object],
                  dates: dict[str, date]) -> str | None:
    """A row's human-readable label from the declared template, formatted
    against the same scalar context as `id_template` plus the declared date
    fields (a declared date wins a name collision: the author named it).
    None on a missing name, a format spec the value cannot take, or an empty
    result; the row then shows its id, which is never wrong, only terse."""
    merged: dict[str, object] = {**context, **dates}
    try:
        label = str(label_template).format(**merged)
    except (KeyError, IndexError, ValueError, TypeError):
        return None
    return label.strip() or None


def _is_count(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _count_text(v: float) -> str:
    """A count as written: a whole number exactly (``:g`` keeps six significant
    digits, so 1000001 read ``1e+06``), anything else to 15 significant."""
    if isinstance(v, int) or (isinstance(v, float) and v.is_integer()):
        return str(int(v))
    return f"{v:.15g}"


def format_shape(value: object, spec: dict[str, object]) -> object:
    """A structured value folded into ONE line of text, from its shape alone.

    A declared field's `format` (with `render: text`) reads a mapping or a list
    the source already carries and writes it the way a reader scans it, rather
    than as a Python repr. Nothing here knows what the labels mean (§5.8):

    - ``counts``: a mapping of label to number, in the source's own order,
      becomes ``"A: 4, B: 3 · total 7"``. A zero or null count is omitted,
      because the total already says how many there were; nothing non-zero
      is ``"total 0"``.
    - ``grouped``: a list of mappings becomes ``"A: x, y; B: z"``, grouped by
      the ``group_by`` key and listing each item's ``item`` key (a key, or a
      list of keys where the first present one wins). Groups follow
      ``group_order`` when declared, then first appearance. An empty list is
      ``"none"``. A URL item is linked by the page like any other text.

    - ``length``: a list or a mapping becomes the NUMBER of its members, so a
      count the source carries only as a list (a reconciliation's
      ``discrepancies``) can be shown as a number; an empty list is ``0``.
      Declare it with ``render: count`` and a unit.

    - ``cents``: an integer count of cents becomes the same amount in whole
      currency units (``123456`` -> ``1234.56``), so a ledger that stores
      exact cents reads as money. Declare it with a currency ``unit``.
    - ``pairs``: a list of mappings becomes ``"a: x · b: y"``, each item's
      ``key`` key then its ``value`` key; ``value_format: cents`` writes each
      value as money (a journal entry's postings). An empty list is ``"none"``.
    - ``day``: an ISO timestamp becomes the calendar DATE it fell on in the
      declared ``tz`` (an IANA zone, default UTC), written with
      ``date_format`` (a ``strftime`` spec, default ISO). A bare ISO date is
      already a calendar date and is only reformatted. A list of mappings
      takes each item's ``item`` key and keeps the EARLIEST instant, so a
      document that carries only per-order stamps still names the day its
      first order went out. ``2026-11-09T16:36:45Z`` with
      ``tz: America/New_York`` and ``date_format: "%a %m-%d"`` is
      ``"Mon 11-09"``.

    A value of the wrong shape, or an unknown `format`, is returned unchanged,
    so it still renders as itself rather than vanishing. A null never reaches
    here: `absent` (or the page's own "no value") is what a null renders as.
    """
    fmt = spec.get("format")
    if fmt == "day":
        return _day(value, spec)
    if fmt == "length" and isinstance(value, (list, dict)):
        return len(value)
    if fmt == "cents" and _is_int(value):
        return _cents(value)
    if fmt == "pairs" and isinstance(value, list):
        if not value:
            return "none"
        key, val = str(spec.get("key", "key")), str(spec.get("value", "value"))
        money = spec.get("value_format") == "cents"
        parts: list[str] = []
        for row in value:
            if not isinstance(row, dict):
                parts.append(str(row))
                continue
            v = row.get(val)
            text = f"{_cents(v):,.2f}" if money and _is_int(v) else str(v)
            parts.append(f"{row.get(key)}: {text}")
        return " · ".join(parts)
    if fmt == "counts" and isinstance(value, dict):
        count_parts = [
            f"{k}: {_count_text(v)}"
            for k, v in value.items()
            if _is_count(v) and isinstance(v, (int, float)) and v != 0
        ]
        total = sum(
            v for v in value.values()
            if _is_count(v) and isinstance(v, (int, float))
        )
        return " · ".join(
            p for p in (", ".join(count_parts), f"total {_count_text(total)}") if p
        )
    if fmt == "grouped" and isinstance(value, list):
        if not value:
            return "none"
        group_by = str(spec.get("group_by", "group"))
        item_keys_raw = spec.get("item", "id")
        item_keys: list[str] = (
            [item_keys_raw] if isinstance(item_keys_raw, str) else list(item_keys_raw)  # pyright: ignore[reportArgumentType]  # item_keys_raw is list[str] from config when not str
        )
        groups: dict[str, list[str]] = {
            str(g): [] for g in (spec.get("group_order") or [])}
        for row in value:
            if not isinstance(row, dict):
                groups.setdefault("?", []).append(str(row))
                continue
            item = next(
                (row[k] for k in item_keys if row.get(k) not in (None, "")),
                None,
            )
            groups.setdefault(str(row.get(group_by)), []).append(
                "?" if item is None else str(item))
        return "; ".join(f"{g}: {', '.join(items)}" for g, items in groups.items() if items)
    return value


def build_fields(path_root: dict[str, object],
                 fields_config: dict[str, dict[str, object]] | None,
                 question: str | None) -> dict[str, dict[str, object]]:
    """Declared-field extraction (§5.8): `{field_name: {path, unit, baseline,
    render}}` resolved against the merged record+body structure. `question`
    (`console-policy.md` §4.4) is carried through as a synthetic `text`
    field, matching every other adapter/driver that reads this shape."""
    fields_out: dict[str, dict[str, object]] = {}
    if question:
        fields_out["question"] = {"value": str(question), "render": "text"}
    for fname, spec in (fields_config or {}).items():
        # `path` defaults to the field's own name (nousergon-console#79): the
        # overwhelmingly common case is a field named after the key it reads.
        # A LIST of paths is an ordered fallback: the first non-null wins.
        val: object = _first_present(path_root, spec.get("path", fname))
        override = _override(path_root, spec.get("overrides"))
        if override is not None:
            val = override
        elif val is None and spec.get("absent") is not None:
            val = str(spec["absent"])
        elif spec.get("format") is not None:
            val = format_shape(val, spec)
        entry: dict[str, object] = {"value": val, "render": spec.get("render", "value")}
        if spec.get("unit") is not None:
            entry["unit"] = spec["unit"]
        if "baseline" in spec:
            entry["baseline"] = spec["baseline"]
        if spec.get("of"):
            # A part-of-whole pairing (alpha-engine-config-I11805): this field
            # is measured against the named sibling, e.g. spend `of` budget.
            entry["of"] = str(spec["of"])
        fields_out[fname] = entry
    return fields_out


def resolve_facets(facets_config: dict[str, object] | None,
                   path_root: dict[str, object]) -> dict[str, str]:
    """Facets (§2.2) for one record, from the declared `facets` map.

    Three declaration shapes, one rule each:

    - ``name: "a.b"`` — a dotted path read off the merged record+body. The
      original form; unchanged.
    - ``name: {path: "a.b"}`` — the same, spelled out.
    - ``name: {value: "…"}`` — a LITERAL stamped on every record this source
      mints, regardless of the record. This is the form for a facet that is
      the SOURCE's identity rather than a per-record fact: `alpha-engine-config-
      I9926` review B3 measured a board whose rows carried ten distinct values
      of the field that looked like its identity, so a path facet split one
      board into ten filtered pages and hid the rows whose provenance was
      elsewhere — including the UNREPORTED rows the board exists to show. No
      field was constant across the rows; the identity belonged to the
      adapter, and only a literal can say so.

    - ``name: {path: "a.b", map: {raw: facet_value, ...}}`` — a path facet
      whose value is TRANSLATED through a declared map, and omitted when the
      record's value is not a key of it. This is the form for putting a
      declared SUBSET of one source's records on a pane: a board of 767
      clause rows whose seven phase-1 run clauses and three standing streaks
      grade a dashboard's dated milestones (`unit_id` ``phase1`` /
      ``standing``) can stamp ``pane`` on exactly those rows, from the one
      source that already mints them. A second adapter over the same key
      would mint the same ids with different declared fields, which the
      index reads as an equal-rank conflict and renders DEGRADED (§2.5); a
      literal would bury the pane under every row. An unmapped value is
      omitted, never passed through, because a facet the map did not name
      is not a fact the declaration made.

    A path facet whose path resolves to nothing is OMITTED rather than written
    as an empty string — an absent facet and a facet whose value is "" filter
    differently, and inventing the second is a fabricated fact. A literal is
    never omitted; ``{value: null}`` is the one way to declare a facet and
    give it nothing, and it is refused rather than silently dropped, because
    that is a config typo and not a fact about any record. The same refusal
    applies to ``{path: null}`` (or any non-string ``path``): ``str(None)``
    would look up the key ``"None"`` and can wrong-stamp a facet from a
    coincidental field of that name — a typo, not an absent fact.

    One function, two callers (the `s3-records` adapter and driver), per §2.3
    — the same reason the rest of this module exists.
    """
    facets: dict[str, str] = {}
    for facet_name, spec in (facets_config or {}).items():
        value_map: dict[str, str] | None = None
        if isinstance(spec, dict):
            if "map" in spec:
                value_map = _facet_value_map(facet_name, spec)
            if "value" in spec and "path" in spec:
                raise ValueError(
                    f"facet {facet_name!r} declares both `value` and `path` — a "
                    f"literal and a lookup cannot both be the answer"
                )
            if "value" in spec:
                if spec["value"] is None:
                    raise ValueError(
                        f"facet {facet_name!r} declares `value: null` — a literal "
                        f"facet with no value is a typo, not an absent fact"
                    )
                facets[str(facet_name)] = str(spec["value"])
                continue
            if "path" not in spec:
                raise ValueError(
                    f"facet {facet_name!r} is a mapping with neither `path` nor "
                    f"`value` ({sorted(spec)!r})"
                )
            path: object = spec["path"]
        else:
            path = spec
        if not isinstance(path, str):
            if path is None:
                raise ValueError(
                    f"facet {facet_name!r} declares `path: null` — a path "
                    f"facet with no path is a typo, not an absent fact"
                )
            raise ValueError(
                f"facet {facet_name!r} declares a non-string `path` "
                f"({type(path).__name__}) — a path facet must name a string"
            )
        value = get_path(path_root, path)
        if value is None:
            continue
        if value_map is None:
            facets[str(facet_name)] = str(value)
        elif str(value) in value_map:
            facets[str(facet_name)] = value_map[str(value)]
    return facets


def _facet_value_map(facet_name: object, spec: dict[str, object]) -> dict[str, str]:
    """The declared `map` of a path facet, validated — or a refusal.

    Refused rather than ignored: `map` beside a literal `value` (a literal is
    never looked up, so there is nothing to translate), a `map` that is not a
    non-empty mapping, and a map entry whose target is null or empty (the same
    typo class as `{value: null}` — it would stamp a facet with no value).
    """
    if "value" in spec:
        raise ValueError(
            f"facet {facet_name!r} declares `map` beside a literal `value` — a "
            f"literal is never looked up, so there is nothing to translate"
        )
    raw = spec["map"]
    if not isinstance(raw, dict) or not raw:
        raise ValueError(
            f"facet {facet_name!r} declares `map` that is not a non-empty "
            f"mapping of record value -> facet value"
        )
    out: dict[str, str] = {}
    for key, target in raw.items():
        if target is None or str(target) == "":
            raise ValueError(
                f"facet {facet_name!r} maps {key!r} to an empty value — a "
                f"mapped facet with no value is a typo, not an absent fact"
            )
        out[str(key)] = str(target)
    return out


def _first_present(path_root: dict[str, object], state_field: object) -> object:
    """The state value at `state_field`, which is one path or an ordered LIST
    of paths: the first path carrying a non-null value wins.

    The list form exists for a source that publishes its own resolved
    disposition beside its raw verdict (alpha-engine-config-I12859): the
    freshness monitor writes `console_state: DISABLED` on a row a recorded
    ruling declared off, and `state: stale` on every row, so
    `[console_state, state]` renders the declaration where one exists and
    the raw verdict everywhere else. A single string behaves exactly as before.
    """
    if not state_field:
        return None
    paths = state_field if isinstance(state_field, (list, tuple)) else (state_field,)
    for path in paths:
        value = get_path(path_root, str(path))
        if value is not None:
            return value
    return None


def resolve_state(
    kind: Kind,
    state_field: str | list[str] | None,
    state_default: object,
    state_map: dict[str, object] | None,
    path_root: dict[str, object],
    as_of: str | None,
    cadence_seconds: float | None,
    staleness_factor: float,
    now: datetime,
) -> State | str:
    """§5.1: Component/Run resolve to one of the thirteen-state closed
    vocabulary; every other kind carries the source's own value verbatim.

    ``state_map`` translates the source's own vocabulary
    (``{"passed": "HEALTHY"}``) into the thirteen. The three not-computable
    outcomes stay three facts (§5.5): no value at all is `UNREPORTED`, a
    value nothing can interpret is `DEGRADED` (a finding, not a crash), and a
    `state_map` entry naming a state that does not exist is also `DEGRADED`
    — a typo in the map must never read as healthy.
    """
    raw: object = _first_present(path_root, state_field)
    if raw is None:
        raw = state_default

    if kind in COMPONENT_STATE_KINDS:
        if raw is None:
            return State.UNREPORTED
        mapped = (state_map or {}).get(str(raw))
        if mapped is not None:
            try:
                return State[str(mapped).upper()]
            except KeyError:
                return State.DEGRADED
        try:
            return State[str(raw).upper()]
        except KeyError:
            return State.DEGRADED

    if raw is not None:
        return str(raw)

    # No domain state declared — freshness relative to a declared cadence
    # renders the value itself (§5.1's second half); the three not-computable
    # cases stay three facts (§5.5) rather than collapsing into one token.
    if as_of is None:
        return "no-freshness-stamp"
    if cadence_seconds is None:
        return "no-cadence-declared"
    try:
        ts = datetime.fromisoformat(str(as_of).replace("Z", "+00:00"))
    except ValueError:
        return "unreadable"
    age = (now - ts).total_seconds()
    return "fresh" if age <= cadence_seconds * staleness_factor else "stale"


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _cents(v: object) -> float:
    """Exact cents to currency units: Decimal, so 10 cents is 0.1, never 0.1000000001."""
    from decimal import Decimal
    return float(Decimal(v))  # pyright: ignore[reportArgumentType]  # v is int at all call sites (guarded by _is_int); Decimal(int) is valid


def _instant(raw: object) -> datetime | date | None:
    """An ISO timestamp as an aware datetime (naive reads as UTC), a bare ISO
    date as a date, anything else None."""
    if not isinstance(raw, str) or not raw:
        return None
    text = raw.strip()
    if len(text) == 10:
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    try:
        ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


def _day(value: object, spec: Mapping[str, object]) -> object:
    """`format: day` (see `format_shape`). Unchanged when nothing parses or
    the zone is unknown, so a malformed stamp still renders as itself."""
    try:
        zone = ZoneInfo(str(spec.get("tz") or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return value
    found: datetime | date | None
    original = value
    if isinstance(value, list):
        item = str(spec.get("item", "at"))
        stamps = [_instant(cast(dict[str, object], row).get(item))
                  for row in value if isinstance(row, dict)]
        moments = [t for t in stamps if isinstance(t, datetime)]
        days = [t for t in stamps if t is not None]
        found = min(moments) if moments else (min(days) if days else None)
    else:
        found = _instant(value)
    if found is None:
        return original
    day = found.astimezone(zone).date() if isinstance(found, datetime) else found
    try:
        return day.strftime(str(spec.get("date_format") or "%Y-%m-%d"))
    except ValueError:
        return day.isoformat()


def _is_empty(v: object) -> bool:
    if v is None or v == "":
        return True
    if isinstance(v, (list, dict)):
        return len(v) == 0
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0


def _override(path_root: Mapping[str, object], overrides: object) -> str | None:
    """A field's declared `overrides`: an ordered list of
    ``{path, empty: true | equals: <value or list>, text}``; the FIRST entry
    whose condition holds replaces the field's value with its `text`.

    It exists so a value that would be read as one fact is shown as the fact
    the source says it is: a trading session that placed no orders still
    carries the date it ran, and without this the page would label that date
    a trading day (``{path: summary.n_orders, empty: true, text: held}``).
    ``empty`` matches null, ``""``, ``0`` and an empty list or mapping;
    ``equals`` compares as text. An entry naming no condition never matches.
    """
    if not isinstance(overrides, list):
        return None
    for raw in overrides:
        if not isinstance(raw, dict):
            continue
        entry: dict[str, object] = raw
        text = entry.get("text")
        if text is None:
            continue
        v: object = get_path(path_root, str(entry.get("path", "")))
        if entry.get("empty") is True and _is_empty(v):
            return str(text)
        if "equals" in entry:
            want = entry["equals"]
            wanted: list[object] = cast(list[object], want) if isinstance(want, list) else [want]
            if v is not None and str(v) in {str(w) for w in wanted}:
                return str(text)
    return None
