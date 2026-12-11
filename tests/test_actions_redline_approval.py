"""Red-line approvals on `/actions` (alpha-engine-config-I14713).

The batcher holds a red-line ``batch/<slug>`` branch until Brian approves its
exact head SHA, and files one ask per held head. The row shows the diff link,
the red line and the full SHA; Approve writes one ``redline-approval`` check
run on that SHA, with a credential of its own (``approval_token_command``),
whose ``output.text`` is the record the batcher verifies. Hermetic: the host
is a recorded fake.
"""
from __future__ import annotations

import http.client
import json
import threading
from urllib.parse import urlencode

import pytest

from console.index import actions
from console.render import json as render_json
from console.server.app import _html, serve
from console.server.router import resolve

from tests.test_actions import DECL, FakeHost, _index, _issue

SHA = "c" * 40
OTHER = "d" * 40
APPROVING = {**DECL, "approval_token_command": ["/bin/echo", "approval-token"]}
MARK = f"<!-- redline-approval-ask: acme/ops:batch/tighten-merge@{SHA} lines=3,1 -->"
ASK_BODY = ("Approve `batch/tighten-merge` in ops at `cccccccccccc` so it rides the next batch.\n\n"
            f"**Diff:** https://github.com/acme/ops/compare/main...{SHA}\n**Red line:** 1, 3\n\n"
            + MARK)
#: What the row's Approve form posts back: the identity it displayed.
SHOWN = {"repo": "acme/ops", "branch": "batch/tighten-merge", "sha": SHA, "lines": "1,3"}


class BranchHost(FakeHost):
    """Answers the branch read with ``head`` and the check-run write with a URL."""

    def __init__(self, head=SHA):
        super().__init__([])
        self.head = head

    def __call__(self, method, url, token, body):
        self.calls.append((method, url, token, body))
        if method == "GET" and "/branches/" in url:
            return {"name": "batch/tighten-merge", "commit": {"sha": self.head}}
        if method == "POST" and url.endswith("/check-runs"):
            return {"id": 9, "html_url": "https://example.test/runs/9"}
        return {}


def _approval_index(decl=None, body=ASK_BODY):
    return _index(decl or APPROVING, [_issue(5, "Approve red-line branch ops:batch/tighten-merge",
                                             body=body), _issue(6)])


def test_the_marker_is_read_into_the_row():
    ask = actions.redline_ask(ASK_BODY)
    assert ask == actions.RedlineAsk("acme/ops", "batch/tighten-merge", SHA, (1, 3))
    assert ask.diff_url == f"https://github.com/acme/ops/compare/main...{SHA}"
    # a short SHA or a non-batch branch is not an ask
    assert actions.redline_ask(MARK.replace(SHA, SHA[:12])) is None
    assert actions.redline_ask(MARK.replace("batch/tighten-merge", "main")) is None


def test_the_page_shows_the_diff_link_red_line_and_full_sha_with_an_approve_button():
    idx, _ = _approval_index()
    found = actions.listing(idx)
    assert found.actions[0].approval is not None and found.actions[0] in found.steps
    html = _html(idx, resolve("/actions"))
    assert f'href="https://github.com/acme/ops/compare/main...{SHA}"' in html
    assert "Red line: 1, 3" in html and f"<code>{SHA}</code>" in html
    assert 'name="flag" value="approve"' in html and "approve red line 1, 3" in html
    # the form carries the identity it shows, so the server approves only that
    assert f'name="sha" value="{SHA}"' in html and 'name="repo" value="acme/ops"' in html
    assert 'name="branch" value="batch/tighten-merge"' in html and 'name="lines" value="1,3"' in html
    doc = render_json.payload(idx, resolve("/actions"))
    assert doc["can_approve"] is True
    assert doc["actions"][0]["approval"]["sha"] == SHA


def test_without_the_approval_credential_there_is_no_button_and_a_post_is_refused():
    idx, _ = _approval_index(DECL)
    html = _html(idx, resolve("/actions"))
    assert 'value="approve"' not in html and "Approve it on the card for this branch" in html
    # Brian 2026-12-11: with no button and no card it is not his to act on yet.
    found = actions.listing(idx)
    assert 5 not in [a.number for a in found.steps] and 5 in [a.number for a in found.not_ready]
    host = BranchHost()
    with pytest.raises(actions.TickRefused) as exc:
        actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                        displayed=SHOWN)
    assert exc.value.status == 403 and host.calls == []


def test_an_approval_row_that_also_carries_a_command_stays_on_the_list():
    """Only a row whose ONE step is an approval leaves the list while approving
    is off; a command beside it is still something the reader can do."""
    body = ASK_BODY + "\n\nRun:\n```sh\necho check\n```"
    idx, _ = _approval_index(DECL, body=body)
    assert 5 in [a.number for a in actions.listing(idx).steps]


def test_approve_writes_one_check_run_on_the_exact_sha_with_the_approval_token():
    idx, _ = _approval_index()
    host = BranchHost()
    act = actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                        displayed=SHOWN)
    assert act.done and actions.listing(idx).actions[0].done
    (m1, u1, t1, _), (m2, u2, t2, run) = host.calls[:2]
    assert (m1, u1, t1) == ("GET", "https://api.github.com/repos/acme/ops/branches/batch%2Ftighten-merge",
                            "approval-token")
    assert (m2, u2, t2) == ("POST", "https://api.github.com/repos/acme/ops/check-runs", "approval-token")
    assert run["name"] == actions.APPROVAL_CHECK == "redline-approval"
    assert run["head_sha"] == SHA and run["status"] == "completed" and run["conclusion"] == "success"
    record = json.loads(run["output"]["text"])
    assert record == {"v": 1, "repo": "acme/ops", "branch": "batch/tighten-merge", "sha": SHA,
                      "red_lines": [1, 3], "approver": "brian@example.test",
                      "approved_at": "2026-11-28T17:00:00Z"}
    # then the tick and its note, on the tracker, with the TRACKER write token
    label, comment = host.calls[2:4]
    assert label[1].endswith("/repos/acme/tracker/issues/5/labels") and label[2] == "write-token"
    assert "https://example.test/runs/9" in comment[3]["body"] and SHA in comment[3]["body"]


def test_a_moved_branch_is_refused_and_writes_no_record():
    idx, _ = _approval_index()
    host = BranchHost(head=OTHER)
    with pytest.raises(actions.TickRefused) as exc:
        actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                        displayed=SHOWN)
    assert exc.value.status == 409 and "dddddddddddd" in str(exc.value)
    assert [c[0] for c in host.calls] == ["GET"]
    assert not actions.listing(idx).actions[0].done


def test_an_unsigned_reader_an_unlisted_issue_or_a_row_with_no_ask_cannot_approve():
    idx, _ = _approval_index()
    host = BranchHost()
    for number, actor, status in ((5, None, 403), (77, "b@x.test", 404), (6, "b@x.test", 400)):
        with pytest.raises(actions.TickRefused) as exc:
            actions.approve(idx, number, actor, "2026-11-28T17:00:00Z", request=host,
                        displayed=SHOWN)
        assert exc.value.status == status
    assert host.calls == []


def test_an_ask_for_a_repository_outside_the_declared_org_is_refused():
    idx, _ = _approval_index(body=ASK_BODY.replace("acme/ops", "elsewhere/ops"))
    host = BranchHost()
    with pytest.raises(actions.TickRefused) as exc:
        actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                        displayed=SHOWN)
    assert exc.value.status == 400 and host.calls == []


def test_a_refused_record_write_changes_nothing_here():
    idx, _ = _approval_index()

    class Refuses(BranchHost):
        def __call__(self, method, url, token, body):
            if url.endswith("/check-runs"):
                raise RuntimeError("HTTP 403: Resource not accessible by integration")
            return super().__call__(method, url, token, body)

    with pytest.raises(actions.TickRefused) as exc:
        actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=Refuses(),
                        displayed=SHOWN)
    assert exc.value.status == 502 and not actions.listing(idx).actions[0].done


def test_a_failed_label_after_the_record_never_unsaves_it():
    idx, _ = _approval_index()

    class NoLabel(BranchHost):
        def __call__(self, method, url, token, body):
            if url.endswith("/labels"):
                raise RuntimeError("HTTP 500")
            return super().__call__(method, url, token, body)

    act = actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=NoLabel(),
                        displayed=SHOWN)
    assert act.done


def test_the_displayed_sha_equal_to_the_listed_one_is_the_sha_approved():
    idx, _ = _approval_index()
    host = BranchHost()
    act = actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                          displayed=SHOWN)
    assert act.done
    run = next(c[3] for c in host.calls if c[1].endswith("/check-runs"))
    assert run["head_sha"] == SHA and json.loads(run["output"]["text"])["sha"] == SHA


def test_a_marker_that_moved_under_an_open_page_is_refused_and_writes_nothing():
    # The reader loaded the page showing SHA; the ask then moved to OTHER, the
    # index refreshed, and the branch now points at OTHER too. A click on the
    # old row must not approve OTHER.
    idx, _ = _approval_index(body=ASK_BODY.replace(SHA, OTHER))
    host = BranchHost(head=OTHER)
    with pytest.raises(actions.TickRefused) as exc:
        actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                        displayed=SHOWN)
    assert exc.value.status == 409 and "dddddddddddd" in str(exc.value)
    assert "cccccccccccc" in str(exc.value) and "Nothing was approved" in str(exc.value)
    assert host.calls == [] and not actions.listing(idx).actions[0].done


@pytest.mark.parametrize("change", [{"repo": "acme/other"}, {"branch": "batch/else"},
                                    {"lines": "1"}])
def test_any_other_displayed_identity_than_the_listed_ask_is_refused(change):
    idx, _ = _approval_index()
    host = BranchHost()
    with pytest.raises(actions.TickRefused) as exc:
        actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                        displayed={**SHOWN, **change})
    assert exc.value.status == 409 and host.calls == []
    assert not actions.listing(idx).actions[0].done


@pytest.mark.parametrize("shown", [
    None, {}, {**SHOWN, "sha": ""}, {**SHOWN, "sha": SHA[:12]}, {**SHOWN, "sha": SHA.upper()},
    {**SHOWN, "sha": "g" * 40}, {**SHOWN, "sha": SHA + "c"},
    {k: v for k, v in SHOWN.items() if k != "sha"},
    {k: v for k, v in SHOWN.items() if k != "repo"}, {**SHOWN, "lines": "9"},
])
def test_a_missing_or_malformed_displayed_sha_is_refused_and_writes_nothing(shown):
    idx, _ = _approval_index()
    host = BranchHost()
    with pytest.raises(actions.TickRefused) as exc:
        actions.approve(idx, 5, "brian@example.test", "2026-11-28T17:00:00Z", request=host,
                        displayed=shown)
    assert exc.value.status == 400 and host.calls == []
    assert not actions.listing(idx).actions[0].done


@pytest.mark.parametrize("same", ["token_command", "write_token_command"])
def test_the_approval_credential_must_be_its_own(same):
    with pytest.raises(actions.ActionsConfigError, match="approval_token_command"):
        actions.parse({**APPROVING, "approval_token_command": DECL[same]})


@pytest.fixture()
def live(monkeypatch):
    idx, _ = _approval_index()
    host = BranchHost()
    real = actions.approve
    monkeypatch.setattr(actions, "approve",
                        lambda index, n, actor, now, **kw: real(index, n, actor, now, request=host, **kw))
    server = serve(idx, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1], host
    server.shutdown()
    server.server_close()


def _post(port, path, body, headers):
    conn = http.client.HTTPConnection("127.0.0.1", port)
    conn.request("POST", path, body=body, headers={
        "Content-Type": "application/x-www-form-urlencoded", **headers})
    resp = conn.getresponse()
    out = resp.status, resp.read().decode()
    conn.close()
    return out


def test_over_http_a_same_origin_signed_in_approve_writes_the_record(live):
    port, host = live
    form = urlencode({"done": "1", "flag": "approve", **SHOWN})
    status, body = _post(port, "/actions/5", form, {
        "Origin": f"http://127.0.0.1:{port}", "Accept": "application/json",
        "Cf-Access-Authenticated-User-Email": "brian@example.test"})
    assert status == 200 and json.loads(body)["ok"] is True
    assert any(c[1].endswith("/check-runs") for c in host.calls)
    actions.wait_for_comments()


def test_over_http_an_approve_without_the_displayed_sha_is_refused(live):
    port, host = live
    status, body = _post(port, "/actions/5", "done=1&flag=approve", {
        "Origin": f"http://127.0.0.1:{port}", "Accept": "application/json",
        "Cf-Access-Authenticated-User-Email": "brian@example.test"})
    assert status == 400 and json.loads(body)["ok"] is False
    assert host.calls == []


def test_over_http_a_cross_site_approve_is_refused(live):
    port, host = live
    status, _ = _post(port, "/actions/5", "done=1&flag=approve", {
        "Origin": "https://evil.test", "Cf-Access-Authenticated-User-Email": "brian@example.test"})
    assert status == 403 and host.calls == []


# ── the console Approve tap (Brian 2026-12-10, aec#15892) ───────────────────

TAPPING = {**DECL, "approval_post": "/redline/approve"}


def test_a_declared_tap_path_draws_a_tap_button_carrying_the_rows_exact_head():
    idx, _ = _approval_index(TAPPING)
    html = _html(idx, resolve("/actions"))
    assert '<form class="redline-tap" data-post="/redline/approve">' in html
    for field, value in (("repo", "ops"), ("branch", "batch/tighten-merge"), ("sha", SHA),
                         ("red_lines", "1,3"), ("ask", "5")):
        assert f'name="{field}" value="{value}"' in html
    assert "data-redline-approve" in html and "rides the next batch" in html
    # the tap path is not the console's own write: no approve form, no card text
    assert 'value="approve"' not in html and "Approve it on the card" not in html
    assert render_json.payload(idx, resolve("/actions"))["approval_post"] == "/redline/approve"


def test_without_a_tap_path_the_card_text_stays():
    idx, _ = _approval_index(DECL)
    html = _html(idx, resolve("/actions"))
    assert "redline-tap" not in html and "Approve it on the card for this branch" in html


@pytest.mark.parametrize("bad", ["redline/approve", "//evil.test/x", "https://evil.test/x", "/a/../b",
                                 "/actions", "/", ""])
def test_a_tap_path_must_be_a_same_origin_writer_path(bad):
    with pytest.raises(actions.ActionsConfigError, match="approval_post"):
        actions.parse({**DECL, "approval_post": bad})


def test_the_console_credential_button_wins_over_the_tap_path():
    idx, _ = _approval_index({**APPROVING, "approval_post": "/redline/approve"})
    html = _html(idx, resolve("/actions"))
    assert 'value="approve"' in html and "redline-tap" not in html


def test_a_carded_ask_is_his_and_an_uncarded_one_waits_with_the_agents():
    """Brian 2026-12-11 02:05Z: a red-line row he cannot act on is not his. With
    no console button, the row is his only once an agent carded that head."""
    carded = _index(DECL, [_issue(5, "Approve red-line branch ops:batch/tighten-merge", body=ASK_BODY,
                                  labels=("gate:operator", actions.CARDED_LABEL)), _issue(6)])[0]
    assert 5 in [a.number for a in actions.listing(carded).steps]
    bare = _approval_index(DECL)[0]
    assert 5 not in [a.number for a in actions.listing(bare).steps]
    tapping = _approval_index(TAPPING)[0]
    assert 5 in [a.number for a in actions.listing(tapping).steps]
