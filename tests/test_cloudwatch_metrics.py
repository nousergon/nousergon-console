"""`cloudwatch-metrics` — a metric namespace projected onto Component rows.

The defect this adapter closes: 87 of the console's 162 UNREPORTED components
(`alpha-engine-config-I7026`) are Lambda functions with a registry row and no
observation source of any kind. The console read Step Functions and check
envelopes and nothing else, so an entire substrate was registered, in service,
and emitting nothing into the surface.

The rules each test pins are the ones that make lowering that number honest
rather than cosmetic: a silent component is never green, an unread source is
never an absence claim, and a component the namespace has never heard of is a
finding rather than a blank.
"""
from __future__ import annotations

import sys

from datetime import datetime, timedelta, timezone

import pytest

from console.adapters import cloudwatch_metrics as cw
from console.index.graph import Index
from console.model.entity import Entity, Provenance
from console.model.envelope import AdapterResult, AdapterStatus, ClaimClass
from console.model.kinds import Kind, State

NOW = datetime(2026, 8, 12, 18, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_cache_between_tests():
    cw.reset_cache()
    yield
    cw.reset_cache()


def _config(**overrides):
    base = {
        "_name": "lambda-metrics",
        "region": "us-east-1",
        "namespace": "AWS/Lambda",
        "dimension": "FunctionName",
        "window_minutes": 1440,
        "history_days": 14,
        "cadence_seconds": 900,
        "discovery_facet": "substrate",
        "discovery_value": "lambda",
    }
    base.update(overrides)
    return base


def _fixture_reader(series: dict[tuple[str, str], list[tuple[str, float]]]):
    """Serve recorded points keyed by (dimension value, metric name)."""

    def reader(queries, start, end):
        return {
            q.query_id: list(series.get((q.dimension_value, q.metric_name), []))
            for q in queries
        }

    return reader


def _fetch(ids, series, **overrides):
    return cw.fetch(
        _config(**overrides),
        enumerator=lambda ns, metric, dim: list(ids),
        reader=_fixture_reader(series),
        now=NOW,
        clock=lambda: 0.0,
    )


def _state_of(result: AdapterResult, entity_id: str):
    return next(e for e in result.entities if e.id == entity_id).state


def _detail_of(result: AdapterResult, entity_id: str):
    return next(e for e in result.entities if e.id == entity_id).detail


# ------------------------------------------------------- the state table ----

def test_invocations_with_no_errors_is_healthy():
    result = _fetch(
        ["fn-busy"],
        {("fn-busy", "Invocations"): [("2026-08-12T17:00:00+00:00", 8.0)],
         ("fn-busy", "Errors"): []},
    )
    assert result.status is AdapterStatus.OK
    assert _state_of(result, "fn-busy") is State.HEALTHY


def test_any_error_in_the_window_is_failed_however_many_succeeded():
    """One error among eight invocations is still a component that failed. The
    counts stay on the row so the reader sees the ratio, but the STATE is the
    exception — a mostly-working component is not HEALTHY."""
    result = _fetch(
        ["fn-flaky"],
        {("fn-flaky", "Invocations"): [("2026-08-12T17:00:00+00:00", 8.0)],
         ("fn-flaky", "Errors"): [("2026-08-12T17:00:00+00:00", 1.0)]},
    )
    assert _state_of(result, "fn-flaky") is State.FAILED
    assert _detail_of(result, "fn-flaky")["invocations"] == 8.0


def test_zero_invocations_with_no_history_anywhere_is_never_ran():
    result = _fetch(
        ["fn-new"],
        {("fn-new", "Invocations"): [], ("fn-new", "Errors"): []},
    )
    assert _state_of(result, "fn-new") is State.NEVER_RAN


def test_a_silent_component_that_HAS_run_before_is_never_rendered_green():
    """The one that costs something, and the reason it is deliberate.

    Zero invocations in the window with history behind it is either idle by
    design or a missed trigger — DISABLED vs MISSED, the pair §8.3 exists to
    keep apart — and metrics alone cannot separate them. Only a declared
    cadence can, and §2.3 forbids this adapter from reading the registry that
    would carry one. So the honest render is UNREPORTED with the reason
    attached: loud, a finding, and still counted in the transparency gap.

    Rendering it HEALTHY would lower the gap by treating no-data as good news,
    which is the failure the whole number exists to detect."""
    result = cw.fetch(
        _config(),
        enumerator=lambda ns, metric, dim: ["fn-weekly"],
        reader=lambda queries, start, end: {
            q.query_id: ([("2026-08-06T09:00:00+00:00", 3.0)]
                         if q.query_id.startswith("h") else [])
            for q in queries
        },
        now=NOW,
        clock=lambda: 0.0,
    )
    entity = next(e for e in result.entities if e.id == "fn-weekly")
    assert entity.state is State.UNREPORTED
    assert entity.state is not State.HEALTHY
    assert entity.detail["last_invocation"] == "2026-08-06T09:00:00+00:00"
    assert "cadence" in entity.detail["unplaceable_reason"]


def test_an_unreadable_history_lookback_does_not_become_a_never_ran_claim():
    """NEVER_RAN says "no run in its history". Asserting it from a read that
    did not happen is the absence-of-evidence move §8.3 forbids, so the failed
    lookback is declared in `unavailable` and the row stays UNREPORTED."""
    calls = {"n": 0}

    def reader(queries, start, end):
        calls["n"] += 1
        if calls["n"] == 1:
            return {q.query_id: [] for q in queries}
        raise RuntimeError("throttled")

    result = cw.fetch(
        _config(),
        enumerator=lambda ns, metric, dim: ["fn-quiet"],
        reader=reader,
        now=NOW,
        clock=lambda: 0.0,
    )
    assert result.status is AdapterStatus.OK
    assert _state_of(result, "fn-quiet") is State.UNREPORTED
    assert "history" in result.unavailable


# --------------------------------------------------- discovery and absence --

def test_the_pass_is_a_scoped_discovery_claim():
    """DISCOVERY is what makes ABSENT computable for this substrate, and the
    scope is what stops that claim leaking onto substrates it never read."""
    result = _fetch(["fn-busy"], {("fn-busy", "Invocations"): [
        ("2026-08-12T17:00:00+00:00", 1.0)]})
    assert result.claim_class is ClaimClass.DISCOVERY
    assert result.discovery_scope == (("substrate", "lambda"),)


def test_a_registered_component_the_namespace_never_heard_of_renders_absent():
    """End to end through the index: the registry declares two Lambdas, the
    namespace enumerates one. The other is not a blank — it is ABSENT, the
    registry-expects-it/substrate-lacks-it finding."""
    registry = AdapterResult(
        name="registry", status=AdapterStatus.OK,
        claim_class=ClaimClass.DECLARATION,
        entities=(
            Entity(kind=Kind.COMPONENT, id="fn-busy", state=State.UNREPORTED,
                   provenance=Provenance(source="registry"),
                   facets={"substrate": "lambda"}),
            Entity(kind=Kind.COMPONENT, id="fn-gone", state=State.UNREPORTED,
                   provenance=Provenance(source="registry"),
                   facets={"substrate": "lambda"}),
        ),
    )
    observed = _fetch(["fn-busy"], {("fn-busy", "Invocations"): [
        ("2026-08-12T17:00:00+00:00", 4.0)]})

    index = Index()
    index.add_result(registry)
    index.add_result(observed)
    assert index.entity("fn-busy").state is State.HEALTHY
    assert index.entity("fn-gone").state is State.ABSENT


def test_the_dimension_value_is_the_component_id_verbatim():
    """§3.6 one-namespace. A slug minted here would double-render every
    registry row instead of merging with it."""
    result = _fetch(["alpha-engine-research-scanner"], {})
    assert [e.id for e in result.entities] == ["alpha-engine-research-scanner"]


def test_id_pattern_scopes_the_enumeration_without_a_code_change():
    result = _fetch(["keep-me", "drop-me"], {}, id_pattern="^keep-")
    assert [e.id for e in result.entities] == ["keep-me"]


_SFN = "arn:aws:states:us-east-1:111122223333:stateMachine:"
_SFN_CAPTURE = r"^arn:aws:states:[^:]+:\d+:stateMachine:(?P<id>[^:]+)$"


def test_id_capture_names_a_state_machine_as_the_registry_does():
    """alpha-engine-config-I13080. `AWS/States` keys metrics by the full ARN;
    the registry row is the machine's name. The id is the name, the query is
    still the ARN."""
    arn = _SFN + "ne-preopen-trading-pipeline"
    result = _fetch(
        [arn],
        {(arn, "ExecutionsStarted"): [("2026-08-12T17:00:00+00:00", 1.0)],
         (arn, "ExecutionsFailed"): []},
        namespace="AWS/States", dimension="StateMachineArn",
        invocations_metric="ExecutionsStarted", errors_metric="ExecutionsFailed",
        discovery_value="step-functions", id_capture=_SFN_CAPTURE,
    )
    assert [e.id for e in result.entities] == ["ne-preopen-trading-pipeline"]
    assert _state_of(result, "ne-preopen-trading-pipeline") is State.HEALTHY
    assert arn in result.entities[0].provenance.evidence


def test_id_capture_failures_reach_the_row_through_the_arn():
    arn = _SFN + "ne-postclose-trading-pipeline"
    result = _fetch(
        [arn],
        {(arn, "ExecutionsStarted"): [("2026-08-12T17:00:00+00:00", 1.0)],
         (arn, "ExecutionsFailed"): [("2026-08-12T17:00:00+00:00", 1.0)]},
        namespace="AWS/States", dimension="StateMachineArn",
        invocations_metric="ExecutionsStarted", errors_metric="ExecutionsFailed",
        id_capture=_SFN_CAPTURE,
    )
    assert _state_of(result, "ne-postclose-trading-pipeline") is State.FAILED


def test_id_capture_never_hides_a_value_it_cannot_name():
    """No match, or a name already taken, keeps the verbatim id: it renders
    (UNREGISTERED at worst) instead of vanishing from the pass."""
    odd = "arn:aws:states:us-east-1:111122223333:express:odd"
    a = _SFN + "dup"
    b = "arn:aws:states:us-west-2:111122223333:stateMachine:dup"
    result = _fetch([odd, a, b], {}, id_capture=_SFN_CAPTURE)
    assert sorted(e.id for e in result.entities) == sorted(["dup", odd, b])


def test_a_verbatim_value_is_never_overwritten_by_a_captured_name():
    """codex 2e0d3651af86fd6e: '/service/foo' captures 'foo', then the value
    'foo' itself collides; both must render, neither overwrites the other."""
    from console.adapters.cloudwatch_metrics import _component_ids

    out = _component_ids(["/service/foo", "foo"], r"(?P<id>foo)$")
    assert out == {"foo": "foo", "/service/foo": "/service/foo"}
    assert _component_ids(["foo", "/service/foo"], r"(?P<id>foo)$") == out


def test_id_capture_falls_back_to_the_first_group_when_unnamed():
    result = _fetch([_SFN + "m"], {}, id_capture=r"stateMachine:(.+)$")
    assert [e.id for e in result.entities] == ["m"]


# ---------------------------------------------------- failure is a state ----

def test_an_unenumerable_namespace_fails_loud_and_claims_no_absence():
    """A FAILED discovery pass must not satisfy the index's ABSENT guard —
    otherwise a throttled API call renders an entire substrate as missing."""
    result = cw.fetch(
        _config(),
        enumerator=_raise,
        reader=_fixture_reader({}),
        now=NOW,
        clock=lambda: 0.0,
    )
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == ("source",)
    assert result.entities == ()

    registry = AdapterResult(
        name="registry", status=AdapterStatus.OK,
        claim_class=ClaimClass.DECLARATION,
        entities=(Entity(kind=Kind.COMPONENT, id="fn-busy",
                         state=State.UNREPORTED,
                         provenance=Provenance(source="registry"),
                         facets={"substrate": "lambda"}),),
    )
    index = Index()
    index.add_result(registry)
    index.add_result(result)
    assert index.entity("fn-busy").state is State.UNREPORTED


def test_a_missing_boto3_is_a_declared_unavailability_not_zero_rows(monkeypatch):
    # boto3 is installed wherever nousergon-lib is, so its absence is
    # simulated: a None entry in sys.modules makes `import boto3` raise
    # ImportError, exactly as a missing package does.
    monkeypatch.setitem(sys.modules, "boto3", None)
    result = cw.fetch(_config(), enumerator=None, reader=None,
                      now=NOW, clock=lambda: 0.0)
    assert result.status is AdapterStatus.FAILED
    assert set(result.unavailable) == {"enumerator", "reader"}
    assert result.entities == ()


# ------------------------------------------------------------------ cost ----

def test_the_source_is_read_on_its_own_cadence_not_the_index_rebuild():
    """GetMetricData bills per metric requested and the index rebuilds every
    60 seconds. Without this the adapter would cost 15x for data summarised
    over a 1440-minute window either way (`cost-management-policy.md`)."""
    reads = {"n": 0}

    def enumerator(ns, metric, dim):
        reads["n"] += 1
        return ["fn-busy"]

    clock = {"t": 0.0}
    for _ in range(5):
        cw.fetch(_config(), enumerator=enumerator,
                 reader=_fixture_reader({}), now=NOW, clock=lambda: clock["t"])
    assert reads["n"] == 1

    clock["t"] = 901.0
    cw.fetch(_config(), enumerator=enumerator, reader=_fixture_reader({}),
             now=NOW, clock=lambda: clock["t"])
    assert reads["n"] == 2


def test_the_declared_cadence_is_what_was_actually_read():
    """§5.9 bounds every row's freshness by the shortest declared source
    cadence. An adapter serving a cached read while declaring the index's
    60-second rebuild would report a freshness it does not have."""
    result = _fetch(["fn-busy"], {})
    assert result.declared_cadence_seconds == 900


def test_history_is_read_only_for_the_components_that_were_silent():
    """The second pass exists to tell NEVER_RAN from idle. Anything that
    invoked in the window has already answered that, and reading it anyway is
    billed metrics bought for nothing."""
    seen: list[list[str]] = []

    def reader(queries, start, end):
        seen.append([q.query_id for q in queries])
        return {
            q.query_id: ([("2026-08-12T17:00:00+00:00", 2.0)]
                         if q.dimension_value == "fn-busy"
                         and q.metric_name == "Invocations" else [])
            for q in queries
        }

    cw.fetch(_config(), enumerator=lambda *a: ["fn-busy", "fn-quiet"],
             reader=reader, now=NOW, clock=lambda: 0.0)
    history = [q for q in seen[1] if q.startswith("h")]
    assert len(history) == 1


def _raise(*args, **kwargs):
    raise RuntimeError("cloudwatch unreachable")


# ── §5.1's as-of: "when was this last true" (alpha-engine-config-I7060) ──────


def test_the_window_is_read_in_buckets_not_as_one_datapoint():
    """Read as a single 1440-minute bucket, the only timestamp CloudWatch
    returns is the START of the window — so every HEALTHY row carried an as-of
    a full day stale while its state was current. The row contract asks for
    "when was this last true"; a window boundary cannot answer it."""
    captured = {}

    def reader(queries, start, end):
        for q in queries:
            captured.setdefault(q.metric_name, q.period_seconds)
        return {q.query_id: [] for q in queries}

    cw.fetch(_config(), enumerator=lambda *a: ["fn"], reader=reader,
             now=NOW, clock=lambda: 0.0)
    assert captured["Invocations"] == 300, captured


def test_as_of_is_the_last_bucket_that_carried_an_invocation():
    stamps = [
        ((NOW - timedelta(minutes=m)).isoformat(), v)
        for m, v in ((1400, 3.0), (700, 2.0), (35, 1.0), (10, 0.0))
    ]
    result = _fetch(["fn"], {("fn", "Invocations"): stamps, ("fn", "Errors"): []})
    entity = result.entities[0]
    assert entity.state is State.HEALTHY
    assert entity.detail["invocations"] == 6.0, "buckets must still be summed"
    # The 10-minutes-ago bucket is a ZERO — dating the row to it would claim
    # freshness from a moment nothing happened.
    assert entity.provenance.as_of == (NOW - timedelta(minutes=35)).isoformat()


def test_the_resolution_is_configurable_and_clamped_to_the_window():
    """A bucket larger than the window collapses back to the defect above."""
    captured = {}

    def reader(queries, start, end):
        for q in queries:
            # setdefault: the history pass that follows uses 86400 by design.
            captured.setdefault(q.metric_name, q.period_seconds)
        return {}

    cw.fetch(_config(window_minutes=2, resolution_seconds=8000),
             enumerator=lambda *a: ["fn"], reader=reader, now=NOW, clock=lambda: 0.0)
    assert captured["Invocations"] == 120


def test_discovery_declares_the_list_metrics_horizon():
    """alpha-engine-config-I12856: the enumeration sees two weeks of activity,
    never more, and a config may only shorten that."""
    from console.adapters import cloudwatch_metrics as cw
    assert cw._discovery_horizon_days({}) == 14.0
    assert cw._discovery_horizon_days({"discovery_horizon_days": 7}) == 7.0
    assert cw._discovery_horizon_days({"discovery_horizon_days": 90}) == 14.0
    assert cw._discovery_horizon_days({"discovery_horizon_days": "x"}) == 14.0


# --------------------------------------------- co-dimensioned metric series ---
# alpha-engine-config-I12852: a CloudWatch metric is identified by its FULL
# dimension set, and GetMetricData matches it exactly. Rules on a custom event
# bus publish only `{EventBusName, RuleName}`, so reading `{RuleName}` alone
# returned nothing and every such rule rendered NEVER_RAN while it fired.


class _FakePaginator:
    def __init__(self, metrics):
        self._metrics = metrics

    def paginate(self, **_kwargs):
        yield {"Metrics": self._metrics}


class _FakeCloudWatch:
    def __init__(self, metrics, series):
        self._metrics = metrics
        # frozenset(dimension pairs) -> [(timestamp, value), ...]
        self._series = series
        self.requested: list[list[dict]] = []

    def get_paginator(self, _name):
        return _FakePaginator(self._metrics)

    def get_metric_data(self, MetricDataQueries, StartTime, EndTime):
        out = []
        for q in MetricDataQueries:
            dims = q["MetricStat"]["Metric"]["Dimensions"]
            self.requested.append(dims)
            key = frozenset((d["Name"], d["Value"]) for d in dims)
            points = self._series.get(key, [])
            out.append({
                "Id": q["Id"],
                "Timestamps": [t for t, _ in points],
                "Values": [v for _, v in points],
            })
        return {"MetricDataResults": out}


def _default_pair(monkeypatch, fake):
    # `_default_cloudwatch` only checks that boto3 imports (the `[aws]` extra);
    # CI installs `[test]` alone, so a stand-in module satisfies the import and
    # the client itself is the fake below.
    import sys
    import types

    monkeypatch.setitem(sys.modules, "boto3", sys.modules.get("boto3") or types.ModuleType("boto3"))
    monkeypatch.setattr(cw, "_aws_client", lambda *_a, **_k: fake)
    return cw._default_cloudwatch("us-east-1")


def _q(value, qid="w0i"):
    return cw.MetricQuery(
        query_id=qid, namespace="AWS/Events", dimension_name="RuleName",
        dimension_value=value, metric_name="Invocations", period_seconds=300,
    )


def test_a_custom_bus_rule_is_read_through_its_full_dimension_set(monkeypatch):
    t1 = NOW - timedelta(hours=1)
    fake = _FakeCloudWatch(
        metrics=[{"Dimensions": [
            {"Name": "EventBusName", "Value": "alerts"},
            {"Name": "RuleName", "Value": "alert-log"},
        ]}],
        series={frozenset({("EventBusName", "alerts"), ("RuleName", "alert-log")}):
                [(t1, 52.0)]},
    )
    enumerator, reader = _default_pair(monkeypatch, fake)
    assert enumerator("AWS/Events", "Invocations", "RuleName") == ["alert-log"]
    data = reader([_q("alert-log")], NOW - timedelta(days=1), NOW)
    assert data == {"w0i": [(t1.isoformat(), 52.0)]}
    assert fake.requested == [[
        {"Name": "RuleName", "Value": "alert-log"},
        {"Name": "EventBusName", "Value": "alerts"},
    ]]


def test_a_value_with_a_single_dimension_series_is_read_exactly_as_before(monkeypatch):
    """Lambda publishes `{FunctionName}` AND `{FunctionName, Resource}`; the
    single-dimension series is the whole-function total and stays the read."""
    t1 = NOW - timedelta(hours=2)
    fake = _FakeCloudWatch(
        metrics=[
            {"Dimensions": [{"Name": "RuleName", "Value": "r"}]},
            {"Dimensions": [{"Name": "RuleName", "Value": "r"},
                            {"Name": "EventBusName", "Value": "b"}]},
        ],
        series={frozenset({("RuleName", "r")}): [(t1, 3.0)]},
    )
    enumerator, reader = _default_pair(monkeypatch, fake)
    enumerator("AWS/Events", "Invocations", "RuleName")
    data = reader([_q("r")], NOW - timedelta(days=1), NOW)
    assert data == {"w0i": [(t1.isoformat(), 3.0)]}
    assert fake.requested == [[{"Name": "RuleName", "Value": "r"}]]


def test_several_co_dimensioned_series_sum_into_one_query(monkeypatch):
    """The same rule name on two buses is one dimension value with two series;
    the caller still sees one series per query id, summed bucket by bucket."""
    t1, t2 = NOW - timedelta(hours=1), NOW - timedelta(hours=3)
    fake = _FakeCloudWatch(
        metrics=[
            {"Dimensions": [{"Name": "EventBusName", "Value": "a"},
                            {"Name": "RuleName", "Value": "r"}]},
            {"Dimensions": [{"Name": "EventBusName", "Value": "b"},
                            {"Name": "RuleName", "Value": "r"}]},
        ],
        series={
            frozenset({("EventBusName", "a"), ("RuleName", "r")}): [(t1, 2.0), (t2, 1.0)],
            frozenset({("EventBusName", "b"), ("RuleName", "r")}): [(t1, 5.0)],
        },
    )
    enumerator, reader = _default_pair(monkeypatch, fake)
    enumerator("AWS/Events", "Invocations", "RuleName")
    data = reader([_q("r")], NOW - timedelta(days=1), NOW)
    assert data == {"w0i": [(t1.isoformat(), 7.0), (t2.isoformat(), 1.0)]}


def test_an_unread_query_still_answers_with_an_empty_series(monkeypatch):
    """`has_history_read` keys on presence: a query CloudWatch answered with no
    datapoints must still come back, as `[]`, never be dropped."""
    fake = _FakeCloudWatch(
        metrics=[{"Dimensions": [{"Name": "EventBusName", "Value": "x"},
                                 {"Name": "RuleName", "Value": "quiet"}]}],
        series={},
    )
    enumerator, reader = _default_pair(monkeypatch, fake)
    enumerator("AWS/Events", "Invocations", "RuleName")
    assert reader([_q("quiet", "h0i")], NOW - timedelta(days=30), NOW) == {"h0i": []}


def test_an_unnamed_region_links_to_the_region_the_sdk_read(monkeypatch):
    """A preset names no region; its evidence link must name the region the
    SDK client actually read (`AWS_DEFAULT_REGION` included), not a second
    reading of one environment variable that can disagree with it (#408 r2)."""
    import types

    fake = _FakeCloudWatch(metrics=[{"Dimensions": [{"Name": "FunctionName", "Value": "f"}]}],
                           series={frozenset({("FunctionName", "f")}): [(NOW, 1.0)]})
    fake.meta = types.SimpleNamespace(region_name="eu-west-2")
    _default_pair(monkeypatch, fake)
    monkeypatch.setattr(cw, "_CACHE", {})
    result = cw.fetch({"_name": "region-probe"}, now=NOW)
    assert result.entities[0].provenance.evidence.startswith("https://eu-west-2.console.")
