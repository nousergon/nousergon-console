"""Entity and claim copy counts in the index memory report."""

from __future__ import annotations

import contextlib
from pathlib import Path

import yaml

from console import index_memory_report
from console.config import build_index
from console.index.graph import Index


ROOT = Path(__file__).resolve().parents[1]


def _example_index() -> Index:
    config = yaml.safe_load((ROOT / "config.example.yaml").read_text())
    with contextlib.chdir(ROOT):
        return build_index(config)


def test_report_labels_the_serialized_size_proxy() -> None:
    lines = index_memory_report.report(_example_index())
    assert lines[1].startswith("entities=")
    assert "serialized-size proxy" in lines[2]
    assert "not resident bytes" in lines[2]


def test_report_lists_entities_and_claims_by_source() -> None:
    lines = index_memory_report.report(_example_index())
    source_lines = [line for line in lines if "registry.d" in line]
    assert source_lines
    assert any(
        "entities" in line and "claims" in line for line in source_lines
    )


def test_report_lists_entities_and_claims_by_adapter() -> None:
    lines = index_memory_report.report(_example_index())
    adapter_lines = [line for line in lines if line.lstrip().startswith("adapter ")]
    assert adapter_lines
    assert any(
        "entities" in line and "claims" in line for line in adapter_lines
    )


def test_report_handles_an_empty_index() -> None:
    lines = index_memory_report.report(Index())
    assert len(lines) == 3
    assert lines[0].startswith("attrs: ")
    assert lines[1] == "entities=0 claim_lists=0 claims=0"
    assert "serialized-size proxy" in lines[2]
    assert not any(line.lstrip().startswith("adapter ") for line in lines)
