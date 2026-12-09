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


def _fake_index(shared: bool):
    from types import SimpleNamespace

    from console.model.entity import Entity, Provenance

    def prov(src: str) -> Provenance:
        return Provenance(source=src, as_of=None, evidence=None)

    def ent(i: str, p: Provenance) -> Entity:
        e = Entity.__new__(Entity)
        object.__setattr__(e, "id", i)
        object.__setattr__(e, "provenance", p)
        return e

    shared_a = prov("src-a")
    ents = {}
    claims = {}
    for i in range(3):
        e = ent(f"a{i}", shared_a if shared else prov("src-a"))
        ents[e.id] = e
        claims[e.id] = [SimpleNamespace(entity=e, adapter="ad-a")]
    e = ent("b0", prov("src-b"))
    ents[e.id] = e
    claims[e.id] = [SimpleNamespace(entity=e, adapter="ad-b")]
    return SimpleNamespace(_entities=ents, _claims=claims)


def test_report_counts_provenance_by_source_shared_and_distinct():
    shared = index_memory_report.report(_fake_index(True))  # type: ignore[arg-type]
    distinct = index_memory_report.report(_fake_index(False))  # type: ignore[arg-type]
    # 4 entities + 4 claims = 8 references either way.
    assert any("distinct_objects=2 references=8" in x for x in shared)
    assert any("distinct_objects=4 references=8" in x for x in distinct)
    row_a = next(x for x in shared if x.endswith("src-a") and "entities" in x)
    assert "3 entities" in row_a and "3 claims" in row_a
    assert "1 provenance objects/6 refs" in row_a
    row_a2 = next(x for x in distinct if x.endswith("src-a") and "entities" in x)
    assert "3 provenance objects/6 refs" in row_a2
    row_b = next(x for x in shared if x.endswith("src-b") and "entities" in x)
    assert "1 provenance objects/2 refs" in row_b


def test_report_groups_claims_by_adapter(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(ROOT)
    index = build_index(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    lines = index_memory_report.report(index)
    assert any(line.lstrip().startswith("adapter ") for line in lines)
