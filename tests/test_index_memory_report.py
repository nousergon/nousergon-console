"""The deploy's index readout names the biggest sources (alpha-engine-config-I15010).

Tests cover:
- multiple sources in the by-source breakdown
- shared versus distinct provenance objects (distinct-prov column)
- adapter grouping
- main() round-trip via pickle
"""
from __future__ import annotations

import pickle
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

from console import index_memory_report
from console.config import build_index

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Helpers – build a minimal fake Index that report() can consume without
# importing the real Index / Entity classes.
# ---------------------------------------------------------------------------

def _make_provenance(source: str) -> SimpleNamespace:
    return SimpleNamespace(source=source)


def _make_entity(key: str, provenance: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(key=key, provenance=provenance)


def _make_claim(entity: SimpleNamespace, adapter: str = "test-adapter") -> SimpleNamespace:
    return SimpleNamespace(entity=entity, adapter=adapter)


def _make_index(
    entities: dict[str, Any],
    claims: dict[str, list[Any]],
) -> SimpleNamespace:
    """Return an object whose vars() look like a real Index to report()."""
    return SimpleNamespace(_entities=entities, _claims=claims)


# ---------------------------------------------------------------------------
# Unit tests using stubs (no filesystem, no build_index)
# ---------------------------------------------------------------------------

def test_report_multiple_sources_appear_in_output() -> None:
    """Each source should produce its own row in the report."""
    prov_a = _make_provenance("source-alpha")
    prov_b = _make_provenance("source-beta")
    entities = {
        "e1": _make_entity("e1", prov_a),
        "e2": _make_entity("e2", prov_a),
        "e3": _make_entity("e3", prov_b),
    }
    index = _make_index(entities, {})
    lines = index_memory_report.report(index)  # type: ignore[arg-type]
    joined = "\n".join(lines)
    assert "source-alpha" in joined, "source-alpha must appear in report"
    assert "source-beta" in joined, "source-beta must appear in report"


def test_report_distinct_prov_shared_objects() -> None:
    """When multiple entities share one provenance object, distinct-prov should be 1."""
    shared_prov = _make_provenance("source-shared")
    entities = {
        "e1": _make_entity("e1", shared_prov),
        "e2": _make_entity("e2", shared_prov),
        "e3": _make_entity("e3", shared_prov),
    }
    index = _make_index(entities, {})
    lines = index_memory_report.report(index)  # type: ignore[arg-type]
    # Find the source-shared line and confirm distinct-prov is 1
    src_lines = [l for l in lines if "source-shared" in l]
    assert src_lines, "source-shared row must be present"
    # The distinct-prov value is formatted as "     1 distinct-prov"
    assert "1 distinct-prov" in src_lines[0], (
        f"Expected 1 distinct provenance object; got: {src_lines[0]!r}"
    )


def test_report_distinct_prov_distinct_objects() -> None:
    """When each entity has its own provenance object, distinct-prov equals entity count."""
    source = "source-distinct"
    entities = {
        f"e{i}": _make_entity(f"e{i}", _make_provenance(source))
        for i in range(4)
    }
    index = _make_index(entities, {})
    lines = index_memory_report.report(index)  # type: ignore[arg-type]
    src_lines = [l for l in lines if source in l]
    assert src_lines, "source-distinct row must be present"
    assert "4 distinct-prov" in src_lines[0], (
        f"Expected 4 distinct provenance objects; got: {src_lines[0]!r}"
    )


def test_report_distinct_prov_mixed_sharing() -> None:
    """Two sources: one shares provenance, the other does not."""
    shared_prov = _make_provenance("src-shared")
    entities: dict[str, Any] = {
        "s1": _make_entity("s1", shared_prov),
        "s2": _make_entity("s2", shared_prov),
        "d1": _make_entity("d1", _make_provenance("src-distinct")),
        "d2": _make_entity("d2", _make_provenance("src-distinct")),
    }
    index = _make_index(entities, {})
    lines = index_memory_report.report(index)  # type: ignore[arg-type]
    shared_lines = [l for l in lines if "src-shared" in l]
    distinct_lines = [l for l in lines if "src-distinct" in l]
    assert shared_lines and "1 distinct-prov" in shared_lines[0], (
        f"src-shared: expected 1 distinct prov; got {shared_lines}"
    )
    assert distinct_lines and "2 distinct-prov" in distinct_lines[0], (
        f"src-distinct: expected 2 distinct prov; got {distinct_lines}"
    )


def test_report_entity_and_claim_counts_by_source() -> None:
    """Entity and claim counts must appear together on the same source row."""
    prov = _make_provenance("src-counts")
    ent1 = _make_entity("e1", prov)
    ent2 = _make_entity("e2", prov)
    claim1 = _make_claim(ent1)
    claim2 = _make_claim(ent2)
    entities: dict[str, Any] = {"e1": ent1, "e2": ent2}
    claims: dict[str, list[Any]] = {"e1": [claim1], "e2": [claim2]}
    index = _make_index(entities, claims)
    lines = index_memory_report.report(index)  # type: ignore[arg-type]
    src_lines = [l for l in lines if "src-counts" in l]
    assert src_lines, "src-counts row must appear"
    row = src_lines[0]
    assert "entities" in row and "claims" in row and "distinct-prov" in row, (
        f"Row must show entities, claims, distinct-prov: {row!r}"
    )


def test_report_header_line_present() -> None:
    """The source-rows header line must be present so the table is self-describing."""
    index = _make_index({}, {})
    lines = index_memory_report.report(index)  # type: ignore[arg-type]
    assert any("distinct-provenance" in l for l in lines), (
        "Header line describing distinct-provenance column must be present"
    )


# ---------------------------------------------------------------------------
# Integration tests that use the real index from config.example.yaml
# ---------------------------------------------------------------------------

def test_report_lists_attributes_counts_and_sources(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(ROOT)
    index = build_index(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    path = tmp_path / "last_index.pickle"
    path.write_bytes(pickle.dumps({"version": 1, "digest": "x", "index": index}))
    assert index_memory_report.main(str(path)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("attrs: ")
    assert out[1].startswith("entities=")
    assert any("registry.d" in line for line in out[2:])


def test_report_groups_claims_by_adapter(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(ROOT)
    index = build_index(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    lines = index_memory_report.report(index)
    assert any(line.lstrip().startswith("adapter ") for line in lines)


def test_report_integration_distinct_prov_column(monkeypatch):
    """Integration: the real index report must include distinct-prov in source rows."""
    monkeypatch.chdir(ROOT)
    index = build_index(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    lines = index_memory_report.report(index)
    source_data_lines = [
        l for l in lines
        if "distinct-prov" in l and not l.startswith("source rows:")
    ]
    assert source_data_lines, (
        "At least one source data row with distinct-prov must appear in the real index report"
    )
