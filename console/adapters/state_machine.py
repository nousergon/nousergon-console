"""state-machine adapter — Run / Cycle / Artifact entities from a state machine.

Reads a configured list of state-machine ARNs (Step Functions shape or any
source that can project the same execution records) and emits one Run per
execution, one Cycle per distinct value of the configured ``cycle_key``, and
Artifact edges where an execution's input/output names durable keys
(`config.example.yaml`'s `state-machine` block).

Generic over "a state machine whose executions carry an optional cycle key and
optional durable-key references" — region, ARNs and the cycle key all come from
configuration (§2.3). The reader is one injectable function so tests run over
recorded execution lists with no live AWS (groom-sweep §8.1).

Horizon honesty (§3.4): the adapter pages **fully** and records the covered
horizon in ``detail`` and ``unavailable`` rather than silently truncating. A
silently truncated execution history is the forbidden shape at the data layer.

Lineage (§3.3/§6, `nousergon-console#52`): a durable key named by an
``input_key`` field is something the run reads — declared as a ``consumed-by``
edge from the key to the run. A key named by ``output_key``/``artifact_key``/
``artifact``/``key``, or a bare ``s3://`` value found under the execution's
output, is something the run writes — declared as ``produces``, as before.
The field name is the only signal used: it is already read verbatim from the
execution record the adapter owns, never inferred by reaching into another
adapter's output (§2.3).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Callable

from ..model.entity import Edge, Entity, Provenance
from ..index.build import now_iso
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass
from ..model.kinds import Kind, State
from ..state_machine_shape import run_state
from ..aws import client as _aws_client
from ..sf_execution_cache import EXECUTION_CACHE

#: Execution history is an OBSERVATION (§2.5) — what ran, when, and how it ended.
CLAIM_CLASS = ClaimClass.OBSERVATION

name = "pipelines"
produces = ("run", "cycle", "artifact")

#: One execution record as the reader returns it. Keys mirror the SF list +
#: describe shape so a production reader can pass boto3 responses through with
#: minimal mapping, but the adapter never imports a vendor SDK.
ExecutionRecord = dict[str, Any]
#: A reader takes (region, state_machine_arn) and returns every execution the
#: source will yield for that machine — fully paged. Injectable.
ExecutionReader = Callable[[str, str], list[ExecutionRecord]]


def fetch(
    config: dict[str, Any],
    reader: ExecutionReader | None = None,
) -> AdapterResult:
    region = config.get("region")
    machines = list(config.get("state_machines") or [])
    cycle_key = config.get("cycle_key") or "execution_date"
    if not region:
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=config.get("_name", name),
            status=AdapterStatus.FAILED,
            unavailable=("region",),
        )
    if not machines:
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=config.get("_name", name),
            status=AdapterStatus.FAILED,
            unavailable=("state_machines",),
        )
    if reader is None:
        reader = _default_reader()
        if reader is None:
            # boto3 not installed — declare unable rather than silently zero (§5.5).
            return AdapterResult(
                claim_class=CLAIM_CLASS,
                fetched_at=now_iso(),
                name=config.get("_name", name),
                status=AdapterStatus.FAILED,
                unavailable=("reader",),
            )

    entities: list[Entity] = []
    edges: list[Edge] = []
    cycles_seen: dict[str, list[str]] = {}  # cycle_id → run ids belonging to it
    failed = False
    machines_read = 0
    earliest: str | None = None
    latest: str | None = None
    total_executions = 0

    for arn in machines:
        try:
            records = reader(region, arn)
        except Exception:
            failed = True
            continue
        machines_read += 1
        for rec in records:
            mapped = _to_entities(rec, arn, region, cycle_key)
            if mapped is None:
                continue
            run, cycle_id, arts, run_edges = mapped
            entities.append(run)
            total_executions += 1
            as_of = run.provenance.as_of
            if as_of:
                if earliest is None or as_of < earliest:
                    earliest = as_of
                if latest is None or as_of > latest:
                    latest = as_of
            if cycle_id:
                cycles_seen.setdefault(cycle_id, []).append(run.id)
                edges.append(Edge(source=run.id, rel="belongs-to", target=cycle_id))
            for art in arts:
                entities.append(art)
            edges.extend(run_edges)

    # One Cycle entity per distinct cycle key value. The cycle's state is the
    # worst of its runs: any FAILING run makes the cycle FAILING; else DEGRADED
    # if any is; else HEALTHY if any succeeded; else UNKNOWN.
    run_by_id = {e.id: e for e in entities if e.kind is Kind.RUN}
    for cycle_id, run_ids in cycles_seen.items():
        states = [run_by_id[r].state for r in run_ids if r in run_by_id]
        entities.append(Entity(
            kind=Kind.CYCLE,
            id=cycle_id,
            state=_worst(states),
            provenance=Provenance(
                source=f"state-machine:{region}",
                as_of=latest,
                evidence=None,
            ),
            detail={"run_count": len(run_ids), "cycle_key": cycle_key},
        ))

    unavailable: list[str] = ["cost"]  # SF executions carry no cost tag by default
    if failed and machines_read == 0:
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=config.get("_name", name),
            status=AdapterStatus.FAILED,
            unavailable=("source",),
        )
    if failed:
        unavailable.append("partial-source")
    if total_executions == 0:
        unavailable.append("executions")

    # Horizon is a first-class declaration so a truncated history cannot pass
    # as complete (§3.4). Stamped onto every Cycle so the covered window is
    # observable on the surface rather than inferred from the run list.
    entities = [
        _with_horizon(e, earliest, latest, total_executions, machines_read, len(machines))
        if e.kind is Kind.CYCLE else e
        for e in entities
    ]

    return AdapterResult(
        claim_class=CLAIM_CLASS,
        fetched_at=now_iso(),
        name=config.get("_name", name),
        status=AdapterStatus.OK,
        entities=tuple(entities),
        edges=tuple(edges),
        unavailable=tuple(unavailable),
    )


def _with_horizon(
    entity: Entity,
    earliest: str | None,
    latest: str | None,
    total: int,
    machines_read: int,
    machines_configured: int,
) -> Entity:
    """Stamp the covered horizon onto a Cycle so truncation is observable."""
    detail = dict(entity.detail)
    detail["horizon_earliest"] = earliest
    detail["horizon_latest"] = latest
    detail["horizon_execution_count"] = total
    detail["horizon_machines_read"] = machines_read
    detail["horizon_machines_configured"] = machines_configured
    detail["horizon_complete"] = machines_read == machines_configured
    return Entity(
        kind=entity.kind,
        id=entity.id,
        state=entity.state,
        provenance=entity.provenance,
        facets=dict(entity.facets),
        detail=detail,
    )


def _to_entities(
    rec: dict[str, Any],
    arn: str,
    region: str,
    cycle_key: str,
) -> tuple[Entity, str | None, list[Entity], list[Edge]] | None:
    """Map one execution record → Run + optional cycle id + artifacts + edges."""
    execution_arn = str(rec.get("executionArn") or rec.get("arn") or "")
    execution_name = str(rec.get("name") or "")
    run_id = execution_arn or execution_name
    if not run_id:
        return None

    status = str(rec.get("status") or "").upper()
    start = _as_of(rec.get("startDate"))
    stop = _as_of(rec.get("stopDate"))
    input_obj = _parse_jsonish(rec.get("input"))
    output_obj = _parse_jsonish(rec.get("output"))

    cycle_id = None
    if isinstance(input_obj, dict):
        raw = input_obj.get(cycle_key)
        if raw is not None and str(raw):
            cycle_id = str(raw)

    run = Entity(
        kind=Kind.RUN,
        id=run_id,  # source-assigned (§2.1) — the execution ARN
        state=_run_state(status),
        provenance=Provenance(
            source=f"state-machine:{arn}",
            as_of=stop or start,
            evidence=execution_arn or None,
        ),
        facets={"substrate": "state-machine"},
        detail={
            "status": status or None,
            "name": execution_name or None,
            "state_machine_arn": arn,
            "region": region,
            "start": start,
            "stop": stop,
            "cycle_id": cycle_id,
        },
    )

    arts: list[Entity] = []
    edges: list[Edge] = []
    for key, consumed in _durable_keys(input_obj, True) + _durable_keys(output_obj, False):
        arts.append(Entity(
            kind=Kind.ARTIFACT,
            id=key,
            # An Artifact is not a component, so §5.1's second half applies:
            # this adapter knows the key EXISTS and nothing about its freshness
            # — that is another adapter's claim (§2.5). The raw value says so.
            state="named-by-run",
            provenance=Provenance(
                source=f"state-machine:{arn}",
                as_of=stop or start,
                evidence=execution_arn or None,
            ),
            detail={"named_by_run": run_id},
        ))
        if consumed:
            # Declared lineage (§6, nousergon-console#52): the run reads this
            # key, so the key is consumed-by the run — the direction that
            # exists nowhere unless the emitter's own data states it.
            edges.append(Edge(source=key, rel="consumed-by", target=run_id))
        else:
            edges.append(Edge(source=run_id, rel="produces", target=key))

    return run, cycle_id, arts, edges


#: Field names this adapter already recognises as durable-key references
#: (pre-existing). Their names are also the lineage-direction signal
#: (nousergon-console#52): ``input_key`` is always consumed, the rest are
#: always produced, regardless of whether they were found under the
#: execution's input or output payload — a pipeline sometimes states its
#: intended output location inside its own input.
_PRODUCED_FIELD_NAMES = ("artifact_key", "artifact", "key", "output_key")
_CONSUMED_FIELD_NAMES = ("input_key",)


def _durable_keys(obj: Any, default_consumed: bool) -> list[tuple[str, bool]]:
    """Pull s3:// URIs and explicit artifact-key fields out of input/output,
    each paired with whether the run CONSUMES (True) or PRODUCES (False) it.

    Conservative: only values that are clearly durable references, never every
    string. Walks one level of dict/list so a typical SF payload is covered
    without a full JSONPath dependency.

    ``default_consumed`` is the fallback direction for a bare ``s3://`` value
    with no naming field: True when scanning the execution's input (a value
    with no other signal, found in what was fed in, is read by the run),
    False when scanning its output (found in what came out, is written by the
    run). A recognised field name (see ``_PRODUCED_FIELD_NAMES`` /
    ``_CONSUMED_FIELD_NAMES``) always overrides the default.
    """
    found: list[tuple[str, bool]] = []
    if obj is None:
        return found
    if isinstance(obj, str):
        if obj.startswith("s3://"):
            found.append((obj, default_consumed))
        return found
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and v.startswith("s3://"):
                if k in _CONSUMED_FIELD_NAMES:
                    found.append((v, True))
                elif k in _PRODUCED_FIELD_NAMES:
                    found.append((v, False))
                else:
                    found.append((v, default_consumed))
            elif isinstance(v, str) and k in _PRODUCED_FIELD_NAMES and v:
                found.append((v, False))
            elif isinstance(v, str) and k in _CONSUMED_FIELD_NAMES and v:
                found.append((v, True))
            elif isinstance(v, (dict, list)):
                found.extend(_durable_keys(v, default_consumed))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(_durable_keys(item, default_consumed))
    return found


#: The SF execution-status -> thirteen-state mapping now lives in
#: `console/state_machine_shape.py::run_state` so the `state-machine` driver
#: (`console/drivers/state_machine.py`, `nousergon-console#99`) reads the
#: identical function rather than forking it — the same pattern
#: `console/records_shape.py` set for the `s3-records` adapter/driver pair.
#: Kept as `_run_state` here (a thin alias) so this module's call sites and
#: existing tests are unchanged.
_run_state = run_state


#: Severity order over §8.3's thirteen, worst first. The three DECLARED states
#: (DISABLED/DEPRECATED/RETIRED) sit BELOW the defects deliberately: a decision
#: already taken must never outrank a live failure in a roll-up, and it must
#: never be collapsed into one either — which is why they are present rather
#: than filtered out. RUNNING sits just above HEALTHY: it is not a defect, but
#: a group with an in-flight member is not yet resolved either, so RUNNING
#: must outrank a stale HEALTHY reading from a member that finished earlier.
_SEVERITY: tuple[State, ...] = (
    State.FAILED, State.STALLED, State.MISSED, State.DEGRADED,
    State.UNREPORTED, State.ABSENT, State.UNREGISTERED, State.NEVER_RAN,
    State.DEPRECATED, State.DISABLED, State.RETIRED, State.RUNNING,
    State.HEALTHY,
)


def _worst(states: list[State]) -> State:
    for candidate in _SEVERITY:
        if candidate in states:
            return candidate
    # No default branch and no `else: HEALTHY` (§8.3's totality invariant):
    # a set this function cannot place is UNREPORTED, which is loud.
    return State.UNREPORTED


def _parse_jsonish(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _default_reader() -> ExecutionReader | None:
    """boto3-backed reader when the optional AWS extra is installed.

    Pages ``list_executions`` fully and hydrates each summary with
    ``describe_execution`` so input/output (cycle key, durable keys) are
    available. Returns None when boto3 is absent so the adapter fails loud.

    A terminal execution is described ONCE per process and served from
    ``EXECUTION_CACHE`` on later passes while its listing summary is unchanged;
    only non-terminal executions are re-described (``console/sf_execution_cache.py``).
    """
    try:
        import boto3  # type: ignore  # pyright: ignore[reportMissingTypeStubs]
        from botocore.exceptions import BotoCoreError, ClientError  # type: ignore  # pyright: ignore[reportMissingTypeStubs]
    except ImportError:
        return None

    def reader(region: str, arn: str) -> list[ExecutionRecord]:
        client = _aws_client("stepfunctions", region)
        summaries: list[ExecutionRecord] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"stateMachineArn": arn, "maxResults": 1000}
            if token:
                kwargs["nextToken"] = token
            try:
                page = client.list_executions(**kwargs)
            except (BotoCoreError, ClientError):
                raise
            summaries.extend(page.get("executions") or [])
            token = page.get("nextToken")
            if not token:
                break
        # The listing is complete: anything it no longer names leaves the cache.
        EXECUTION_CACHE.observe_listing(arn, summaries)
        records: list[ExecutionRecord] = []
        for summary in summaries:
            execution_arn = summary.get("executionArn")
            rec: ExecutionRecord = dict(summary)
            if execution_arn:
                try:
                    rec.update(EXECUTION_CACHE.describe(
                        summary,
                        lambda a=execution_arn: client.describe_execution(executionArn=a),
                    ))
                except (BotoCoreError, ClientError):
                    # Keep the summary; input/output simply unavailable for
                    # this one execution — cycle/artifact derivation skips it.
                    pass
            records.append(rec)
        # Keep what this read paid for across a restart (config-I11792).
        EXECUTION_CACHE.persist()
        return records

    return reader


def _as_of(value: Any) -> str | None:
    """Normalise startDate/stopDate — datetime, epoch, or ISO string — to ISO-8601 UTC."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        ts = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
        except (TypeError, ValueError, OSError):
            return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
        except ValueError:
            return value  # already a stamp we cannot parse — pass through
    return None
