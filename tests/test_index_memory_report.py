"""The deploy's index readout names the biggest sources (alpha-engine-config-I15010)."""
from __future__ import annotations

import pickle
from pathlib import Path

import yaml

from console import index_memory_report
from console.config import build_index
from console.index import warm_start

ROOT = Path(__file__).resolve().parent.parent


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


def test_main_reads_a_cache_written_with_the_warm_start_header(tmp_path, capsys):
    index = build_index(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    path = tmp_path / "last_index.pickle"
    assert warm_start.save(index, str(path), "x")
    assert index_memory_report.main(str(path)) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith("attrs: ")
