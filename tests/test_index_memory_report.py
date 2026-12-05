"""The deploy's index readout names the biggest sources (alpha-engine-config-I15010)."""
from __future__ import annotations

import pickle
from pathlib import Path
from typing import NamedTuple, Protocol

import yaml

from console.index.graph import Index
from console.index.merge import Claim
from console.model.entity import Entity, Provenance
from console.model.envelope import ClaimClass
from console.model.kinds import Kind

from console import index_memory_report
from console.config import build_index

class Captured(NamedTuple):
    out: str
    err: str


class Capture(Protocol):
    def readouterr(self) -> Captured: ...


class MonkeyPatch(Protocol):
    def chdir(self, path: Path) -> None: ...


ROOT = Path(__file__).resolve().parent.parent


def test_report_lists_attributes_counts_and_sources(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: Capture,
) -> None:
    monkeypatch.chdir(ROOT)
    index = build_index(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    path = tmp_path / "last_index.pickle"
    path.write_bytes(pickle.dumps({"version": 1, "digest": "x", "index": index}))
    assert index_memory_report.main(str(path)) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("attrs: ")
    assert out[1].startswith("entities=")
    assert any("registry.d" in line for line in out[2:])


def test_report_groups_claims_by_adapter(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    index = build_index(yaml.safe_load((ROOT / "config.example.yaml").read_text()))
    lines = index_memory_report.report(index)
    assert any(line.lstrip().startswith("adapter ") for line in lines)


def test_report_counts_records_and_provenance_by_source() -> None:
    shared = Provenance("source-a")
    distinct = Provenance("source-a")
    other = Provenance("source-b")
    a = Entity(Kind.ARTIFACT, "a", "fresh", shared)
    b = Entity(Kind.ARTIFACT, "b", "fresh", distinct)
    c = Entity(Kind.ARTIFACT, "c", "fresh", other)
    claims = [Claim(a, ClaimClass.DECLARATION, "adapter"),
              Claim(b, ClaimClass.DECLARATION, "adapter"),
              Claim(c, ClaimClass.DECLARATION, "adapter")]
    index = Index()
    vars(index)["_entities"] = {"a": a, "c": c}
    vars(index)["_claims"] = {"a": claims[:2], "c": claims[2:]}
    lines = index_memory_report.report(index)
    def size(value: object) -> int:
        return len(pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL))
    assert (f"  source source-a: entities=1 entity_bytes={size([a])} "
            f"claims=2 claim_bytes={size(claims[:2])} provenance_objects=2") in lines
    assert (f"  source source-b: entities=1 entity_bytes={size([c])} "
            f"claims=1 claim_bytes={size(claims[2:])} provenance_objects=1") in lines
