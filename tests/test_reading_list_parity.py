"""The console's reading list picks the same five, in the same order, as the job it replaces.

`parity_case.json` is a backlog four weeks old (with items left by the ended
`focus:` block), the week's collected items and source status, and the ticks.
`parity_expected.json` is what the old job made from exactly that: its picks,
its week markdown, and digests of its `index.json` and `state.json`. A scoring,
constraint, backlog or rendering regression changes one of them.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import pathlib

import pytest

from console.jobs.reading_list import cli, collect

FIXTURES = pathlib.Path(__file__).parent / "reading_list_fixtures"
CASE = json.loads((FIXTURES / "parity_case.json").read_text())
EXPECTED = json.loads((FIXTURES / "parity_expected.json").read_text())


def _digest(obj: object) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@pytest.mark.parametrize(("label", "done"), [("ticks_read", set(CASE["done"])), ("ticks_unknown", None)])
def test_same_five_index_and_state_as_the_old_job(label: str, done: set[str] | None) -> None:
    state = copy.deepcopy(CASE["state"])
    out = cli.build_week(CASE["config"], state, dt.date.fromisoformat(CASE["week"]), copy.deepcopy(CASE["live"]),
                         CASE["status"], dt.datetime.fromisoformat(CASE["now"]), done)
    want = EXPECTED[label]
    assert [p["id"] for p in out["picks"]] == want["picks"]
    assert out["markdown"] == want["markdown"]
    assert _digest(out["index"]) == want["index_sha256"]
    assert _digest(state) == want["state_sha256"]


def test_unreadable_ticks_bring_no_past_pick_back(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str],
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    import yaml

    from console.__main__ import main

    cfg = {**CASE["config"], "sources": [{"id": "blog", "type": "feed", "name": "Blog", "url": "https://feeds.example/rss"}]}
    (tmp_path / "list.yaml").write_text(yaml.safe_dump(cfg))
    (tmp_path / "state.json").write_text(json.dumps(CASE["state"]))
    (tmp_path / "ticks.json").write_text("<html>not the tick store</html>")
    feed = (FIXTURES / "feed_rss.xml").read_bytes()
    monkeypatch.setattr(collect, "http_get", lambda url: feed if url.endswith("/rss") else b'{"hits": []}')
    rc = main(["reading-list", "--config", str(tmp_path / "list.yaml"), "--state", str(tmp_path / "state.json"),
               "--ticks", str(tmp_path / "ticks.json"), "--week", CASE["week"], "--out", str(tmp_path / "out")])
    assert rc == 0
    index = json.loads((tmp_path / "out" / "index.json").read_text())
    assert index["summary"]["marked_done"] == "unknown"
    assert not [r for r in index["current"] if r["why"].startswith("Still unread")]
    assert (tmp_path / "out" / f"week-{CASE['week']}.md").read_text() in capsys.readouterr().out
