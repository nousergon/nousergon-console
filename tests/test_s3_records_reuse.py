"""An unchanged source's parsed result is reused across rebuilds
(alpha-engine-config-I15468), and stops being reused the moment a re-parse
would give something different."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from console.adapters import s3_records
from console.index.graph import Index
from console.model.envelope import AdapterStatus

T0 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
KEY_A = "runs/2026-12-04/a.json"
KEY_B = "runs/2026-12-04/b.json"


def _cfg(**extra):
    return {
        "_name": "reuse-test",
        "bucket": "b",
        "prefix": "runs/",
        "kind": "run",
        "key_pattern": r"runs/(?P<date>[\d-]+)/(?P<name>\w+)\.json$",
        "id_template": "{name}",
        "state_field": "status",
        "as_of_field": "at",
        "cadence": "1h",
        **extra,
    }


class _Store:
    def __init__(self) -> None:
        self.listing = [(KEY_A, "2026-12-04T11:00:00+00:00"),
                        (KEY_B, "2026-12-04T11:00:00+00:00")]
        self.bodies = {KEY_A: {"status": "HEALTHY", "at": "2026-12-04T11:00:00Z"},
                       KEY_B: {"status": "HEALTHY", "at": "2026-12-04T11:00:00Z"}}
        self.gets = 0

    def lister(self, bucket, prefix):
        return list(self.listing)

    def reader(self, bucket, key):
        self.gets += 1
        return dict(self.bodies[key])


@pytest.fixture(autouse=True)
def _clear():
    s3_records._REUSE.clear()
    yield
    s3_records._REUSE.clear()


def _fetch(store, now, cfg=None):
    return s3_records.fetch(cfg or _cfg(), lister=store.lister, reader=store.reader,
                            now=now, reuse=True)


def test_unchanged_listing_returns_same_entities_without_reading():
    store = _Store()
    first = _fetch(store, T0)
    assert first.status is AdapterStatus.OK and store.gets == 2
    second = _fetch(store, T0 + timedelta(minutes=3))
    assert store.gets == 2
    assert second.entities is first.entities
    assert second.fetched_at != "" and second.status is AdapterStatus.OK


def test_changed_object_reparses():
    store = _Store()
    _fetch(store, T0)
    store.listing[1] = (KEY_B, "2026-12-04T12:01:00+00:00")
    store.bodies[KEY_B] = {"status": "FAILED", "at": "2026-12-04T12:01:00Z"}
    second = _fetch(store, T0 + timedelta(minutes=3))
    assert store.gets == 4
    assert {e.id: e.state.name for e in second.entities}["b"] == "FAILED"


def test_new_key_reparses():
    store = _Store()
    _fetch(store, T0)
    store.listing.append(("runs/2026-12-04/c.json", "2026-12-04T12:01:00+00:00"))
    store.bodies["runs/2026-12-04/c.json"] = {"status": "HEALTHY", "at": "x"}
    second = _fetch(store, T0 + timedelta(minutes=3))
    assert {e.id for e in second.entities} == {"a", "b", "c"}


def test_calendar_cadence_expires_after_max_window():
    store = _Store()
    cfg = _cfg(cadence="weekday_sf")
    _fetch(store, T0, cfg)
    _fetch(store, T0 + timedelta(seconds=s3_records.REUSE_MAX_SECONDS + 1), cfg)
    assert store.gets == 4


def test_flat_cadence_reuse_capped_at_max_window():
    store = _Store()
    _fetch(store, T0)
    _fetch(store, T0 + timedelta(seconds=s3_records.REUSE_MAX_SECONDS - 1))
    assert store.gets == 2
    _fetch(store, T0 + timedelta(seconds=s3_records.REUSE_MAX_SECONDS + 1))
    assert store.gets == 4


def test_expiry_never_crosses_utc_midnight():
    late = datetime(2026, 12, 4, 23, 50, tzinfo=timezone.utc)
    expiry = s3_records._reuse_expiry((), late, None, 1.0)
    assert expiry == datetime(2026, 12, 5, tzinfo=timezone.utc)


def test_warm_start_seeds_reuse_sharing_entities(tmp_path):
    from console.index import warm_start

    store = _Store()
    index = Index()
    index.add_result(_fetch(store, T0))
    path = str(tmp_path / "last_index.pickle")
    assert warm_start.save(index, path, "d1")
    s3_records._REUSE.clear()
    restored = warm_start.load(path, "d1")
    assert restored is not None
    again = _fetch(store, T0 + timedelta(minutes=3))
    assert store.gets == 2  # served from the restored entry, no GET
    restored_ents = {c.entity.id: c.entity for cl in restored._claims.values() for c in cl}
    assert all(restored_ents[e.id] is e for e in again.entities)


def test_warm_start_skips_reuse_when_parse_code_changed(tmp_path, monkeypatch):
    from console.index import warm_start

    store = _Store()
    index = Index()
    index.add_result(_fetch(store, T0))
    path = str(tmp_path / "last_index.pickle")
    assert warm_start.save(index, path, "d1")
    s3_records._REUSE.clear()
    monkeypatch.setattr(warm_start, "parse_digest", lambda: "other")
    assert warm_start.load(path, "d1") is not None
    _fetch(store, T0 + timedelta(minutes=3))
    assert store.gets == 4


def test_write_elsewhere_under_shared_prefix_still_reuses():
    store = _Store()
    _fetch(store, T0)
    store.listing.append(("runs/other-tool/x.txt", "2026-12-04T12:02:00+00:00"))
    _fetch(store, T0 + timedelta(minutes=3))
    assert store.gets == 2
    assert s3_records._REUSE.summary()["hit"] == 1


def test_one_entry_per_source():
    store = _Store()
    _fetch(store, T0)
    _fetch(store, T0 + timedelta(minutes=3), _cfg(cadence="2h"))
    _fetch(store, T0 + timedelta(minutes=6), _cfg(cadence="3h"))
    assert s3_records._REUSE.summary()["entries"] == 1


def test_config_change_is_a_different_entry():
    store = _Store()
    _fetch(store, T0)
    _fetch(store, T0 + timedelta(minutes=3), _cfg(cadence="2h"))
    assert store.gets == 4


def test_fresh_row_turning_stale_is_reevaluated():
    # No domain state: the row's state is freshness against a 1h cadence.
    cfg = _cfg(state_field=None, kind="artifact")
    store = _Store()
    first = _fetch(store, T0, cfg)
    assert {e.state for e in first.entities} == {"fresh"}
    # Same listing, but the rows have now outlived cadence x staleness factor.
    later = T0 + timedelta(hours=6)
    second = _fetch(store, later, cfg)
    assert store.gets == 4
    assert {e.state for e in second.entities} == {"stale"}


def test_flip_bounds_expiry_before_max_window():
    cfg = _cfg(state_field=None, kind="artifact")
    store = _Store()
    first = _fetch(store, T0, cfg)
    assert {e.state for e in first.entities} == {"fresh"}
    expiry = s3_records._reuse_expiry(first.entities, T0, 3600.0, 1.0)
    # as_of 11:00 + 1h = 12:00 == T0 -> expires immediately, not in 30 min.
    assert expiry <= T0 + timedelta(seconds=s3_records.REUSE_MAX_SECONDS)


def test_partial_pass_is_not_reused():
    store = _Store()
    real = store.reader

    def flaky(bucket, key):
        if key == KEY_B:
            raise OSError("boom")
        return real(bucket, key)

    s3_records.fetch(_cfg(), lister=store.lister, reader=flaky, now=T0, reuse=True)
    _fetch(store, T0 + timedelta(minutes=3))
    assert store.gets == 3  # 1 from the flaky pass, 2 from the re-read


def test_injected_lister_does_not_reuse_by_default():
    store = _Store()
    s3_records.fetch(_cfg(), lister=store.lister, reader=store.reader, now=T0)
    s3_records.fetch(_cfg(), lister=store.lister, reader=store.reader, now=T0)
    assert store.gets == 4


def test_index_shares_entities_across_rebuilds():
    store = _Store()
    old, new = Index(), Index()
    old.add_result(_fetch(store, T0))
    new.add_result(_fetch(store, T0 + timedelta(minutes=3)))
    old_ents = {c.entity.id: c.entity for cl in old._claims.values() for c in cl}
    new_ents = {c.entity.id: c.entity for cl in new._claims.values() for c in cl}
    assert all(old_ents[k] is new_ents[k] for k in old_ents)
