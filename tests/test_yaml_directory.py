"""yaml-directory adapter tests — fixture registry, hermetic (no live source)."""
from __future__ import annotations

import os
from pathlib import Path

from console.adapters import yaml_directory
from console.model.envelope import AdapterStatus
from console.model.kinds import Kind, State

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "example")
EXAMPLE_REGISTRY = [os.path.join(EXAMPLE, "registry.d"), os.path.join(EXAMPLE, "bindings.d")]


def test_reads_one_component_per_file():
    result = yaml_directory.fetch({"path": EXAMPLE_REGISTRY})
    assert result.status is AdapterStatus.OK
    ids = {e.id for e in result.entities}
    # comp-gamma (nousergon-console#56) demonstrates a `document-fields`
    # metrics binding — two deliberately split source documents combining
    # onto one component, alongside comp-alpha/comp-beta's plain rows.
    assert ids == {"comp-alpha", "comp-beta", "comp-gamma"}
    assert all(e.kind is Kind.COMPONENT for e in result.entities)


def test_facets_mapped_from_identity_fields():
    result = yaml_directory.fetch({"path": EXAMPLE_REGISTRY})
    alpha = next(e for e in result.entities if e.id == "comp-alpha")
    assert alpha.facets.get("substrate") == "lambda"
    assert alpha.facets.get("repo") == "example-repo"


def test_pipeline_mapped_to_facet(tmp_path: Path) -> None:
    (tmp_path / "c.yaml").write_text(
        "component_id: comp-x\nowner: x\npipeline: weekly-freshness-preflight\n"
    )
    result = yaml_directory.fetch({"path": str(tmp_path)})
    assert result.entities[0].facets["pipeline"] == "weekly-freshness-preflight"


def test_missing_pipeline_has_no_facet(tmp_path: Path) -> None:
    (tmp_path / "c.yaml").write_text("component_id: comp-x\nowner: x\n")
    result = yaml_directory.fetch({"path": str(tmp_path)})
    assert "pipeline" not in result.entities[0].facets


def test_unknown_pipeline_has_no_facet(tmp_path: Path) -> None:
    (tmp_path / "c.yaml").write_text(
        "component_id: comp-x\nowner: x\npipeline: unknown\n"
    )
    result = yaml_directory.fetch({"path": str(tmp_path)})
    assert "pipeline" not in result.entities[0].facets


def test_missing_directory_is_failed_state_not_exception():
    result = yaml_directory.fetch({"path": "/no/such/dir"})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == ("/no/such/dir: unreadable: FileNotFoundError",)
    assert result.entities == ()


def test_declared_lifecycle_renders_the_declared_state(tmp_path):
    (tmp_path / "old.yaml").write_text(
        "component_id: comp-old\nlifecycle: retired\nowner: x\n"
    )
    result = yaml_directory.fetch({"path": str(tmp_path)})
    ent = result.entities[0]
    # §8.3: DISABLED/DEPRECATED/RETIRED are DECLARED in the registry and
    # nothing else may produce them. ABSENT is a different finding entirely —
    # the registry expects it and the substrate lacks it.
    assert ent.state is State.RETIRED


def test_registry_row_is_declared_not_measured(tmp_path):
    # A registry declaration has no telemetry: state is UNKNOWN, as_of is None
    # (declared absence, §2.3), never a guessed freshness.
    (tmp_path / "c.yaml").write_text("component_id: comp-x\nlifecycle: in-service\n")
    result = yaml_directory.fetch({"path": str(tmp_path)})
    ent = result.entities[0]
    # An in-service row with no observation is UNREPORTED — "registered, in
    # service, emitting nothing", which IS the transparency-gap count. It is
    # never UNKNOWN: §8.3 forbids that escape hatch by name.
    assert ent.state is State.UNREPORTED
    assert ent.provenance.as_of is None


# ------------------- symbolic (calendar-aware) cadence, I7050/I7060 ----------
#
# The registry directory accepts the SAME `cadence:` grammar `declared-registry`
# already accepts, through the same translator (`console/calendar_cadence.py`).
# Why a component row needs it at all: most of the fleet's silent Lambdas are
# TRADING-DAY pipeline stages. Declaring `cadence_minutes: 1440` on one makes
# every Saturday and Sunday read as MISSED, so before this the only available
# declarations were a false alarm and silence — and silence is exactly the
# UNREPORTED transparency gap the cadence exists to close.

from datetime import datetime, timedelta, timezone  # noqa: E402

from console.index.cadence_state import resolve_cadence_state  # noqa: E402
from console.model.entity import Entity, Provenance  # noqa: E402

#: A weekday-only trading calendar — injected, so the test never depends on
#: whether the optional `pandas-market-calendars` extra is installed.
def _weekday_checker(day: str) -> bool:
    from datetime import date
    return date.fromisoformat(day).weekday() < 5


_SUNDAY = datetime(2026, 8, 16, 12, 0, tzinfo=timezone.utc)
_FRIDAY_RUN = datetime(2026, 8, 14, 21, 0, tzinfo=timezone.utc)


def _fetch_one(tmp_path, body: str, **kwargs):
    (tmp_path / "c.yaml").write_text(body)
    result = yaml_directory.fetch(
        {"path": str(tmp_path)}, **kwargs
    )
    return result.entities[0]


def test_symbolic_cadence_becomes_a_numeric_cadence_minutes(tmp_path):
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-weekday\nlifecycle: in-service\n"
        "cadence: weekday_sf\nsla_minutes_after_cron: 30\n",
        now=_SUNDAY, trading_day_checker=_weekday_checker,
    )
    assert isinstance(ent.detail["cadence_minutes"], float)
    assert ent.detail["cadence_minutes"] > 0


def test_a_literal_cadence_minutes_is_never_overridden_by_a_symbol(tmp_path):
    """§5.1: a declaration wins its own field. Every row already carrying a
    literal count keeps it byte-for-byte, so this change moves no existing row."""
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-both\nlifecycle: in-service\n"
        "cadence: weekday_sf\ncadence_minutes: 42\n",
        now=_SUNDAY, trading_day_checker=_weekday_checker,
    )
    assert ent.detail["cadence_minutes"] == 42


def test_event_driven_gets_no_cadence_minutes_at_all(tmp_path):
    """A component fired only by an event has no schedule to miss. It stays
    excluded from the audited population rather than being handed a
    manufactured one (`principles.md` §2.7)."""
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-event\nlifecycle: in-service\ncadence: event_driven\n",
        now=_SUNDAY, trading_day_checker=_weekday_checker,
    )
    assert "cadence_minutes" not in ent.detail


def test_event_driven_carries_the_raw_cadence_symbol_in_detail(tmp_path):
    """§8.3 ARMED (`alpha-engine-config-I7116`) needs to tell "declared
    event-driven" apart from "no cadence declared at all" — `cadence_minutes`
    alone cannot, since both are absent. The raw symbol is what
    `index/event_trigger.py` reads."""
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-event\nlifecycle: in-service\ncadence: event_driven\n",
    )
    assert ent.detail.get("cadence") == "event_driven"


def test_event_driven_with_no_anchor_declared_carries_no_anchor_key(tmp_path):
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-event\nlifecycle: in-service\ncadence: event_driven\n",
    )
    assert "event_trigger_anchor" not in ent.detail


def test_event_driven_anchor_is_carried_through(tmp_path):
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-event\nlifecycle: in-service\ncadence: event_driven\n"
        "event_trigger_anchor: some-repo--some-workflow\n",
    )
    assert ent.detail.get("event_trigger_anchor") == "some-repo--some-workflow"


def test_non_event_driven_cadence_never_carries_the_anchor_key(tmp_path):
    """A `weekday_sf` row declaring `event_trigger_anchor` by mistake (or by
    copy-paste) must not leak it into detail — only `event_driven` rows
    populate this key, which is what makes it a reliable discriminator for
    `index/event_trigger.py`."""
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-weekday\nlifecycle: in-service\ncadence: weekday_sf\n"
        "event_trigger_anchor: some-repo--some-workflow\n",
    )
    assert "event_trigger_anchor" not in ent.detail
    assert "cadence" not in ent.detail


def test_continuous_needs_its_interval_minutes(tmp_path):
    """`continuous` with no declared interval is unauditable, not hourly."""
    without = _fetch_one(
        tmp_path, "component_id: comp-c\nlifecycle: in-service\ncadence: continuous\n",
    )
    assert "cadence_minutes" not in without.detail
    with_interval = _fetch_one(
        tmp_path,
        "component_id: comp-c\nlifecycle: in-service\n"
        "cadence: continuous\ninterval_minutes: 15\n",
    )
    assert with_interval.detail["cadence_minutes"] == 15


def test_an_unknown_symbol_is_unauditable_not_guessed(tmp_path):
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-x\nlifecycle: in-service\ncadence: every_third_tuesday\n",
        now=_SUNDAY, trading_day_checker=_weekday_checker,
    )
    assert "cadence_minutes" not in ent.detail


def _silent_since(ent: Entity, last_run: datetime) -> Entity:
    """The merged shape `cloudwatch_metrics` + this adapter produce together:
    a declared cadence beside an observed silence (`index/cadence_state.py`)."""
    detail = dict(ent.detail)
    detail.update({"invocations": 0.0, "window_minutes": 1440,
                   "last_invocation": last_run.isoformat()})
    return Entity(kind=ent.kind, id=ent.id, state=ent.state,
                  provenance=Provenance(source="merged", as_of=None), detail=detail)


def test_a_weekday_component_silent_over_the_weekend_is_not_MISSED(tmp_path):
    """The acceptance case. Friday's run, read on Sunday: the trading calendar
    says no fire was expected in between, so this is HEALTHY."""
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-weekday\nlifecycle: in-service\ncadence: weekday_sf\n",
        now=_SUNDAY, trading_day_checker=_weekday_checker,
    )
    placed = resolve_cadence_state(_silent_since(ent, _FRIDAY_RUN), now=_SUNDAY)
    assert placed.state is State.HEALTHY


def test_the_same_silence_under_a_flat_daily_cadence_would_false_flag(tmp_path):
    """The defect being removed, measured rather than asserted: the only
    declaration available before this change turns an ordinary weekend into a
    MISSED page. Both rows, one clock, opposite verdicts."""
    flat = _fetch_one(
        tmp_path,
        "component_id: comp-weekday\nlifecycle: in-service\n"
        "cadence_minutes: 1440\ncadence_source: the pipeline's weekday cron\n",
    )
    placed = resolve_cadence_state(_silent_since(flat, _FRIDAY_RUN), now=_SUNDAY)
    assert placed.state is State.MISSED


# --------------------------- alias ids (alpha-engine-config-I8779) ----------
#
# `alias_ids:` on a registry row is the same substrate process publishing
# under a second name (`credential_health` -> `credential_liveness`), not a
# second component. Each alias needs its own declaration or its observation
# claim merges as UNREGISTERED.


def test_an_alias_mints_its_own_declaration_carrying_alias_of(tmp_path):
    (tmp_path / "c.yaml").write_text(
        "component_id: comp-parent\nlifecycle: in-service\n"
        "owner: brian\nalias_ids: [comp-alias-one, comp-alias-two]\n"
    )
    result = yaml_directory.fetch({"path": str(tmp_path)})
    ids = {e.id for e in result.entities}
    assert ids == {"comp-parent", "comp-alias-one", "comp-alias-two"}
    alias = next(e for e in result.entities if e.id == "comp-alias-one")
    assert alias.detail["alias_of"] == "comp-parent"
    # The alias carries the parent's declared facets and lifecycle, not a
    # blank row — it is the same declaration, addressed by a second name.
    assert alias.facets.get("owner") == "brian"
    assert alias.state == State.UNREPORTED


def test_an_alias_carries_an_alias_of_edge_to_its_parent(tmp_path):
    (tmp_path / "c.yaml").write_text(
        "component_id: comp-parent\nlifecycle: in-service\nalias_ids: [comp-alias]\n"
    )
    result = yaml_directory.fetch({"path": str(tmp_path)})
    assert any(
        e.source == "comp-alias" and e.rel == "alias-of" and e.target == "comp-parent"
        for e in result.edges
    )


def test_a_row_with_no_alias_ids_mints_no_extra_entity(tmp_path):
    (tmp_path / "c.yaml").write_text("component_id: comp-solo\nlifecycle: in-service\n")
    result = yaml_directory.fetch({"path": str(tmp_path)})
    assert {e.id for e in result.entities} == {"comp-solo"}


def test_a_single_string_alias_is_accepted_alongside_a_list(tmp_path):
    (tmp_path / "c.yaml").write_text(
        "component_id: comp-parent\nlifecycle: in-service\nalias_ids: comp-alias\n"
    )
    result = yaml_directory.fetch({"path": str(tmp_path)})
    assert {e.id for e in result.entities} == {"comp-parent", "comp-alias"}


def test_a_genuine_weekday_miss_is_still_caught(tmp_path):
    """Widening for the calendar must not blind the check: a weekday component
    last seen two full trading weeks ago is still MISSED."""
    ent = _fetch_one(
        tmp_path,
        "component_id: comp-weekday\nlifecycle: in-service\ncadence: weekday_sf\n",
        now=_SUNDAY, trading_day_checker=_weekday_checker,
    )
    placed = resolve_cadence_state(
        _silent_since(ent, _SUNDAY - timedelta(days=14)), now=_SUNDAY
    )
    assert placed.state is State.MISSED


# ------------------ several folders, one loader (nousergon-lib) ---------------
#
# A registry may span folders (a fleet-wide one beside a product's own). They
# are read together by `nousergon_lib.component_registry.load`, so a component
# declared in both is refused rather than one row silently shadowing the
# other, and a refused registry serves no rows at all.


def _two_folders(tmp_path: Path) -> tuple[Path, Path]:
    fleet, product = tmp_path / "fleet", tmp_path / "product"
    fleet.mkdir()
    product.mkdir()
    (fleet / "comp-north.yaml").write_text(
        "component_id: comp-north\nlifecycle: in-service\nalias_ids: [comp-north-old]\n"
    )
    (product / "comp-south.yaml").write_text(
        "component_id: comp-south\nlifecycle: retired\n"
    )
    return fleet, product


def test_component_in_two_folders_fails_the_source_naming_it_and_serves_no_rows(tmp_path):
    fleet, product = _two_folders(tmp_path)
    (product / "comp-north.yaml").write_text("component_id: comp-north\n")
    result = yaml_directory.fetch({"path": [str(fleet), str(product)]})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == (
        f"{product / 'comp-north.yaml'}: its component_id or an alias is also "
        f"declared by {fleet / 'comp-north.yaml'}",
    )
    assert result.entities == () and result.edges == () and result.descriptors == ()


def test_stray_non_yaml_file_fails_the_source(tmp_path):
    fleet, product = _two_folders(tmp_path)
    (product / "README.md").write_text("notes\n")
    result = yaml_directory.fetch({"path": [str(fleet), str(product)]})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == (f"{product / 'README.md'}: not a component file",)
    assert result.entities == ()


def test_valid_pair_of_folders_serves_every_row(tmp_path):
    fleet, product = _two_folders(tmp_path)
    result = yaml_directory.fetch({"path": [str(fleet), str(product)]})
    assert result.status is AdapterStatus.OK
    states = {e.id: e.state for e in result.entities}
    assert states == {
        "comp-north": State.UNREPORTED,
        "comp-north-old": State.UNREPORTED,
        "comp-south": State.RETIRED,
    }
    assert {d.component_id for d in result.descriptors} == {"comp-north", "comp-south"}


def test_failed_registry_source_leaves_the_rest_of_the_index_built(tmp_path):
    fleet, product = _two_folders(tmp_path)
    intact = tmp_path / "intact"
    intact.mkdir()
    (intact / "comp-east.yaml").write_text("component_id: comp-east\n")
    (product / "comp-north.yaml").write_text("component_id: comp-north\n")
    from console.config import build_index

    index = build_index({"registries": [
        {"name": "broken", "adapter": "yaml-directory", "path": [str(fleet), str(product)]},
        {"name": "intact", "adapter": "yaml-directory", "path": str(intact)},
    ]})
    assert index.broken_registries() == ["broken"]
    assert index.entity("comp-east") is not None
    assert index.entity("comp-south") is None


def test_retired_id_field_is_refused_by_the_preflight_and_ignored_when_serving(tmp_path):
    """A live config still carrying `id_field:` must not turn its registry red
    on the box; the strict pre-flight names the key so the line is deleted."""
    import pytest
    from console.config import ConfigError, build_index, validate_config

    fleet, _ = _two_folders(tmp_path)
    config = {"registry": {"name": "fleet", "adapter": "yaml-directory",
                           "path": str(fleet), "id_field": "component_id"}}
    with pytest.raises(ConfigError, match="fleet: yaml-directory no longer reads id_field"):
        validate_config(config)
    index = build_index(config)
    assert index.broken_registries() == []
    assert index.entity("comp-north") is not None


def test_strict_registry_check_refuses_an_alias_equal_to_another_rows_id(tmp_path):
    """`load` accepts this within one folder; the lib's strict check, which CI
    runs on the example registry, must not. A copy of the example rows with
    one alias naming the other row's id fails it."""
    import shutil

    from nousergon_lib.component_registry import check

    folder = tmp_path / "registry.d"
    shutil.copytree(EXAMPLE_REGISTRY[0], folder)
    assert check([folder], [Path(EXAMPLE_REGISTRY[1])]) == []
    alpha = folder / "comp-alpha.yaml"
    alpha.write_text(alpha.read_text() + "alias_ids: [comp-beta]\n")
    assert check([folder], [Path(EXAMPLE_REGISTRY[1])]) == [
        f"{folder / 'comp-beta.yaml'}: its component_id or an alias is also declared by {alpha}"
    ]
