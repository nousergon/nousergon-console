"""checks-envelope adapter — Component state from fleet check-result envelopes.

Reads an object-store prefix of ``…/<check_id>/latest.json`` envelopes and maps
each body onto a Component entity carrying the §5.1 four-field row contract
(state · source · as-of · evidence). The envelope shape is the one every
scheduled fleet check publishes:

    { "schema_version": 1,
      "check_id":  "<id>",
      "label":     "…",
      "ran_at":    "ISO-8601",
      "status":    "ok" | "attention" | "error",
      "summary":   "…",
      "cadence_minutes": <int>,
      "valid_until": "ISO-8601", # optional; past it the record is MISSED
      "deep_link": "…",          # optional
      "findings":  […] }

Why a dedicated adapter rather than ``object-store`` plus config: the generic
object-store adapter projects **keys → Artifact entities** and derives
staleness from last-modified alone. The checks envelope carries its own
``status``, ``ran_at`` and ``cadence_minutes`` inside the body, and the entity
kind that must render is **Component** (the check *is* the component's
reporting row), not Artifact. Parsing the body is a different projection, so
it is a different adapter (§2.3 — one source shape per adapter).

``check_id`` is the source-assigned identifier and is used verbatim as the
component id (§3.6 one-namespace). The adapter never mints slugs.

Hermetic: listing and body-reading are two injectable callables so tests run
over recorded fixtures with no live bucket (groom-sweep §8.1).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

from ..model.entity import Edge, Entity, Provenance
from ..index.build import now_iso
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass
from ..model.kinds import Kind, State
from ..aws import client as _aws_client
from ..s3_body_cache import BODY_CACHE, listing_tag, response_tag
from ..freshness import freshness as _artifact_freshness

#: A check-result envelope is an OBSERVATION (§2.5): it says what actually ran
#: and when. It may never produce DISABLED/DEPRECATED/RETIRED — telemetry
#: structurally cannot tell a decision from a defect (§8.3).
CLAIM_CLASS = ClaimClass.OBSERVATION

name = "checks"
produces = ("component", "run", "artifact")

#: (key, last_modified_iso_or_None)
StoredObject = tuple[str, str | None]
StoreLister = Callable[[str, str], list[StoredObject]]
#: A body reader takes (bucket, key) and returns the decoded envelope dict, or
#: raises when the object is unreadable.
BodyReader = Callable[[str, str], dict[str, Any]]

_DEFAULT_KEY_PATTERN = r".*/(?P<component_id>[^/]+)/latest\.json$"


def fetch(
    config: dict[str, Any],
    lister: StoreLister | None = None,
    reader: BodyReader | None = None,
    now: datetime | None = None,
) -> AdapterResult:
    bucket = config.get("bucket")
    prefix = config.get("prefix", "")
    pattern = config.get("key_pattern") or _DEFAULT_KEY_PATTERN
    if not bucket:
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=config.get("_name", name),
            status=AdapterStatus.FAILED,
            unavailable=("all",),
        )
    if lister is None or reader is None:
        default_lister, default_reader = _default_s3()
        lister = lister or default_lister
        reader = reader or default_reader
        missing = []
        if lister is None:
            missing.append("lister")
        if reader is None:
            missing.append("reader")
        if missing:
            return AdapterResult(
                claim_class=CLAIM_CLASS,
                fetched_at=now_iso(),
                name=config.get("_name", name),
                status=AdapterStatus.FAILED,
                unavailable=tuple(missing),
            )

    regex = re.compile(pattern)
    staleness_factor = float(config.get("staleness_factor", 1.5))
    status_aliases = _status_aliases(config.get("status_aliases"))
    now = now or datetime.now(timezone.utc)
    source_label = f"s3://{bucket}/{prefix}"

    try:
        objects = lister(bucket, prefix)
    except Exception:
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=config.get("_name", name),
            status=AdapterStatus.FAILED,
            unavailable=("source",),
        )

    entities: list[Entity] = []
    edges: list[Edge] = []
    partial = False

    for key, last_modified in objects:
        # search (not match) so a pattern written against the tail of the key
        # still hits when the lister returns full keys under a broader prefix.
        m = regex.search(key)
        if not m:
            continue
        groups = m.groupdict()
        try:
            body = reader(bucket, key)
        except Exception:
            # An unreadable envelope is a declared absence for that check — the
            # component still appears, UNREPORTED, so the gap is visible (§2.3).
            cid = groups.get("component_id") or key
            entities.append(Entity(
                kind=Kind.COMPONENT,
                id=str(cid),
                state=State.UNREPORTED,
                provenance=Provenance(
                    source=source_label,
                    as_of=last_modified,
                    evidence=f"s3://{bucket}/{key}",
                ),
                detail={"key": key, "unreadable": True},
            ))
            partial = True
            continue

        raw_status = str(body.get("status") or "").lower()
        if raw_status in status_aliases:
            # A body published under its own contract's status vocabulary
            # (alpha-engine-config-I12852: `cloudtrail_evidence.v1` writes
            # `verified_sample`), translated by a DECLARED alias rather than
            # read as an unknown status and rendered UNREPORTED. The published
            # word is kept beside the translation, never overwritten.
            body = {**body, "status": status_aliases[raw_status],
                    "status_as_published": raw_status}
        mapped = _from_envelope(body, key, bucket, source_label, last_modified,
                                staleness_factor, now, groups)
        if mapped is None:
            partial = True
            continue
        component, run, art, run_edge, produces_edge = mapped
        entities.append(component)
        entities.append(art)
        if run is not None:
            entities.append(run)
            edges.append(run_edge)  # type: ignore[arg-type]
            # alpha-engine-config-I8768: `run_edge` above is `run --belongs-
            # to--> component` — the run is the SOURCE, so its own reverse
            # edge lands on the COMPONENT (`index/graph.py::_add_edge` derives
            # the reverse keyed by the forward edge's TARGET), never on the
            # run. A run with only that outbound edge carries zero inbound
            # edges and is unreachable by relation (§3.1, §9.3) however many
            # runs a component has. The fix is the mirror declaration a
            # component can make about its own run — `check_id` and `run_id`
            # are both this adapter's own read (§2.3) — matching the
            # component's existing `produces` claim on the artifact it wrote.
            edges.append(Edge(source=component.id, rel="produces", target=run.id))
        edges.append(produces_edge)
        # Declared lineage (§6). `consumes` is the load-bearing direction: the
        # forward edge is a property of the producer and is usually written
        # down somewhere, while "who breaks if this is stale" exists nowhere
        # unless the emitter declares it — and it is the only question an
        # incident actually asks.
        edges.extend(_lineage_edges(body, component.id))
        cycle_edge = _cycle_edge(body, run)
        if cycle_edge is not None:
            entities.append(cycle_edge[0])
            edges.append(cycle_edge[1])

    # The tightest promise any envelope under this prefix made. §5.9 takes the
    # shortest across all sources: a surface is only as current as its most
    # frequently-changing input, and one fast source must not hide behind a
    # slow one's tolerance.
    cadences = [
        float(e.detail["cadence_minutes"]) * 60.0
        for e in entities
        if e.kind is Kind.COMPONENT and e.detail.get("cadence_minutes")
    ]
    return AdapterResult(
        claim_class=CLAIM_CLASS,
        fetched_at=now_iso(),
        declared_cadence_seconds=min(cadences) if cadences else None,
        name=config.get("_name", name),
        status=AdapterStatus.OK,
        entities=tuple(entities),
        edges=tuple(edges),
        unavailable=("body",) if partial else (),
    )


def _from_envelope(
    body: dict[str, Any],
    key: str,
    bucket: str,
    source_label: str,
    last_modified: str | None,
    staleness_factor: float,
    now: datetime,
    groups: dict[str, str | None],
) -> tuple[Entity, Entity | None, Entity, Edge | None, Edge] | None:
    """Project one envelope onto Component + optional Run + Artifact + edges."""
    # check_id is authoritative when present; the path segment is the fallback.
    # Both must agree with the one-namespace rule — we never mint a third id.
    # `component_id` is the emission contract's spelling (console/emit.py);
    # `check_id` is the fleet's incumbent one and stays accepted, because a
    # schema change that orphans production emitters is not an improvement.
    # The path segment is the last fallback — a report written to
    # `…/my-job/latest.json` already says who it is about, which is why the
    # field is optional at all (§2.6: every field optional with a default).
    check_id = str(
        body.get("component_id")
        or body.get("check_id")
        or groups.get("component_id")
        or ""
    )
    if not check_id:
        return None

    ran_at = body.get("ran_at") or last_modified
    cadence_minutes = body.get("cadence_minutes")
    status = str(body.get("status") or "").lower()
    deep_link = body.get("deep_link")
    evidence = str(deep_link) if deep_link else f"s3://{bucket}/{key}"

    valid_until = body.get("valid_until")
    state = _component_state(
        status, ran_at, cadence_minutes, staleness_factor, now, valid_until
    )

    component = Entity(
        kind=Kind.COMPONENT,
        id=check_id,  # verbatim — never slug-minted (§3.6)
        state=state,
        provenance=Provenance(
            source=source_label,
            as_of=str(ran_at) if ran_at else None,
            evidence=evidence,
        ),
        facets=_emitted_facets(body),
        detail={
            "label": body.get("label") or check_id,
            "summary": body.get("summary"),
            "status": status or None,
            # Present only when a declared `status_aliases` entry translated
            # the body's own word (fetch above); absent otherwise.
            **({"status_as_published": body["status_as_published"]}
               if body.get("status_as_published") else {}),
            "cadence_minutes": cadence_minutes,
            **({"valid_until": valid_until} if valid_until is not None else {}),
            "findings_count": len(body.get("findings") or []),
            # The rows behind the count (alpha-engine-config-I12535). A check
            # whose findings are its answer — an account registry's one row per
            # account — was rendered as a bare number, so the reader saw "3"
            # and had to go to the bucket for the rows. Carried as the emitter
            # wrote them (scalar values only), bounded by FINDINGS_CARRIED;
            # `findings_count` stays the full count so the page can say how
            # many it did not carry.
            "findings": _finding_rows(body.get("findings")),
            "schema_version": body.get("schema_version"),
            "key": key,
            # Self-describing extra data (§5.8), carried through verbatim. This
            # adapter does not interpret it and must not: the whole point is
            # that no rendering path is keyed on who emitted it.
            "fields": body.get("fields") or {},
        },
    )

    # §5.2: the artifact's own state is its FRESHNESS — last_modified against
    # the envelope's declared cadence — never the verdict inside the body.
    # `latest.json` being present and recently written is a true fact about
    # the object regardless of what the check concluded; conflating the two
    # is what put a healthy, fresh artifact on the exception list carrying a
    # component's DEGRADED verdict (alpha-engine-config-I8979).
    cadence_seconds = (
        float(cadence_minutes) * 60.0
        if cadence_minutes not in (None, "", 0)
        else None
    )
    art_state = _artifact_freshness(last_modified, cadence_seconds, staleness_factor, now)

    art = Entity(
        kind=Kind.ARTIFACT,
        id=key,  # the key is the source-assigned artifact id (§2.1)
        state=art_state,
        provenance=Provenance(
            source=source_label,
            as_of=last_modified,
            evidence=f"s3://{bucket}/{key}",
        ),
        detail={"check_id": check_id, "schema_version": body.get("schema_version")},
    )
    produces_edge = Edge(source=check_id, rel="produces", target=key)

    # One Run per envelope publish — the check's most recent execution. The run
    # id is the artifact key plus ran_at so successive publishes are distinct
    # when both are present; falling back to the key alone is still source-assigned.
    run = None
    run_edge = None
    if ran_at:
        run_id = f"{check_id}@{ran_at}"
        run = Entity(
            kind=Kind.RUN,
            id=run_id,
            state=_status_to_state(status),
            provenance=Provenance(
                source=source_label,
                as_of=str(ran_at),
                evidence=evidence,
            ),
            detail={"check_id": check_id, "summary": body.get("summary")},
        )
        run_edge = Edge(source=run_id, rel="belongs-to", target=check_id)

    return component, run, art, run_edge, produces_edge


#: The most finding rows one component carries into the index. A check that
#: reports thousands of findings still renders, and its page says how many
#: rows it is not showing rather than silently cutting the table short.
FINDINGS_CARRIED = 200


def _finding_rows(raw: Any) -> list[dict[str, Any]]:
    """The envelope's findings as rows, in the order the check wrote them.

    The envelope types `findings` as an array of anything (the published
    schema's `items: {}`), so this takes what it is given without inventing:
    a dict is carried as written (the JSON representation keeps its structure)
    and a bare value becomes a row whose `detail` is that value. Nothing is
    renamed, defaulted or interpreted — a value the emitter did not write is
    absent from the row, and the page shows it as not stated.
    """
    if not isinstance(raw, list):
        return []
    return [
        {str(k): v for k, v in item.items()} if isinstance(item, dict)
        else {"detail": item}
        for item in raw[:FINDINGS_CARRIED]
    ]


def _lineage_edges(body: dict[str, Any], component_id: str) -> list[Edge]:
    """`produces` / `consumes` from the emission, as §3.3 typed edges."""
    edges: list[Edge] = []
    for key in body.get("produces") or []:
        if key:
            edges.append(Edge(source=component_id, rel="produces", target=str(key)))
    for key in body.get("consumes") or []:
        if key:
            edges.append(Edge(source=str(key), rel="consumed-by", target=component_id))
    return edges


def _cycle_edge(
    body: dict[str, Any], run: Entity | None
) -> tuple[Entity, Edge] | None:
    """The declared cycle, and the run's membership in it (§8).

    Cycle is the join — "what else broke when this broke" and "what did this
    cycle cost" are traversals from a Cycle entity, not correlations somebody
    performs by eye across timestamps.
    """
    cycle_id = body.get("cycle_id")
    if not cycle_id or run is None:
        return None
    cycle = Entity(
        kind=Kind.CYCLE,
        id=str(cycle_id),
        state="declared-by-emitter",
        provenance=run.provenance,
    )
    return cycle, Edge(source=run.id, rel="belongs-to", target=str(cycle_id))


def _emitted_facets(body: dict[str, Any]) -> dict[str, str]:
    """The §2.2 facets an emitter may declare about itself.

    `lifecycle` is excluded on purpose and this is the enforcement point, not
    just the schema's: `DISABLED`, `DEPRECATED` and `RETIRED` are declared in
    the registry and never inferred (`observability-policy.md` §8.3). An
    emitter announcing its own retirement is telemetry claiming an authority it
    does not have — the merge would supersede it anyway (§2.5), but dropping it
    here keeps the facet set honest for anything that reads facets directly.
    """
    raw = body.get("facets") or {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in raw.items()
        if k != "lifecycle" and v is not None
    }


def _component_state(
    status: str,
    ran_at: Any,
    cadence_minutes: Any,
    staleness_factor: float,
    now: datetime,
    valid_until: object = None,
) -> State:
    """Status first, then staleness. A dying check's last write is almost
    always ``ok`` — ``ran_at`` + ``cadence_minutes`` are what catch it when it
    stops publishing, whatever status it last wrote.

    Past its cadence the component is §8.3's **MISSED**: the schedule fired or
    should have and no run started, which is a failure UPSTREAM of the
    component, in its trigger. Not STALLED (nothing reported a start) and not
    FAILED (it did not stop, it never began).

    ``valid_until`` (optional) is the writer's own deadline for the record. It
    can only make the verdict stricter: past it the record is MISSED even inside
    ``staleness_factor`` × cadence. A present but unreadable value (not an
    ISO-8601 time with a zone) is UNREPORTED, never the last status. A record
    without the field is graded on cadence alone."""
    base = _status_to_state(status)
    if valid_until is not None:
        deadline = _aware_time(valid_until)
        if deadline is None:
            return State.UNREPORTED
        if now > deadline:
            return State.MISSED
    if ran_at is None or cadence_minutes in (None, "", 0):
        # No freshness inputs → cannot compute staleness; return the status
        # mapping.
        return base
    try:
        ts = datetime.fromisoformat(str(ran_at).replace("Z", "+00:00"))
        cadence_s = float(cadence_minutes) * 60.0
    except (TypeError, ValueError):
        return base
    age = (now - ts).total_seconds()
    if age > cadence_s * staleness_factor:
        return State.MISSED
    return base


def _aware_time(raw: object) -> datetime | None:
    """An ISO-8601 time that names its zone, else None (unreadable)."""
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


#: The envelope's own status vocabulary — the only targets an alias may name.
_ENVELOPE_STATUSES = frozenset({"ok", "attention", "error"})


def _status_aliases(raw: Any) -> dict[str, str]:
    """`config.status_aliases`: {published status -> envelope status}.

    For a body that lives under the checks prefix but publishes under its own
    contract's vocabulary. Only a mapping ONTO `ok`/`attention`/`error` is
    accepted; anything else is dropped, so a mistyped alias leaves the body
    UNREPORTED (loud) rather than inventing a fourth state. A word not listed
    falls through to `_status_to_state` exactly as before.
    """
    if not isinstance(raw, dict):
        return {}
    return {
        str(k).strip().lower(): str(v).strip().lower()
        for k, v in raw.items()
        if str(v).strip().lower() in _ENVELOPE_STATUSES and str(k).strip()
    }


def _status_to_state(status: str) -> State:
    if status == "ok":
        return State.HEALTHY
    if status == "attention":
        return State.DEGRADED
    if status == "error":
        return State.FAILED
    # A missing status, or one outside the envelope's own vocabulary, is a
    # component this classifier cannot place. §8.3's answer is UNREPORTED —
    # loud, and a finding — never a fall-through and never green.
    return State.UNREPORTED


def _default_s3() -> tuple[StoreLister | None, BodyReader | None]:
    """boto3-backed lister + body reader when the optional AWS extra is installed.

    Returns ``(None, None)`` when boto3 is absent so the adapter fails loud
    rather than silently returning zero rows (§5.5).
    """
    try:
        import boto3  # type: ignore  # pyright: ignore[reportMissingTypeStubs]
        from botocore.exceptions import BotoCoreError, ClientError  # type: ignore  # pyright: ignore[reportMissingTypeStubs]
    except ImportError:
        return None, None

    def lister(bucket: str, prefix: str) -> list[StoredObject]:
        client = _aws_client("s3")
        out: list[StoredObject] = []
        tags: dict[str, str | None] = {}
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if token:
                kwargs["ContinuationToken"] = token
            page = client.list_objects_v2(**kwargs)
            for obj in page.get("Contents") or []:
                key = obj.get("Key") or ""
                lm = obj.get("LastModified")
                if hasattr(lm, "isoformat"):
                    stamp = lm.isoformat()
                else:
                    stamp = str(lm) if lm else None
                out.append((key, stamp))
                tags[key] = listing_tag(obj)
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
        # Only a COMPLETE listing reaches here (a failed page raises), so a key
        # it omits is gone and its cached body is dropped with it.
        BODY_CACHE.observe_listing(bucket, prefix, tags)
        return out

    def reader(bucket: str, key: str) -> dict[str, Any]:
        client = _aws_client("s3")

        def get() -> tuple[bytes, str | None]:
            resp = client.get_object(Bucket=bucket, Key=key)
            return resp["Body"].read(), response_tag(resp)

        try:
            # An unchanged ETag since the last listing reuses the last body.
            body = BODY_CACHE.read(bucket, key, get)
        except (BotoCoreError, ClientError):
            raise
        return json.loads(body.decode("utf-8"))

    return lister, reader
