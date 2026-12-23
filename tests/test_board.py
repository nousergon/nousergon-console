"""Planning board (Brian 2026-11-09) — ranked projects, live epic issues,
Brian's dates and the complete checkbox saved to S3, and the archive."""
from __future__ import annotations

import http.client
import json
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from console.adapters import git_host
from console.index import board, planner
from console.index.graph import Index
from console.render import html as render_html
from console.render import json as render_json
from console.server.app import serve
from console.server.router import resolve

STORE = "s3://alpha-engine-research/dashboard/planning/board.json"

ISSUES = {
    4: {"number": 4, "title": "named open", "state": "OPEN",
        "labels": [{"name": "in-progress"}], "url": "https://example/4", "blockedBy": []},
    5: {"number": 5, "title": "named closed", "state": "CLOSED", "labels": [],
        "url": "https://example/5", "blockedBy": []},
}

SUBS = {
    10: [{"number": 11, "title": "sub open", "state": "open", "labels": [],
          "html_url": "https://example/11",
          "repository_url": "https://api.github.com/repos/o/repo"},
         {"number": 12, "title": "sub gated", "state": "open",
          "labels": [{"name": "gate:decision"}], "html_url": "https://example/12"},
         {"number": 13, "title": "sub done", "state": "closed", "labels": []}],
}


class FakeS3:
    def __init__(self, body: bytes | None = None) -> None:
        self.body = body
        self.puts: list[bytes] = []

    def get(self, bucket: str, key: str) -> bytes | None:
        return self.body

    def put(self, bucket: str, key: str, body: bytes) -> None:
        self.body = body
        self.puts.append(body)


def _sub_reader(org: str, repo: str, number: int, cache: str) -> list[dict[str, Any]]:
    if number not in SUBS:
        raise RuntimeError("HTTP 404: Not Found")
    return SUBS[number]


def _raw() -> dict[str, Any]:
    return {"org": "o", "board": {"store": STORE}, "projects": [
        {"id": "alpha", "title": "Alpha", "epics": ["repo-I10"], "milestones": [
            {"id": "m1", "title": "M1", "start": "2026-11-01", "target": "2026-11-20",
             "requires": ["repo-I5"]},
            {"id": "m2", "title": "M2", "start": "2026-11-01", "target": "2026-12-15",
             "requires": ["repo-I4"]}]},
        {"id": "beta", "title": "Beta", "issues": ["repo-I4", "repo-I5"]},
        {"id": "gamma", "title": "Gamma", "epics": ["repo-I99"]},
    ]}


def _index(s3: FakeS3, raw: dict[str, Any] | None = None) -> Index:
    raw = raw or _raw()
    plan = planner.parse(raw)
    idx = Index()
    idx.add_result(git_host.fetch_refs(
        {"org": "o"}, plan.refs,
        ref_reader=lambda o, r, ns, c: [ISSUES[n] for n in ns if n in ISSUES]))
    rows, _ = git_host.fetch_sub_issues({"org": "o"}, plan.epics, reader=_sub_reader)
    planner.attach(idx, plan)
    found, _ = board.read(board.parse(raw), "2026-11-09T16:00:00Z", getter=s3.get)
    board.attach(idx, found, board.Epics(
        rows=rows, unread=tuple(e for e in plan.epics if e not in rows)))
    return idx


def _save(idx: Index, s3: FakeS3, pid: str, **form: str) -> dict[str, Any]:
    return board.save(idx, pid, form, "brian@example", "2026-11-09T16:05:00Z",
                      getter=s3.get, putter=s3.put)


def _order(idx: Index) -> list[str]:
    return [r["id"] for r in board.evaluate(idx, date(2026, 11, 9))["active"]]


# ------------------------------------------------------------- declaration --

@pytest.mark.parametrize("raw, message", [
    ({"board": "x"}, "mapping"),
    ({"board": {"store": "https://x/y.json"}}, "s3://"),
    ({"board": {"store": STORE, "extra": 1}}, "unknown key"),
])
def test_a_bad_board_block_fails_by_name(raw: dict[str, Any], message: str) -> None:
    with pytest.raises(board.BoardConfigError, match=message):
        board.parse(raw)


def test_no_board_block_means_no_board() -> None:
    assert board.parse({"projects": []}) is None
    assert render_html._planning_board(Index()) == ("", "")  # pyright: ignore[reportPrivateUsage]


def test_epics_and_issues_take_tracker_refs_only() -> None:
    with pytest.raises(planner.PlannerConfigError, match="epics"):
        planner.parse({"projects": [{"id": "p", "title": "P", "epics": ["ops#12"]}]})
    with pytest.raises(planner.PlannerConfigError, match="twice"):
        planner.parse({"projects": [{"id": "p", "title": "P", "issues": ["r-I1", "r-I1"]}]})


def test_named_issues_join_the_refs_read_by_name() -> None:
    plan = planner.parse(_raw())
    assert "repo-I4" in plan.refs and plan.epics == ("repo-I10", "repo-I99")


# -------------------------------------------------------------- evaluation --

def test_rows_list_open_epic_and_named_issues_in_progress_first() -> None:
    b = board.evaluate(_index(FakeS3()), date(2026, 11, 9))
    alpha = b["active"][0]
    assert [i["ref"] for i in alpha["open"]] == ["repo-I4", "repo-I12", "repo-I11"]
    assert alpha["open"][0]["in_progress"] and alpha["open"][1]["blocker"] == "gated: gate:decision"
    assert (alpha["n_open"], alpha["n_closed"]) == (3, 2)
    assert (alpha["plan_next"], alpha["plan_final"]) == ("2026-12-15", "2026-12-15")


def test_an_unreadable_epic_is_named_never_empty() -> None:
    b = board.evaluate(_index(FakeS3()), date(2026, 11, 9))
    gamma = next(r for r in b["active"] if r["id"] == "gamma")
    assert gamma["unread_epics"] == ["repo-I99"] and b["unread_epics"] == ["repo-I99"]
    assert "cannot read repo-I99" in render_html.planner_page(_index(FakeS3()))


def test_unranked_projects_follow_declared_order() -> None:
    assert _order(_index(FakeS3())) == ["alpha", "beta", "gamma"]


# ------------------------------------------------------------------- write --

def test_a_rank_moves_the_row_and_renumbers_every_active_project() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    _save(idx, s3, "gamma", rank="1", next_milestone="2026-11-20", final="2027-01-31")
    assert _order(idx) == ["gamma", "alpha", "beta"]
    doc = json.loads(s3.body or b"{}")
    assert {k: v["rank"] for k, v in doc["projects"].items()} == {"gamma": 1, "alpha": 2, "beta": 3}
    assert doc["projects"]["gamma"]["next_milestone"] == "2026-11-20"
    # Saving without a rank keeps the row where it is.
    _save(idx, s3, "alpha", final="2026-12-31")
    assert _order(idx) == ["gamma", "alpha", "beta"]


def test_complete_moves_a_project_to_the_archive_and_reopen_returns_it() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    _save(idx, s3, "alpha", complete="1", final="2026-12-15")
    b = board.evaluate(idx, date(2026, 11, 9))
    assert [r["id"] for r in b["active"]] == ["beta", "gamma"]
    assert [r["id"] for r in b["archive"]] == ["alpha"]
    assert b["archive"][0]["completed_by"] == "brian@example"
    page = render_html.planner_page(idx)
    assert page.index("<h2>archive</h2>") > page.index("calendar")  # archive is at the bottom
    _save(idx, s3, "alpha")
    assert _order(idx) == ["beta", "gamma", "alpha"]


def test_a_past_date_on_an_active_project_reads_overdue() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    _save(idx, s3, "beta", next_milestone="2026-11-01")
    beta = next(r for r in board.evaluate(idx, date(2026, 11, 9))["active"] if r["id"] == "beta")
    assert beta["overdue"] == ["next milestone"]


@pytest.mark.parametrize("pid, form, status", [
    ("nope", {}, 404),
    ("alpha", {"rank": "first"}, 400),
    ("alpha", {"next_milestone": "soon"}, 400),
    ("alpha", {"final": "1999-01-01"}, 400),
])
def test_a_bad_edit_is_refused_and_nothing_is_written(pid: str, form: dict[str, str],
                                                      status: int) -> None:
    s3 = FakeS3()
    with pytest.raises(board.SaveRefused) as exc:
        _save(_index(s3), s3, pid, **form)
    assert exc.value.status == status and s3.puts == []


def test_an_unreadable_store_renders_read_only() -> None:
    s3 = FakeS3(b"not json")
    idx = _index(s3)
    b = board.evaluate(idx)
    assert not b["writable"] and b["error"]
    assert "read-only" in render_html.planner_page(idx)


def test_the_planner_json_carries_the_board() -> None:
    doc = render_json.payload(_index(FakeS3()), resolve("/planner", ""))
    assert [r["id"] for r in doc["board"]["active"]] == ["alpha", "beta", "gamma"]


# ---------------------------------------------------------- sub-issue read --

def test_sub_issues_page_until_a_short_page() -> None:
    calls: list[str] = []

    def get_json(path: str) -> list[dict[str, object]]:
        calls.append(path)
        return [{"number": n, "state": "open"} for n in range(100 if path.endswith("&page=1") else 3)]

    rows = git_host._sub_issues(get_json, "o", "repo", 7)  # pyright: ignore[reportPrivateUsage]
    assert len(rows) == 103 and len(calls) == 2


def test_an_epic_read_failure_is_unavailable_with_its_reason() -> None:
    rows, result = git_host.fetch_sub_issues({"org": "o"}, ["repo-I10", "repo-I99"],
                                             reader=_sub_reader)
    assert set(rows) == {"repo-I10"}
    assert any("repo-I99" in u and "404" in u for u in result.unavailable)


# ------------------------------------------------------- ready for review --

def test_an_unreadable_named_issue_prevents_review() -> None:
    raw = _raw()
    raw["projects"].append({"id": "zeta", "title": "Zeta",
                            "issues": ["repo-I5", "repo-I98"]})
    b = board.evaluate(_index(FakeS3(), raw), date(2026, 11, 9))
    row = next(r for r in b["active"] if r["id"] == "zeta")
    assert row["review"] is False
    assert row["review_reason"] is None
    assert "zeta" not in b["review"]
    assert "repo-I98" in row["unread_epics"]


def test_a_project_with_nothing_left_open_is_flagged_for_review() -> None:
    raw = _raw()
    raw["projects"].append({"id": "delta", "title": "Delta", "issues": ["repo-I5"]})
    raw["projects"].append({"id": "eps", "title": "Eps", "milestones": [
        {"id": "m", "title": "M", "start": "2026-11-01", "target": "2026-11-05",
         "requires": ["repo-I5"]}]})
    s3 = FakeS3()
    idx = _index(s3, raw)
    b = board.evaluate(idx, date(2026, 11, 9))
    flagged = {r["id"]: r["review_reason"] for r in b["active"] if r["review"]}
    assert set(flagged) == {"delta", "eps"} and b["review"] == ["delta", "eps"]
    assert "no open issues" in (flagged["delta"] or "")
    assert "milestones met" in (flagged["eps"] or "")
    # Open work (alpha, beta) or an unreadable epic (gamma) is never flagged.
    page = render_html.planner_page(idx)
    assert "2 projects look finished" in page and page.count("ready for your review") == 2
    # Ticking done clears the flag: an archived project is not up for review.
    _save(idx, s3, "delta", complete="1")
    assert board.evaluate(idx, date(2026, 11, 9))["review"] == ["eps"]


# ------------------------------------------------------ planned dates --

def test_an_unset_date_box_shows_the_planned_date() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    page = render_html.planner_page(idx)
    # alpha's next unmet milestone is m2 (2026-12-15); its last is also 12-15.
    assert 'name="next_milestone.alpha" value="2026-12-15"' in page
    assert 'name="final.alpha" value="2026-12-15"' in page
    assert "from plan" in page and "no dated milestone" in page  # beta has none


def test_saving_a_prefilled_plan_date_does_not_store_it() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    _save_all(idx, s3, **_table(), next_milestone__alpha="2026-12-15",
              final__alpha="2027-01-31")
    doc = json.loads(s3.body or b"{}")
    assert doc["projects"]["alpha"]["next_milestone"] is None  # still follows the plan
    assert doc["projects"]["alpha"]["final"] == "2027-01-31"  # Brian's own date


# ------------------------------------------------- permanent projects --

def _raw_with_permanent() -> dict[str, Any]:
    raw = _raw()
    raw["projects"].append({"id": "ops", "title": "Incidents", "kind": "permanent",
                            "health": "no past-limit SEVs", "issues": ["repo-I5"]})
    return raw


def test_a_permanent_project_is_never_flagged_and_sits_in_its_own_group() -> None:
    s3 = FakeS3()
    idx = _index(s3, _raw_with_permanent())
    b = board.evaluate(idx, date(2026, 11, 9))
    ops = next(r for r in b["active"] if r["id"] == "ops")
    # Nothing open would flag a temporary project; a permanent one never is.
    assert not ops["review"] and b["review"] == [] and b["permanent"] == ["ops"]
    assert ops["status"] == "ongoing" and "no past-limit SEVs" in ops["status_reason"]
    assert "ops" in b["sweep_order"]
    page = render_html.planner_page(idx)
    assert page.index("<h3>projects</h3>") < page.index("<h3>ongoing work</h3>")
    assert 'name="complete.ops"' not in page and "health: no past-limit SEVs" in page


def test_a_permanent_project_cannot_be_ticked_done_or_stay_archived() -> None:
    s3 = FakeS3(json.dumps({"projects": {"ops": {"complete": True, "rank": None}}}).encode())
    idx = _index(s3, _raw_with_permanent())
    b = board.evaluate(idx, date(2026, 11, 9))
    assert "ops" in [r["id"] for r in b["active"]] and b["archive"] == []
    with pytest.raises(board.SaveRefused):
        _save(idx, s3, "ops", complete="1")
    with pytest.raises(board.SaveRefused):
        _save_all(idx, s3, row__ops="4", complete__ops="1")


def test_kind_is_checked_and_health_is_for_permanent_only() -> None:
    raw = _raw()
    raw["projects"][0]["kind"] = "forever"
    with pytest.raises(planner.PlannerConfigError, match="kind"):
        planner.parse(raw)
    raw = _raw()
    raw["projects"][0]["health"] = "x"
    with pytest.raises(planner.PlannerConfigError, match="health"):
        planner.parse(raw)


# ------------------------------------------------------------- paused --

def test_a_paused_project_reads_paused_and_leaves_the_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    # The clock is injected, never the wall: every date below is derived from
    # one fixed "today", so the test cannot expire as real time passes.
    today = date(2026, 11, 16)
    resume = today + timedelta(days=6)
    monkeypatch.setattr(render_html, "render_now",
                        lambda: datetime(today.year, today.month, today.day, tzinfo=timezone.utc))
    raw = _raw()
    raw["projects"][0]["paused_until"] = resume.isoformat()
    s3 = FakeS3()
    idx = _index(s3, raw)
    # a past date: not overdue while paused
    _save(idx, s3, "alpha", next_milestone=(today - timedelta(days=15)).isoformat())
    b = board.evaluate(idx, today)
    alpha = next(r for r in b["active"] if r["id"] == "alpha")
    assert alpha["status"] == "paused" and alpha["status_reason"] == f"paused until {resume.isoformat()}"
    assert alpha["overdue"] == [] and alpha["sweep_position"] == 0
    assert "alpha" not in b["sweep_order"] and b["paused"] == ["alpha"]
    page = render_html.planner_page(idx)
    assert "<h3>paused</h3>" in page
    # On the date the pause ends, the project is back in the sweep.
    after = board.evaluate(idx, resume)
    assert "alpha" in after["sweep_order"] and after["paused"] == []


def test_paused_until_must_be_a_date() -> None:
    raw = _raw()
    raw["projects"][0]["paused_until"] = "soon"
    with pytest.raises(planner.PlannerConfigError):
        planner.parse(raw)


# ------------------------------------------------------ whole-table save --

def _save_all(idx: Index, s3: FakeS3, **form: str) -> list[str]:
    return board.save_all(idx, {k.replace("__", "."): v for k, v in form.items()},
                          "brian@example", "2026-11-09T23:10:00Z", getter=s3.get, putter=s3.put)


def _table(**ranks: str) -> dict[str, str]:
    """The whole table as shown (alpha, beta, gamma at 1, 2, 3), with edits."""
    shown = {"alpha": "1", "beta": "2", "gamma": "3"}
    out = {f"row__{p}": n for p, n in shown.items()}
    out.update({f"rank__{p}": ranks.get(p, n) for p, n in shown.items()})
    return out


def test_one_save_applies_every_row_in_one_write() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    changed = _save_all(idx, s3, **_table(gamma="1"), final__beta="2027-01-31",
                        next_milestone__alpha="2026-11-20")
    assert len(s3.puts) == 1
    assert _order(idx) == ["gamma", "alpha", "beta"]
    doc = json.loads(s3.body or b"{}")
    assert doc["projects"]["beta"]["final"] == "2027-01-31"
    assert doc["projects"]["alpha"]["next_milestone"] == "2026-11-20"
    assert set(changed) == {"alpha", "beta", "gamma"}


def test_a_changed_rank_takes_the_place_and_shifts_the_rest() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    _save_all(idx, s3, **_table(alpha="3"))  # move first to last
    assert _order(idx) == ["beta", "gamma", "alpha"]
    _save_all(idx, s3, **{**_table(), "rank__gamma": "1", "rank__alpha": "2",
                          "row__beta": "1", "row__gamma": "2", "row__alpha": "3",
                          "rank__beta": "1"})
    assert _order(idx) == ["gamma", "alpha", "beta"]


def test_ticking_done_in_the_table_archives_and_renumbers() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    _save_all(idx, s3, **_table(), complete__alpha="1")
    b = board.evaluate(idx, date(2026, 11, 9))
    assert [r["id"] for r in b["active"]] == ["beta", "gamma"]
    assert [r["id"] for r in b["archive"]] == ["alpha"]
    doc = json.loads(s3.body or b"{}")
    assert doc["projects"]["beta"]["rank"] == 1 and doc["projects"]["alpha"]["rank"] is None


@pytest.mark.parametrize("form, status", [
    ({"row__alpha": "1", "rank__alpha": "x"}, 400),
    ({"row__alpha": "1", "final__alpha": "soon"}, 400),
    ({"row__nope": "1"}, 404),
    ({"rank__alpha": "1"}, 400),  # no row marker: nothing to save
])
def test_one_bad_field_refuses_the_whole_table(form: dict[str, str], status: int) -> None:
    s3 = FakeS3()
    with pytest.raises(board.SaveRefused) as exc:
        _save_all(_index(s3), s3, **form)
    assert exc.value.status == status and s3.puts == []


def test_the_page_has_one_save_for_the_table() -> None:
    page = render_html.planner_page(_index(FakeS3()))
    assert page.count('action="/planner"') == 1
    assert page.count(">save all changes</button>") == 1
    assert 'name="rank.alpha"' in page and 'name="final.gamma"' in page
    assert ">save</button>" not in page


# ------------------------------------------------------------------- POST --

@pytest.fixture()
def live(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    s3 = FakeS3()
    idx = _index(s3)
    real = board.save
    monkeypatch.setattr(board, "save", lambda index, pid, form, actor, now, **_:
                        real(index, pid, form, actor, now, getter=s3.get, putter=s3.put))
    real_all = board.save_all
    monkeypatch.setattr(board, "save_all", lambda index, form, actor, now, **_:
                        real_all(index, form, actor, now, getter=s3.get, putter=s3.put))
    server = serve(idx, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], s3
    server.shutdown()
    server.server_close()


def _post(port: int, path: str, body: str,
          headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port)
    conn.request("POST", path, body=body,
                 headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})})
    resp = conn.getresponse()
    out = resp.status, dict(resp.getheaders()), resp.read().decode()
    conn.close()
    return out


def test_a_same_origin_save_returns_to_the_row(live: tuple[int, FakeS3]) -> None:
    port, s3 = live
    status, headers, _ = _post(port, "/planner/beta", "rank=1&next_milestone=2026-11-30",
                               {"Origin": f"http://127.0.0.1:{port}"})
    assert status == 303 and headers["Location"] == "/planner#p-beta" and len(s3.puts) == 1


def test_one_post_saves_the_whole_table(live: tuple[int, FakeS3]) -> None:
    port, s3 = live
    body = ("row.alpha=1&rank.alpha=1&row.beta=2&rank.beta=2&final.beta=2026-12-31"
            "&row.gamma=3&rank.gamma=1")
    status, headers, _ = _post(port, "/planner", body, {"Origin": f"http://127.0.0.1:{port}"})
    assert status == 303 and headers["Location"] == "/planner#board" and len(s3.puts) == 1
    doc = json.loads(s3.body or b"{}")
    assert {k: v["rank"] for k, v in doc["projects"].items()} == {"gamma": 1, "alpha": 2, "beta": 3}
    assert doc["projects"]["beta"]["final"] == "2026-12-31"


def test_a_cross_site_save_is_refused(live: tuple[int, FakeS3]) -> None:
    port, s3 = live
    status, _, _ = _post(port, "/planner/beta", "rank=1", {"Origin": "https://evil.test"})
    assert status == 403 and s3.puts == []


# ------------------------------------------------------------ sweep feed --

def test_status_and_sweep_order_lift_projects_that_are_behind() -> None:
    from datetime import datetime, timezone

    s3 = FakeS3()
    idx = _index(s3)
    # gamma ranked last but past its board date: off track, lifted 3 places.
    _save(idx, s3, "gamma", next_milestone="2026-11-01")
    b = board.evaluate(idx, now=datetime(2026, 11, 9, 12, tzinfo=timezone.utc))
    status = {r["id"]: r["status"] for r in b["active"]}
    assert status == {"alpha": "on track", "beta": "no dates", "gamma": "off track"}
    assert b["sweep_order"] == ["gamma", "alpha", "beta"]
    assert [r["position"] for r in b["active"]] == [1, 2, 3]  # rank is untouched
    assert "next milestone date passed" in b["active"][2]["status_reason"]


def test_unreported_milestone_is_not_on_track_and_gets_a_sweep_lift() -> None:
    from datetime import datetime, timezone

    raw = _raw()
    raw["projects"].append({
        "id": "theta", "title": "Theta", "milestones": [
            {"id": "t1", "title": "T1", "start": "2026-11-01", "target": "2026-12-20",
             "requires": ["repo-I98"]}]})
    idx = _index(FakeS3(), raw)
    now = datetime(2026, 11, 9, 12, tzinfo=timezone.utc)
    b = board.evaluate(idx, now=now)
    theta = next(r for r in b["active"] if r["id"] == "theta")
    assert theta["status"] == "unreported"
    assert "T1" in theta["status_reason"]
    assert "cannot read repo-I98" in theta["status_reason"]
    assert theta["position"] == 4
    # A one-place lift ties gamma at 3; the existing rank breaks the tie.
    assert b["sweep_order"] == ["alpha", "beta", "gamma", "theta"]
    assert "unreported" in b["sweep_rule"]
    # The lift also keeps theta ahead of an off-track row lifted from sixth.
    gamma = b["active"][2]
    gamma["position"] = 6
    gamma["status"] = board.OFF_TRACK_WORD
    assert board._sweep_order([gamma, theta]) == ["theta", "gamma"]  # pyright: ignore[reportPrivateUsage]


def test_issues_closed_in_the_last_day_show_what_the_sweep_did() -> None:
    from datetime import datetime, timezone

    SUBS[10][2]["closed_at"] = "2026-11-09T06:00:00Z"
    try:
        idx = _index(FakeS3())
        b = board.evaluate(idx, now=datetime(2026, 11, 9, 12, tzinfo=timezone.utc))
        assert [i["ref"] for i in b["active"][0]["closed_recent"]] == ["repo-I13"]
        b = board.evaluate(idx, now=datetime(2026, 11, 11, 12, tzinfo=timezone.utc))
        assert b["active"][0]["closed_recent"] == []
    finally:
        SUBS[10][2].pop("closed_at")


def test_each_build_publishes_planner_json_for_readers_off_the_console() -> None:
    s3 = FakeS3()
    raw = _raw()
    raw["board"]["publish"] = "s3://alpha-engine-research/dashboard/planning/planner-latest.json"
    decl = board.parse(raw)
    assert decl is not None and decl.publish is not None
    idx = _index(s3)
    found = board.store(idx)
    assert found is not None
    found.declaration = decl
    out: dict[str, bytes] = {}
    board.publish(idx, "2026-11-09T16:10:00Z",
                  putter=lambda b, k, body: out.__setitem__(k, body))
    doc = json.loads(out["dashboard/planning/planner-latest.json"])
    assert doc["view"] == "planner" and doc["board"]["sweep_order"]
    assert doc["published_at"] == "2026-11-09T16:10:00Z"

    def boom(b: str, k: str, body: bytes) -> None:
        raise RuntimeError("AccessDenied")

    board.publish(idx, "2026-11-09T16:20:00Z", putter=boom)
    assert "AccessDenied" in (found.publish_error or "")
    assert "last copy failed" in render_html.planner_page(idx)


def test_publish_must_not_overwrite_the_store() -> None:
    with pytest.raises(board.BoardConfigError, match="store itself"):
        board.parse({"board": {"store": STORE, "publish": STORE}})


def test_a_stale_tab_neither_reopens_nor_undates_what_another_tab_saved() -> None:
    """alpha-engine-config-I13470: tab 1 ticks alpha done and dates beta; tab 2,
    loaded before that, re-ranks gamma. Its untouched boxes (posted with what
    they displayed) must leave tab 1's work alone."""
    s3 = FakeS3()
    idx = _index(s3)
    _save_all(idx, s3, **_table(), complete__alpha="1", final__beta="2027-01-31")
    stale = {**_table(gamma="1"),
             "final__beta": "", "was_final__beta": "",
             "complete__alpha": "0", "was_complete__alpha": "0",
             "next_milestone__alpha": "", "was_next_milestone__alpha": ""}
    _save_all(idx, s3, **stale)
    doc = json.loads(s3.body or b"{}")
    assert doc["projects"]["alpha"]["complete"] is True
    assert doc["projects"]["beta"]["final"] == "2027-01-31"
    assert _order(idx)[0] == "gamma"


def test_a_box_changed_from_what_it_displayed_still_saves() -> None:
    s3 = FakeS3()
    idx = _index(s3)
    _save_all(idx, s3, **_table(), final__beta="2027-01-31", was_final__beta="")
    assert json.loads(s3.body or b"{}")["projects"]["beta"]["final"] == "2027-01-31"


def test_the_page_posts_what_each_box_displayed() -> None:
    s3 = FakeS3()
    page = render_html.planner_page(_index(s3))
    assert 'name="was_final.beta"' in page and 'name="was_complete.alpha" value="0"' in page


def test_explicit_pause_has_no_expiry_and_requires_explicit_resume() -> None:
    raw = _raw()
    raw['projects'][0]['paused'] = True
    idx = _index(FakeS3(), raw)
    for day in (date(2026, 11, 22), date(2030, 1, 1)):
        result = board.evaluate(idx, day)
        row = next(r for r in result['active'] if r['id'] == 'alpha')
        assert row['status_reason'] == 'paused until explicitly resumed'
        assert row['paused'] is True and row['paused_until'] is None
        assert 'alpha' not in result['sweep_order']
        assert 'alpha' in result['paused']
    assert 'paused until explicitly resumed' in render_html.planner_page(idx)
    raw['projects'][0]['paused'] = False
    assert 'alpha' in board.evaluate(_index(FakeS3(), raw), date(2030, 1, 1))['sweep_order']


@pytest.mark.parametrize('value', ['true', 1, None])
def test_explicit_pause_requires_boolean(value: object) -> None:
    raw = _raw()
    raw['projects'][0]['paused'] = value
    with pytest.raises(planner.PlannerConfigError, match='paused'):
        planner.parse(raw)


def test_initial_rank_inserts_new_project_and_saved_rank_wins() -> None:
    raw = _raw()
    raw['projects'][2]['initial_rank'] = 2
    s3 = FakeS3(json.dumps({'projects': {'alpha': {'rank': 1}, 'beta': {'rank': 2}}}).encode())
    idx = _index(s3, raw)
    assert [r['id'] for r in board.evaluate(idx)['active']] == ['alpha', 'gamma', 'beta']
    _save_all(idx, s3, row__gamma='2', rank__gamma='3')
    assert [r['id'] for r in board.evaluate(_index(s3, raw))['active']] == ['alpha', 'beta', 'gamma']


@pytest.mark.parametrize('value', [0, -1, True, '2', 1000])
def test_initial_rank_requires_bounded_integer(value: object) -> None:
    raw = _raw()
    raw['projects'][0]['initial_rank'] = value
    with pytest.raises(planner.PlannerConfigError, match='initial_rank'):
        planner.parse(raw)


def test_the_published_copy_names_the_plan_documents_but_never_carries_their_text() -> None:
    """The snapshot reaches every reader of its bucket; plan bodies are private to the plan's repository."""
    from console.index import current_plan

    raw = _raw()
    raw["board"]["publish"] = "s3://bucket/planner-latest.json"
    idx = _index(FakeS3())
    found = board.store(idx)
    assert found is not None
    found.declaration = board.parse(raw)  # pyright: ignore[reportAttributeAccessIssue]
    current_plan.attach(idx, current_plan.CurrentPlan(
        source="o/plans/README.md", url=None,
        docs=(current_plan.Doc(title="Week", path="week.md", url="https://host.invalid/week.md",
                               text="PRIVATE PLAN BODY"),)))
    out: dict[str, bytes] = {}
    board.publish(idx, "2026-11-09T16:10:00Z", putter=lambda b, k, body: out.__setitem__(k, body))
    body = out["planner-latest.json"].decode()
    assert "PRIVATE PLAN BODY" not in body
    assert json.loads(body)["current_plan"]["docs"] == [
        {"title": "Week", "path": "week.md", "url": "https://host.invalid/week.md", "unread": None}]
