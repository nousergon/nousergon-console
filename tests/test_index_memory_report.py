"""The deploy's index readout names the biggest sources (alpha-engine-config-I15010)."""
from __future__ import annotations

import pickle
from pathlib import Path

import yaml

from console import index_memory_report
from console.config import build_index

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
