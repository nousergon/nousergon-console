"""checks-envelope adapter tests — recorded envelopes, no live bucket.

Fixtures use synthetic check ids only (this repo is public; no fleet topology).
Envelope shape matches the fleet check-result contract (schema_version 1).
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from console.adapters import checks_envelope
from console.config import ADAPTERS
from console.index.graph import Index
from console.model.envelope import AdapterStatus
from console.model.kinds import Kind, State
from console.render.html import is_exception, landing_exceptions

NOW = datetime(2026, 7, 31, 12, 0, 0, tzinfo=timezone.utc)
BUCKET = "fixture-bucket"
PREFIX = "ops/checks/"

OK_BODY = {
    "schema_version": 1,
    "check_id": "comp-alpha",
    "label": "Alpha check",
    "ran_at": "2026-07-31T11:30:00+00:00",
    "status": "ok",
    "summary": "all clear",
    "cadence_minutes": 60,
    "deep_link": "https://example.test/alpha",
    "findings": [],
}
ATTN_BODY = {
    "schema_version": 1,
    "check_id": "comp-beta",
    "label": "Beta check",
    "ran_at": "2026-07-31T11:00:00+00:00",
    "status": "attention",
    "summary": "one finding",
    "cadence_minutes": 60,
    "deep_link": None,
    "findings": [{"key": "x", "detail": "y"}],
}
ERR_BODY = {
    "schema_version": 1,
    "check_id": "comp-gamma",
    "label": "Gamma check",
    "ran_at": "2026-07-31T11:45:00+00:00",
    "status": "error",
    "summary": "broken",
    "cadence_minutes": 60,
    "findings": [],
}
STALE_OK_BODY = {
    # status ok, but ran_at far older than cadence → STALE wins
    "schema_version": 1,
    "check_id": "comp-stale",
    "label": "Stale check",
    "ran_at": "2026-07-30T00:00:00+00:00",
    "status": "ok",
    "summary": "last write was fine",
    "cadence_minutes": 60,
    "findings": [],
}

BODIES = {
    f"{PREFIX}comp-alpha/latest.json": OK_BODY,
    f"{PREFIX}comp-beta/latest.json": ATTN_BODY,
    f"{PREFIX}comp-gamma/latest.json": ERR_BODY,
    f"{PREFIX}comp-stale/latest.json": STALE_OK_BODY,
}


def _lister(bucket, prefix):
    assert bucket == BUCKET
    return [(k, v.get("ran_at")) for k, v in BODIES.items()]


def _reader(bucket, key):
    assert bucket == BUCKET
    return dict(BODIES[key])


def _cfg(**extra):
    return {
        "bucket": BUCKET,
        "prefix": PREFIX,
        "key_pattern": r"ops/checks/(?P<component_id>[^/]+)/latest\.json",
        "staleness_factor": 1.5,
        **extra,
    }


def _by_id(result):
    return {e.id: e for e in result.entities}


def test_envelopes_become_components_keyed_by_check_id():
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    assert result.status is AdapterStatus.OK
    components = {e.id for e in result.entities if e.kind is Kind.COMPONENT}
    assert components == {"comp-alpha", "comp-beta", "comp-gamma", "comp-stale"}


def test_status_maps_onto_closed_vocabulary():
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    by_id = _by_id(result)
    assert by_id["comp-alpha"].state is State.HEALTHY
    assert by_id["comp-beta"].state is State.DEGRADED
    assert by_id["comp-gamma"].state is State.FAILED


def test_stale_beats_last_ok_status():
    """A dying check's last write is almost always ok — ran_at + cadence mark
    it STALE when publishing stops (fleet_check_result contract)."""
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    # Past its cadence the component is MISSED — the schedule fired or should
    # have and no run started, a failure UPSTREAM of the component. Not
    # STALLED (nothing reported a start), not FAILED (it never began).
    assert _by_id(result)["comp-stale"].state is State.MISSED


def test_four_field_row_contract_on_component():
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    alpha = _by_id(result)["comp-alpha"]
    assert alpha.provenance.source.startswith("s3://")
    assert alpha.provenance.as_of == "2026-07-31T11:30:00+00:00"
    assert alpha.provenance.evidence == "https://example.test/alpha"
    assert alpha.state is State.HEALTHY


def test_check_id_used_verbatim_never_minted():
    # Path segment and body check_id agree; the body wins when both present,
    # and nothing invents a third identifier (§3.6).
    def reader(b, k):
        body = dict(OK_BODY)
        body["check_id"] = "comp-alpha"  # verbatim
        return body

    result = checks_envelope.fetch(
        _cfg(), lister=lambda b, p: [(f"{PREFIX}comp-alpha/latest.json", None)],
        reader=reader, now=NOW,
    )
    components = [e for e in result.entities if e.kind is Kind.COMPONENT]
    assert [c.id for c in components] == ["comp-alpha"]


def test_artifact_and_run_emitted_with_edges():
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    arts = {e.id for e in result.entities if e.kind is Kind.ARTIFACT}
    runs = [e for e in result.entities if e.kind is Kind.RUN]
    assert f"{PREFIX}comp-alpha/latest.json" in arts
    assert any(r.id.startswith("comp-alpha@") for r in runs)
    rels = {(e.source, e.rel, e.target) for e in result.edges}
    assert ("comp-alpha", "produces", f"{PREFIX}comp-alpha/latest.json") in rels
    assert any(s.startswith("comp-alpha@") and rel == "belongs-to" and t == "comp-alpha"
               for s, rel, t in rels)
    # alpha-engine-config-I8768: the run's own `belongs-to` edge above makes
    # the COMPONENT relation-reachable (its reverse lands on the component,
    # `index/graph.py::_add_edge`), never the run itself — a run with only
    # that outbound edge has no inbound edge at all. The component's mirror
    # `produces` declaration is what closes it.
    (run,) = [e for e in result.entities if e.kind is Kind.RUN and e.id.startswith("comp-alpha@")]
    assert ("comp-alpha", "produces", run.id) in rels


def _build_index(result) -> Index:
    index = Index()
    index.add_result(result)
    return index


def test_artifact_state_is_freshness_not_the_envelope_status():
    """§5.2 (alpha-engine-config-I8979): the artifact's state is FRESH/STALE
    from last_modified vs cadence, never the verdict inside the body. A fresh
    `latest.json` reporting an `error` verdict is still a healthy artifact."""
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    by_id = _by_id(result)
    gamma_component = by_id["comp-gamma"]
    gamma_artifact = by_id[f"{PREFIX}comp-gamma/latest.json"]
    assert gamma_component.state is State.FAILED
    assert gamma_artifact.state == "fresh"
    assert gamma_artifact.state != gamma_component.state_value


def test_stale_artifact_freshness_independent_of_ok_status():
    """comp-stale reports status ok (its component is MISSED on staleness) —
    the artifact's own freshness reasons from the SAME last_modified/cadence
    and lands on `stale`, not on the component's status or derived state."""
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    by_id = _by_id(result)
    assert by_id[f"{PREFIX}comp-stale/latest.json"].state == "stale"


def test_degraded_envelope_collapses_to_one_exception_row():
    """The 133-of-139 defect: one DEGRADED envelope minted a component, a run
    and an artifact that all rendered as exceptions. Now only the component
    row (the verdict) lists; the fresh artifact and the redundant run do not."""
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    index = _build_index(result)
    exceptions = landing_exceptions(index)
    beta_rows = [e for e in exceptions if e.detail.get("check_id") == "comp-beta"
                 or e.id == "comp-beta"]
    assert [e.kind for e in beta_rows] == [Kind.COMPONENT]
    # The run stays fully present and reachable in the index — only the
    # exception VIEW collapses (§4.3), never the underlying graph.
    (run,) = [e for e in index.all()
              if e.kind is Kind.RUN and e.id.startswith("comp-beta@")]
    assert run.state is State.DEGRADED
    assert is_exception(run)  # still an exception in isolation
    assert run not in exceptions  # but suppressed as a component echo
    edges = {(e.source, e.rel, e.target) for e in index.related(run.id)}
    assert (run.id, "belongs-to", "comp-beta") in edges


def test_transient_run_failure_under_healthy_component_still_lists():
    """A run that disagrees with its (now-healthy) component is a different
    fact — a transient — and must still list even though the component does
    not (alpha-engine-config-I8979)."""
    from console.model.entity import Edge, Entity, Provenance

    now_iso = "2026-07-31T12:00:00+00:00"
    component = Entity(
        kind=Kind.COMPONENT, id="comp-recovered", state=State.HEALTHY,
        provenance=Provenance(source="s3://x", as_of=now_iso, evidence="s3://x/comp-recovered"),
    )
    run = Entity(
        kind=Kind.RUN, id="comp-recovered@2026-07-31T11:00:00+00:00", state=State.FAILED,
        provenance=Provenance(source="s3://x", as_of="2026-07-31T11:00:00+00:00",
                               evidence="s3://x/comp-recovered"),
    )
    index = Index()
    from console.model.envelope import AdapterResult, ClaimClass
    index.add_result(AdapterResult(
        claim_class=ClaimClass.OBSERVATION, fetched_at=now_iso, name="checks",
        status=AdapterStatus.OK, entities=(component, run),
        edges=(Edge(source=run.id, rel="belongs-to", target=component.id),),
    ))
    exceptions = landing_exceptions(index)
    assert run in exceptions
    assert component not in exceptions


def test_unreadable_body_is_unreported_not_dropped():
    def bad_reader(b, k):
        raise RuntimeError("access denied")

    result = checks_envelope.fetch(
        _cfg(),
        lister=lambda b, p: [(f"{PREFIX}comp-x/latest.json", "2026-07-31T11:00:00Z")],
        reader=bad_reader,
        now=NOW,
    )
    assert result.status is AdapterStatus.OK
    by_id = _by_id(result)
    assert by_id["comp-x"].state is State.UNREPORTED
    assert "body" in result.unavailable


def test_lister_failure_is_failed_not_empty():
    def boom(b, p):
        raise RuntimeError("bucket unreachable")

    result = checks_envelope.fetch(
        _cfg(), lister=boom, reader=_reader, now=NOW,
    )
    assert result.status is AdapterStatus.FAILED
    assert "source" in result.unavailable
    assert result.entities == ()


def test_missing_bucket_is_failed():
    result = checks_envelope.fetch(
        {"prefix": PREFIX}, lister=_lister, reader=_reader, now=NOW,
    )
    assert result.status is AdapterStatus.FAILED


def test_no_lister_or_reader_is_failed(monkeypatch):
    # With no injectable lister/reader the adapter falls back to the boto3
    # default. Force the "boto3 absent" path so the test is hermetic.
    monkeypatch.setattr(checks_envelope, "_default_s3", lambda: (None, None))
    result = checks_envelope.fetch(_cfg(), now=NOW)
    assert result.status is AdapterStatus.FAILED
    assert "lister" in result.unavailable
    assert "reader" in result.unavailable


def test_unmatched_keys_skipped():
    result = checks_envelope.fetch(
        _cfg(),
        lister=lambda b, p: [("other/path/file.txt", "2026-07-31T11:00:00Z")],
        reader=_reader,
        now=NOW,
    )
    assert result.entities == ()


def test_body_without_check_id_falls_back_to_path_group():
    def reader(b, k):
        body = dict(OK_BODY)
        del body["check_id"]
        return body

    result = checks_envelope.fetch(
        _cfg(),
        lister=lambda b, p: [(f"{PREFIX}from-path/latest.json", None)],
        reader=reader,
        now=NOW,
    )
    components = [e for e in result.entities if e.kind is Kind.COMPONENT]
    assert [c.id for c in components] == ["from-path"]


def test_checks_envelope_is_registered():
    assert "checks-envelope" in ADAPTERS


def _decided_index(component_state):
    """A declared component (registry claim) plus the run and envelope artifact
    a check envelope minted for it before it was declared off."""
    from console.model.entity import Edge, Entity, Provenance
    from console.model.envelope import AdapterResult, ClaimClass

    at = "2026-08-06T09:26:14+00:00"
    declared = Entity(
        kind=Kind.COMPONENT, id="comp-gone", state=component_state,
        provenance=Provenance(source="registry", as_of=None, evidence="file://registry"),
    )
    # The component's latest observation is HEALTHY and later than the run,
    # so the run is NOT a component echo (I8979) and lists on its own merit.
    observed = Entity(
        kind=Kind.COMPONENT, id="comp-gone", state=State.HEALTHY,
        provenance=Provenance(source="s3://x", as_of="2026-08-07T09:26:14+00:00",
                              evidence="s3://x/comp-gone"),
    )
    run = Entity(
        kind=Kind.RUN, id=f"comp-gone@{at}", state=State.DEGRADED,
        provenance=Provenance(source="s3://x", as_of=at, evidence="s3://x/comp-gone"),
    )
    artifact = Entity(
        kind=Kind.ARTIFACT, id=f"{PREFIX}comp-gone/latest.json", state="stale",
        provenance=Provenance(source="s3://x", as_of=at, evidence="s3://x/comp-gone"),
    )
    index = Index()
    index.add_result(AdapterResult(
        claim_class=ClaimClass.DECLARATION, fetched_at=at, name="registry",
        status=AdapterStatus.OK, entities=(declared,),
    ))
    index.add_result(AdapterResult(
        claim_class=ClaimClass.OBSERVATION, fetched_at=at, name="checks",
        status=AdapterStatus.OK, entities=(observed, run, artifact),
        edges=(Edge(source=run.id, rel="belongs-to", target="comp-gone"),
               Edge(source="comp-gone", rel="produces", target=artifact.id)),
    ))
    return index, run, artifact


@pytest.mark.parametrize("decided", [State.RETIRED, State.DISABLED, State.DEPRECATED])
def test_run_and_artifact_of_a_component_declared_off_leave_the_exception_view(decided):
    """alpha-engine-config-I12830: the component left the list when it was
    declared off; its last run and its envelope artifact must leave with it.
    Both stay in the index and remain exceptions in isolation."""
    index, run, artifact = _decided_index(decided)
    assert index.entity("comp-gone").state is decided
    exceptions = landing_exceptions(index)
    ids = {e.id for e in exceptions}
    assert run.id not in ids and artifact.id not in ids
    assert is_exception(index.entity(run.id))
    assert is_exception(index.entity(artifact.id))


def test_run_and_artifact_of_an_in_service_component_still_list():
    """Without a declared lifecycle the same rows are live facts and list."""
    index, run, artifact = _decided_index(State.UNREPORTED)
    ids = {e.id for e in landing_exceptions(index)}
    assert run.id in ids and artifact.id in ids


def test_artifact_with_one_in_service_producer_still_lists():
    """An artifact is residue only when EVERY producer is declared off."""
    from console.model.entity import Edge, Entity, Provenance
    from console.model.envelope import AdapterResult, ClaimClass

    index, run, artifact = _decided_index(State.RETIRED)
    live = Entity(
        kind=Kind.COMPONENT, id="comp-live", state=State.HEALTHY,
        provenance=Provenance(source="s3://y", as_of="2026-10-30T00:00:00+00:00",
                               evidence="s3://y"),
    )
    index.add_result(AdapterResult(
        claim_class=ClaimClass.OBSERVATION, fetched_at="2026-10-30T00:00:00+00:00",
        name="other", status=AdapterStatus.OK, entities=(live,),
        edges=(Edge(source="comp-live", rel="produces", target=artifact.id),),
    ))
    ids = {e.id for e in landing_exceptions(index)}
    assert artifact.id in ids
    assert run.id not in ids


def _event_driven_index(producer_cadences):
    """One envelope artifact reading `no-cadence-declared`, produced by one
    registry-declared component per entry in `producer_cadences`."""
    from console.model.entity import Edge, Entity, Provenance
    from console.model.envelope import AdapterResult, ClaimClass

    at = "2026-10-29T20:59:32+00:00"
    artifact = Entity(
        kind=Kind.ARTIFACT, id=f"{PREFIX}comp-event/latest.json",
        state="no-cadence-declared",
        provenance=Provenance(source="s3://x", as_of=at, evidence="s3://x/comp-event"),
    )
    index = Index()
    edges = []
    for n, cadence in enumerate(producer_cadences):
        cid = f"comp-event-{n}"
        detail = {"cadence": cadence} if cadence else {}
        index.add_result(AdapterResult(
            claim_class=ClaimClass.DECLARATION, fetched_at=at, name=f"registry-{n}",
            status=AdapterStatus.OK, entities=(Entity(
                kind=Kind.COMPONENT, id=cid, state=State.HEALTHY, detail=detail,
                provenance=Provenance(source="registry", as_of=None,
                                      evidence="file://registry")),),
        ))
        edges.append(Edge(source=cid, rel="produces", target=artifact.id))
    index.add_result(AdapterResult(
        claim_class=ClaimClass.OBSERVATION, fetched_at=at, name="checks",
        status=AdapterStatus.OK, entities=(artifact,), edges=tuple(edges),
    ))
    return index, artifact


def test_envelope_of_an_event_driven_producer_leaves_the_exception_view():
    """alpha-engine-config-I12858: a producer declared `cadence: event_driven`
    has no cadence to stamp, so `no-cadence-declared` is its declared answer."""
    index, artifact = _event_driven_index(["event_driven"])
    assert artifact.id not in {e.id for e in landing_exceptions(index)}
    assert is_exception(index.entity(artifact.id))


@pytest.mark.parametrize("cadences", [[None], ["event_driven", None], []])
def test_envelope_with_an_undeclared_or_no_producer_still_lists(cadences):
    index, artifact = _event_driven_index(cadences)
    assert artifact.id in {e.id for e in landing_exceptions(index)}


def test_a_stale_envelope_of_an_event_driven_producer_still_lists():
    """Only the one value folds: a stale or absent envelope is a real fact."""
    index, artifact = _event_driven_index(["event_driven"])
    import dataclasses
    index._entities[artifact.id] = dataclasses.replace(
        index.entity(artifact.id), state="stale")
    assert artifact.id in {e.id for e in landing_exceptions(index)}


# ------------------------------------------------ declared status aliases ---
# alpha-engine-config-I12852: a body under the checks prefix that publishes
# under its OWN contract's status vocabulary rendered UNREPORTED, because the
# adapter knew only ok/attention/error. A declared alias translates it.

_OWN_VOCAB = {
    "schema_version": "evidence.v1",
    "check_id": "comp-evidence",
    "ran_at": "2026-07-31T11:50:00+00:00",
    "status": "verified_sample",
    "cadence_minutes": 60,
}


def _one(body):
    key = f"{PREFIX}{body['check_id']}/latest.json"
    return (lambda b, p: [(key, body.get("ran_at"))]), (lambda b, k: dict(body))


def test_an_unknown_status_without_an_alias_stays_unreported():
    lister, reader = _one(_OWN_VOCAB)
    result = checks_envelope.fetch(_cfg(), lister=lister, reader=reader, now=NOW)
    assert _by_id(result)["comp-evidence"].state is State.UNREPORTED


def test_a_declared_alias_translates_the_published_status():
    lister, reader = _one(_OWN_VOCAB)
    result = checks_envelope.fetch(
        _cfg(status_aliases={"verified_sample": "ok", "unobserved": "attention"}),
        lister=lister, reader=reader, now=NOW,
    )
    comp = _by_id(result)["comp-evidence"]
    assert comp.state is State.HEALTHY
    assert comp.detail["status"] == "ok"
    assert comp.detail["status_as_published"] == "verified_sample"


def test_an_alias_onto_a_word_outside_the_vocabulary_is_ignored():
    """A mistyped target must not invent a state: the body stays UNREPORTED."""
    lister, reader = _one(_OWN_VOCAB)
    result = checks_envelope.fetch(
        _cfg(status_aliases={"verified_sample": "green"}),
        lister=lister, reader=reader, now=NOW,
    )
    assert _by_id(result)["comp-evidence"].state is State.UNREPORTED


def test_an_alias_never_hides_staleness():
    stale = {**_OWN_VOCAB, "ran_at": "2026-07-30T00:00:00+00:00"}
    lister, reader = _one(stale)
    result = checks_envelope.fetch(
        _cfg(status_aliases={"verified_sample": "ok"}),
        lister=lister, reader=reader, now=NOW,
    )
    assert _by_id(result)["comp-evidence"].state is State.MISSED


def test_a_missed_check_lists_once_not_as_component_run_and_artifact():
    """alpha-engine-config-I13097: comp-stale stopped publishing. Its
    component is MISSED; the last run (status ok, same as-of) and the stale
    envelope artifact only repeat that. The component lists, the other two
    stay in the index and remain exceptions on their own pages."""
    result = checks_envelope.fetch(
        _cfg(), lister=_lister, reader=_reader, now=NOW,
    )
    index = _build_index(result)
    ids = {e.id for e in landing_exceptions(index)}
    assert "comp-stale" in ids
    assert index.entity("comp-stale").state is State.MISSED
    artifact = index.entity(f"{PREFIX}comp-stale/latest.json")
    assert artifact.state == "stale" and is_exception(artifact)
    assert artifact.id not in ids
    runs = [e for e in index.all() if e.kind is Kind.RUN and e.id.startswith("comp-stale@")]
    assert runs and all(r.id not in ids for r in runs)


def test_a_degraded_run_of_a_missed_check_does_not_list_beside_it():
    """The live shape: the last publish said `attention`, then the producer
    died. One row, the MISSED component, which carries that verdict."""
    body = {**STALE_OK_BODY, "status": "attention",
            "findings": [{"key": "k", "detail": "d"}]}
    objects = {f"{PREFIX}comp-stale/latest.json": body}
    result = checks_envelope.fetch(
        _cfg(), now=NOW,
        lister=lambda b, p: [(k, body["ran_at"]) for k in objects],
        reader=lambda b, k: objects[k],
    )
    index = _build_index(result)
    (run,) = [e for e in index.all() if e.kind is Kind.RUN]
    assert run.state is State.DEGRADED and is_exception(run)
    assert [e.id for e in landing_exceptions(index)] == ["comp-stale"]


def test_a_fresh_envelope_of_a_missed_component_still_lists():
    """The artifact echo needs the artifact to be stale: a component MISSED
    for a reason other than its envelope's age keeps a fresh artifact out of
    the view anyway, and a stale artifact whose producer is not MISSED lists."""
    from console.model.entity import Edge, Entity, Provenance
    from console.model.envelope import AdapterResult, ClaimClass

    index = Index()
    comp = Entity(kind=Kind.COMPONENT, id="comp-x", state=State.DEGRADED,
                  provenance=Provenance(source="s3://x", as_of="2026-07-30T00:00:00+00:00",
                                        evidence="s3://x"))
    art = Entity(kind=Kind.ARTIFACT, id="ops/checks/comp-x/latest.json", state="stale",
                 provenance=Provenance(source="s3://x", as_of="2026-07-30T00:00:00+00:00",
                                       evidence="s3://x"),
                 detail={"check_id": "comp-x"})
    index.add_result(AdapterResult(
        claim_class=ClaimClass.OBSERVATION, fetched_at="2026-07-31T00:00:00+00:00",
        name="checks-envelope", status=AdapterStatus.OK, entities=(comp, art),
        edges=(Edge(source="comp-x", rel="produces", target=art.id),),
    ))
    index.finalize()
    ids = {e.id for e in landing_exceptions(index)}
    assert ids == {"comp-x", art.id}


@pytest.mark.parametrize(
    ("valid_until", "expected"),
    [
        # A dead check whose last record said ok, inside 1.5x cadence but past
        # the writer's own deadline: MISSED, never the stale ok.
        ("2026-07-31T11:45:00+00:00", State.MISSED),
        ("2026-07-31T12:30:00Z", State.HEALTHY),
        # Present but unreadable: no zone, not a time, wrong type.
        ("2026-07-31T12:30:00", State.UNREPORTED),
        ("tomorrow", State.UNREPORTED),
        (1785499200, State.UNREPORTED),
    ],
)
def test_valid_until_only_makes_a_record_stricter(valid_until, expected):
    body = {**OK_BODY, "valid_until": valid_until}
    result = checks_envelope.fetch(
        _cfg(), lister=lambda b, p: [(f"{PREFIX}comp-alpha/latest.json", None)],
        reader=lambda b, k: body, now=NOW,
    )
    assert _by_id(result)["comp-alpha"].state is expected
