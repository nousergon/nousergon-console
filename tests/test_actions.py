"""Your actions (`console/index/actions.py`, `/actions`).

The page lists open issues carrying a declared label with a tick box each; a
tick writes the done label and a comment to the issue, and nothing about it
is kept on the console. Hermetic: the host is a recorded fake.
"""
from __future__ import annotations

import http.client
import json
import threading

import pytest

from console.index import actions
from console.index.graph import Index
from console.model.envelope import AdapterStatus
from console.render import html as render_html
from console.render import json as render_json
from console.server.app import _html, serve
from console.server.router import resolve

DECL = {
    "org": "acme", "repo": "tracker", "labels": ["gate:operator"],
    "done_label": "operator-done",
    "token_command": ["/bin/echo", "read-token"],
    "write_token_command": ["/bin/echo", "write-token"],
}


def _issue(n, title="Rotate the key", labels=("gate:operator",), body="Run the script.\n\nMore.",
           created="2026-11-01T10:00:00Z", pr=False):
    out = {"number": n, "title": title, "html_url": f"https://example.test/{n}",
           "labels": [{"name": lab} for lab in labels], "body": body,
           "created_at": created, "updated_at": created}
    if pr:
        out["pull_request"] = {}
    return out


class FakeHost:
    def __init__(self, issues, closed=(), prs=None):
        self.issues = issues
        self.closed = list(closed)
        self.prs = prs or {}
        self.calls: list[tuple[str, str, str, object]] = []

    def __call__(self, method, url, token, body):
        self.calls.append((method, url, token, body))
        if method == "GET":
            if "state=closed" in url:
                return self.closed
            for key, pr in self.prs.items():
                if url.endswith(key):
                    if isinstance(pr, Exception):
                        raise pr
                    return pr
            return self.issues
        return {}


def _index(decl=None, issues=None):
    d = actions.parse(decl or DECL)
    host = FakeHost(issues if issues is not None else [
        _issue(1), _issue(2, "Approve the grant", labels=("gate:operator", "operator-done"),
                          created="2026-10-30T10:00:00Z"),
        _issue(3, pr=True)])
    found, result = actions.read(d, "2026-11-04T12:00:00Z", request=host)
    idx = Index()
    idx.add_result(result)
    actions.attach(idx, found)
    idx.finalize()
    return idx, host


# ------------------------------------------------------------------ parse ---

def test_no_block_is_no_page():
    assert actions.parse(None) is None


@pytest.mark.parametrize("bad", [
    {**DECL, "labels": []},
    {**DECL, "done_label": "gate:operator"},
    {**DECL, "repo": "a/b"},
    {**DECL, "token_command": None},
    {**DECL, "surprise": 1},
])
def test_a_block_it_cannot_honour_is_refused(bad):
    with pytest.raises(actions.ActionsConfigError):
        actions.parse(bad)


def test_a_bad_block_is_a_failed_source_not_a_crash():
    from console.config import build_index

    idx = build_index({"actions": {**DECL, "labels": []}})
    failed = [a for a in idx.build_info.adapters if a.name == actions.SOURCE_NAME]
    assert len(failed) == 1 and failed[0].status == "failed"
    assert "no actions are declared" in _html(idx, resolve("/actions"))


# ------------------------------------------------------------------- read ---

def test_lists_open_labelled_issues_not_done_first_and_skips_prs():
    idx, host = _index()
    found = actions.listing(idx)
    assert [a.number for a in found.actions] == [1, 2]
    assert [a.done for a in found.actions] == [False, True]
    assert found.actions[0].summary == "Run the script."
    method, url, token, _ = host.calls[0]
    assert method == "GET" and token == "read-token"
    assert "/repos/acme/tracker/issues?" in url and "labels=gate%3Aoperator" in url
    assert "state=open" in url


def test_a_failed_read_says_why_and_never_reads_as_nothing_to_do():
    d = actions.parse(DECL)

    def broken(*_):
        raise RuntimeError("HTTP 401: Unauthorized")

    found, result = actions.read(d, "2026-11-04T12:00:00Z", request=broken)
    assert result.status is AdapterStatus.FAILED
    assert "401" in result.unavailable[0]
    idx = Index()
    actions.attach(idx, found)
    idx.finalize()
    html = _html(idx, resolve("/actions"))
    assert "could not read the actions" in html and "Nothing to do" not in html


def test_summary_is_the_first_prose_paragraph():
    assert actions.summary("## Heading\n\n**Do** this `now`.\n\nLater.") == "Do this now."
    assert actions.summary(None) == ""
    assert actions.summary("x " * 400).endswith("…")


# ------------------------------------------------------------------ write ---

def test_tick_adds_the_done_label_and_says_who_on_the_issue():
    idx, _ = _index()
    host = FakeHost([])
    act = actions.tick(idx, 1, True, "brian@example.test", request=host)
    assert act.done
    assert host.calls[0][:2] == ("POST", "https://api.github.com/repos/acme/tracker/issues/1/labels")
    assert host.calls[0][2] == "write-token"
    assert host.calls[0][3] == {"labels": ["operator-done"]}
    assert host.calls[1][1].endswith("/issues/1/comments")
    assert "brian@example.test" in host.calls[1][3]["body"]
    # The page answering the POST shows it before the next rebuild.
    assert actions.listing(idx).actions[0].done


def test_untick_removes_only_the_done_label():
    idx, _ = _index()
    host = FakeHost([])
    act = actions.tick(idx, 2, False, None, request=host)
    assert not act.done
    assert host.calls[0][0] == "DELETE"
    assert host.calls[0][1].endswith("/issues/2/labels/operator-done")


def test_an_issue_not_on_the_list_cannot_be_ticked():
    idx, _ = _index()
    host = FakeHost([])
    with pytest.raises(actions.TickRefused) as exc:
        actions.tick(idx, 999, True, None, request=host)
    assert exc.value.status == 404 and host.calls == []


def test_no_write_command_means_no_write():
    idx, _ = _index({**DECL, "write_token_command": None})
    with pytest.raises(actions.TickRefused) as exc:
        actions.tick(idx, 1, True, None, request=FakeHost([]))
    assert exc.value.status == 403
    assert "ticking is off" in _html(idx, resolve("/actions"))


def test_a_refused_write_changes_nothing_here():
    idx, _ = _index()

    def refuses(*_):
        raise RuntimeError("HTTP 403: Forbidden")

    with pytest.raises(actions.TickRefused) as exc:
        actions.tick(idx, 1, True, None, request=refuses)
    assert exc.value.status == 502
    assert not actions.listing(idx).actions[0].done


# ----------------------------------------------------------------- render ---

def test_both_representations():
    idx, _ = _index()
    doc = render_json.payload(idx, resolve("/actions"))
    assert doc["view"] == "actions" and doc["open"] == 1 and doc["done"] == 1
    assert doc["actions"][0]["ref"] == "tracker-I1"
    html = _html(idx, resolve("/actions"))
    assert 'action="/actions/1"' in html and 'name="done" value="1"' in html
    assert 'action="/actions/2"' in html and 'name="done" value="0"' in html
    assert "<h2>Done · 1</h2>" in html


def test_the_menu_links_your_actions():
    idx = Index()
    idx.finalize()
    html = _html(idx, resolve("/"))
    nav = html[html.index('<nav class="site-nav">'):]
    assert '<a href="/actions">your actions</a>' in nav[:nav.index("</nav>")]


# ------------------------------------------------------------------- HTTP ---

@pytest.fixture()
def live(monkeypatch):
    idx, _ = _index()
    host = FakeHost([])
    real_tick = actions.tick
    monkeypatch.setattr(actions, "tick",
                        lambda index, n, done, actor, **kw: real_tick(index, n, done, actor,
                                                                      request=host, **kw))
    server = serve(idx, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server.server_address[1], host, idx
    server.shutdown()
    server.server_close()


def _post(port, path, body="done=1", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port)
    h = {"Content-Type": "application/x-www-form-urlencoded", **(headers or {})}
    conn.request("POST", path, body=body, headers=h)
    resp = conn.getresponse()
    out = resp.status, dict(resp.getheaders()), resp.read().decode()
    conn.close()
    return out


def test_a_same_origin_tick_writes_and_redirects(live):
    port, host, idx = live
    status, headers, _ = _post(port, "/actions/1", headers={
        "Origin": f"http://127.0.0.1:{port}",
        "Cf-Access-Authenticated-User-Email": "brian@example.test"})
    assert status == 303 and headers["Location"] == "/actions#a1"
    assert host.calls[0][3] == {"labels": ["operator-done"]}
    actions.wait_for_comments()
    assert "brian@example.test" in host.calls[1][3]["body"]


def test_a_cross_site_post_is_refused(live):
    port, host, _ = live
    status, _, _ = _post(port, "/actions/1", headers={"Origin": "https://evil.test"})
    assert status == 403 and host.calls == []
    status, _, _ = _post(port, "/actions/1")  # no Origin, no Referer
    assert status == 403 and host.calls == []


def test_every_other_post_is_405(live):
    port, host, _ = live
    status, _, _ = _post(port, "/exceptions", headers={"Origin": f"http://127.0.0.1:{port}"})
    assert status == 405 and host.calls == []


def test_an_unlisted_number_is_404_and_says_so(live):
    port, host, _ = live
    status, _, body = _post(port, "/actions/77", headers={"Origin": f"http://127.0.0.1:{port}"})
    assert status == 404 and "not on the actions list" in body and host.calls == []


# ------------------------------------------- a tick without a page load ---
# Brian 2026-11-05: "check the box and then don't lock up the screen for it to
# shift". The page's script posts for JSON; the server answers as soon as the
# LABEL is on the issue, and the comment follows off the request thread.

_JSON = {"Accept": "application/json"}


def test_a_json_tick_answers_with_the_confirmed_row_not_a_redirect(live):
    port, host, idx = live
    status, headers, body = _post(port, "/actions/1", headers={
        **_JSON, "Origin": f"http://127.0.0.1:{port}"})
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    reply = json.loads(body)
    assert reply["ok"] is True and reply["number"] == 1 and reply["done"] is True
    assert reply["actionable"] is False
    # The row as /actions now renders it: ticked, its button an untick.
    assert reply["row"].startswith('<tr id="a1" class="action action-done">')
    assert 'name="done" value="0"' in reply["row"]
    assert actions.listing(idx).actions[0].done
    actions.wait_for_comments()
    assert [c[1].rsplit("/", 1)[1] for c in host.calls] == ["labels", "comments"]


def test_the_reply_does_not_wait_for_the_comment(monkeypatch):
    """The label is the record and the reader waits for it alone: a comment
    still in flight never holds the response."""
    idx, _ = _index()
    release = threading.Event()
    calls = []

    def host(method, url, token, body):
        calls.append(url.rsplit("/", 1)[1])
        if url.endswith("/comments"):
            assert release.wait(10)
        return {}

    real_tick = actions.tick
    monkeypatch.setattr(actions, "tick", lambda index, n, done, actor, **kw:
                        real_tick(index, n, done, actor, request=host, **kw))
    server = serve(idx, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        status, _, body = _post(port, "/actions/1", headers={
            **_JSON, "Origin": f"http://127.0.0.1:{port}"})
        assert status == 200 and json.loads(body)["ok"] is True
        assert not release.is_set()  # answered while the comment was blocked
        release.set()
        actions.wait_for_comments()
        assert calls == ["labels", "comments"]
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_a_refused_json_tick_says_why_in_json_and_changes_nothing(live):
    port, host, idx = live
    status, _, body = _post(port, "/actions/77", headers={
        **_JSON, "Origin": f"http://127.0.0.1:{port}"})
    assert status == 404
    assert json.loads(body) == {"ok": False, "error": "Not saved: #77 is not on the actions list"}
    status, _, body = _post(port, "/actions/1", headers={**_JSON, "Origin": "https://evil.test"})
    assert status == 403 and json.loads(body)["ok"] is False
    assert host.calls == [] and not actions.listing(idx).actions[0].done


def test_a_failed_comment_never_unsaves_a_written_label():
    idx, _ = _index()
    calls = []

    def host(method, url, token, body):
        calls.append(url.rsplit("/", 1)[1])
        if url.endswith("/comments"):
            raise RuntimeError("HTTP 502: Bad Gateway")
        return {}

    act = actions.tick(idx, 1, True, None, request=host)
    assert act.done and actions.listing(idx).actions[0].done
    assert calls == ["labels", "comments", "comments"]  # one retry, then logged


def test_comments_land_in_the_order_their_labels_were_accepted():
    idx, _ = _index()
    calls = []

    def host(method, url, token, body):
        calls.append((method, body and body.get("body", "")[:8]))
        return {}

    actions.tick(idx, 1, True, None, request=host, defer=actions.in_background)
    actions.tick(idx, 1, False, None, request=host, defer=actions.in_background)
    actions.wait_for_comments()
    assert [c for c in calls if c[0] == "POST" and c[1]] == [
        ("POST", "Marked d"), ("POST", "Unticked")]


def test_concurrent_ticks_on_different_rows_both_stick():
    idx, _ = _index(issues=[_issue(n) for n in range(1, 21)])
    host = FakeHost([])
    threads = [threading.Thread(target=actions.tick, args=(idx, n, True, None),
                                kwargs={"request": host}) for n in range(1, 21)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(a.done for a in actions.listing(idx).actions)


def _node(prog: str, *args: str) -> str:
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    assert node, "node is required to test console.js (preinstalled on CI runners)"
    script = Path(__file__).resolve().parent.parent / "console/static/console.js"
    return subprocess.run([node, "-e", prog, str(script), *args],
                          capture_output=True, text=True, check=True).stdout


def test_the_script_ticks_at_once_and_unticks_on_a_failed_save():
    """`tickFlow`: the box changes before anything is sent; a confirmed save
    confirms, a refusal or a dropped connection rolls back with the reason;
    several ticks can be in flight, and the page is re-read once, after the
    last one settles."""
    prog = r"""
const m = require(process.argv[1]);
const log = [];
const state = {inFlight: 0, onIdle: () => log.push("idle")};
function ui(name) {
  return {optimistic: () => log.push(name + ":ticked"),
          confirm: r => log.push(name + ":confirm:" + r.number),
          rollback: msg => log.push(name + ":rollback:" + msg)};
}
let resolveA;
const a = m.tickFlow(ui("a"), () => new Promise(r => { resolveA = r; }), state);
log.push("inFlight=" + state.inFlight);  // the box is ticked before the reply
const b = m.tickFlow(ui("b"), () => Promise.resolve({ok: false, error: "Not saved: refused"}), state);
const c = m.tickFlow(ui("c"), () => Promise.reject(new Error("network down")), state);
Promise.all([b, c]).then(() => {
  log.push("inFlight=" + state.inFlight);
  resolveA({ok: true, number: 1});
  return a;
}).then(() => console.log(JSON.stringify(log)));
"""
    log = json.loads(_node(prog))
    assert log[:2] == ["a:ticked", "inFlight=1"]
    assert log.index("b:ticked") < log.index("b:rollback:Not saved: refused")
    assert "c:rollback:not saved: network down" in log
    assert log[-3:] == ["inFlight=1", "a:confirm:1", "idle"]
    assert log.count("idle") == 1


def test_only_the_servers_json_verdict_confirms_a_tick():
    cases = [
        [200, "application/json; charset=utf-8", '{"ok": true, "number": 4}'],
        [404, "application/json", '{"ok": false, "error": "Not saved: gone"}'],
        # A login page or proxy error in place of the verdict is a failure.
        [200, "text/html", "<html>sign in</html>"],
        [502, "text/html", "<h1>502</h1>"],
        [200, "application/json", "not json"],
    ]
    prog = ("const m=require(process.argv[1]);"
            "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(c=>m.tickReply(...c))))")
    out = json.loads(_node(prog, json.dumps(cases)))
    assert out[0] == {"ok": True, "number": 4}
    assert out[1] == {"ok": False, "error": "Not saved: gone"}
    assert all(o["ok"] is False and "did not confirm" in o["error"] for o in out[2:])
    assert "HTTP 502" in out[3]["error"]


def test_the_page_script_posts_ticks_for_json_and_falls_back_to_the_form():
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "console/static/console.js").read_text()
    assert 'document.addEventListener("submit"' in src
    assert '"Accept": "application/json"' in src
    # No script, or no fetch: the form posts as it always did.
    assert "if (!window.fetch || !window.URLSearchParams || !window.FormData) return;" in src
    # A cadence refresh never swaps the page out from under an unsaved tick
    # or a reader who is active (Brian 2026-11-06: the swap undid his clicks).
    assert "return docketDirty || docketSubmitting || editing() || ticks.inFlight > 0 || Date.now() - lastActive < QUIET_MS;" in src
    assert "if (busy()) { retrySoon(); return; }" in src
    # A settled tick moves its row and recounts in place; it never re-reads.
    assert "ticks.onIdle" not in src and "recountActions();" in src
    # Expanded rows survive a cadence swap.
    assert 'rows[r].classList.add("row-open")' in src


# ----------------------------------------------------------------- timing ---

@pytest.mark.parametrize("body,expected", [
    ("Do it.\n\nDue: 2026-11-06\nWhen: after the 16:30 ET close", ("2026-11-06", "due", "after the 16:30 ET close", None)),
    ("**Due:** 2026-11-07", ("2026-11-07", "due", None, None)),
    ("Default: option A after 2026-11-10", ("2026-11-10", "default applies", None, None)),
    ("Re-exam: 2026-12-01\n- **Window:** weekend only", ("2026-12-01", "re-exam", "weekend only", None)),
    ("**When:** `2026-12-25`, before 21:00 ET", (None, None, "2026-12-25, before 21:00 ET", "2026-12-25")),
    ("When: 2026-02-30", (None, None, "2026-02-30", None)),
    ("When: after 2026-12-25", (None, None, "after 2026-12-25", None)),
    ("Window: 2026-12-25", (None, None, "2026-12-25", None)),
    ("Window: daytime\nWhen: 2026-12-25", (None, None, "daytime", "2026-12-25")),
    ("nothing declared", (None, None, None, None)),
])
def test_due_and_when_come_from_the_issue_body(body, expected):
    assert actions.timing(body) == expected


def test_a_milestone_date_is_the_fallback():
    assert actions.timing("x", {"due_on": "2026-11-20T08:00:00Z"}) == ("2026-11-20", "milestone", None, None)


def test_soonest_due_first_then_undated_and_the_table_shows_both_columns(monkeypatch):
    monkeypatch.setattr(actions.Listing, "today", "2099-01-09")
    idx, _ = _index(issues=[
        _issue(5, "Undated", created="2026-10-01T00:00:00Z"),
        _issue(6, "Later", body="x\n\nDue: 2099-01-09"),
        _issue(7, "Sooner", body="x\n\nDue: 2099-01-02\nWhen: outside 09:00-16:30 ET"),
    ])
    assert [a.number for a in actions.listing(idx).actions] == [7, 6, 5]
    html = _html(idx, resolve("/actions"))
    assert "<th>due</th>" in html and "<th>when it can happen</th>" in html
    assert "outside 09:00-16:30 ET" in html and "2099-01-02" in html
    assert "any time" in html and "no date" in html
    # The tick is a cell in the same row as the ask, never a line above it.
    row = html[html.index('<tr id="a7"'):]
    row = row[:row.index("</tr>")]
    assert 'action="/actions/7"' in row and "Sooner" in row
    doc = render_json.payload(idx, resolve("/actions"))
    assert doc["actions"][0]["due"] == "2099-01-02" and doc["actions"][0]["when"].startswith("outside")


@pytest.mark.parametrize("label", ["Due", "Deadline", "Merge by", "Re-exam", "Default: A after", "milestone"])
def test_ask_due_next_week_stays_in_todo_with_its_chip(monkeypatch, label):
    monkeypatch.setattr(actions.Listing, "today", "2026-12-17")
    due = "2026-12-24"
    field = f"{label} {due}" if label.startswith("Default:") else f"{label}: {due}"
    if label == "milestone":
        field = ""
    issue = _issue(2, title="Do next week", body=f"{field}\n\n```sh\necho ready\n```")
    if label == "milestone":
        issue["milestone"] = {"due_on": f"{due}T00:00:00Z"}
    idx, _ = _index(issues=[issue])

    found = actions.listing(idx)
    assert [a.number for a in found.todo] == [2]
    assert not found.upcoming
    page = _html(idx, resolve("/actions"))
    row = page[page.index('<tr id="a2"'):].split("</tr>", 1)[0]
    assert f'class="chip ">in 7d</span> {due}' in row
    payload = render_json.payload(idx, resolve("/actions"))
    assert payload["open"] == 1 and payload["upcoming"] == 0
    assert payload["actions"][0]["actionable"]


def test_upcoming_orders_asks_by_when_even_if_their_deadlines_disagree(monkeypatch):
    monkeypatch.setattr(actions.Listing, "today", "2026-12-17")
    idx, _ = _index(issues=[
        _issue(1, body="Due: 2026-12-28\nWhen: 2026-12-24"),
        _issue(2, body="Due: 2026-12-27\nWhen: 2026-12-25"),
        _issue(3, body="When: 2026-12-26"),
    ])
    assert [a.number for a in actions.listing(idx).upcoming] == [1, 2, 3]


def test_dated_when_in_issue_15916_defers_the_ask_until_that_utc_day(monkeypatch):
    monkeypatch.setattr(actions.Listing, "today", "2026-12-24")
    idx, host = _index(issues=[
        _issue(15916, body="Due: 2026-12-25\nWhen: 2026-12-25, before 21:00 ET\n\n```sh\necho ready\n```"),
    ])
    found = actions.listing(idx)
    assert [a.number for a in found.upcoming] == [15916]
    assert not found.todo
    assert render_html.action_section(idx, found.upcoming[0]) == "upcoming"
    page = _html(idx, resolve("/actions"))
    upcoming = page[page.index('<section class="actions-upcoming">'):].split("</section>", 1)[0]
    assert 'id="a15916"' in upcoming
    assert '<time datetime="2026-12-25">2026-12-25</time> · not before' in upcoming
    assert 'action="/actions/15916"' not in page
    payload = render_json.payload(idx, resolve("/actions"))
    assert payload["open"] == 0 and payload["upcoming"] == 1
    assert payload["actions"][0]["not_before"] == "2026-12-25"
    assert not payload["actions"][0]["actionable"]
    reads = list(host.calls)

    monkeypatch.setattr(actions.Listing, "today", "2026-12-25")
    assert not found.upcoming
    assert [a.number for a in found.todo] == [15916]
    assert render_html.action_section(idx, found.todo[0]) == "todo"
    page = _html(idx, resolve("/actions"))
    assert "Upcoming" not in page and "1 to do" in page
    assert '<tr id="a15916"' in page and 'action="/actions/15916"' in page
    assert host.calls == reads


# ------------------------------------------------------- PRs and commands ---

def test_the_page_links_prs_and_shows_commands_never_the_issue():
    """Brian 2026-11-04: "why are issues linked? shouldn't this just be prs and commands?" """
    pr_body = ("Merge [nous-ergon-ops#2133](https://github.com/nousergon/nous-ergon-ops/pull/2133): "
               "Staging bucket policy.\n\nYour steps, one command (sign in as ne-admin):\n\n"
               "`aws s3 cp s3://b/run-x.sh ~/run-x.sh --profile ne-admin && bash ~/run-x.sh`\n\n"
               "<!-- merge-ask: nousergon/nous-ergon-ops#2133 -->")
    cmd_body = "Rotate the key.\n\n```\nbash ~/rotate.sh\n```"
    idx, _ = _index(issues=[_issue(8, "Merge nous-ergon-ops#2133", body=pr_body),
                            _issue(9, "Rotate the key", body=cmd_body)])
    html = _html(idx, resolve("/actions"))
    assert "https://example.test/8" not in html and "https://example.test/9" not in html
    assert 'href="https://github.com/nousergon/nous-ergon-ops/pull/2133"' in html
    assert ">merge nous-ergon-ops#2133</a>" in html
    assert "bash ~/run-x.sh</code></pre>" in html and "bash ~/rotate.sh</code></pre>" in html
    assert "tracker-I8" not in html.split('<table class="actions">')[1]
    doc = render_json.payload(idx, resolve("/actions"))
    by_n = {a["number"]: a for a in doc["actions"]}
    assert by_n[8]["pr_ref"] == "nous-ergon-ops#2133" and by_n[9]["command"] == "cd ~ && bash ~/rotate.sh"


# --- actionable only; everything else is the done archive (Brian 2026-11-05) --

def _read(issues, closed=(), prs=None):
    host = FakeHost(issues, closed, prs)
    found, _ = actions.read(actions.parse(DECL), "2026-11-05T12:00:00Z", request=host)
    return found, host


def test_an_action_whose_pr_has_merged_is_done_not_to_do():
    body = "Merge https://github.com/acme/atlas/pull/7 after review."
    found, host = _read(
        [_issue(1, "Merge atlas", body=body), _issue(2, "Run the key script")],
        prs={"/repos/acme/atlas/issues/7": {"state": "closed",
                                            "pull_request": {"merged_at": "2026-11-05T09:00:00Z"}}})
    assert [a.number for a in found.todo] == [2]
    assert [a.number for a in found.done] == [1]
    assert found.done[0].pr_state == "merged"
    # The PR's own repository is read with a token minted for that repository.
    assert any(url.endswith("/repos/acme/atlas/issues/7") for _, url, _, _ in host.calls)


def test_an_open_pr_stays_to_do_and_an_unreadable_one_is_not_archived_on_a_guess():
    found, _ = _read(
        [_issue(1, body="https://github.com/acme/a/pull/1"),
         _issue(2, body="https://github.com/acme/b/pull/2"),
         _issue(3, body="https://github.com/other/c/pull/3")],
        prs={"/repos/acme/a/issues/1": {"state": "open", "pull_request": {"merged_at": None}},
             "/repos/acme/b/issues/2": RuntimeError("HTTP 404: Not Found")})
    assert [a.number for a in found.todo] == [1, 2, 3]
    assert [a.pr_state for a in found.todo] == ["open", None, None]


def test_closed_actions_are_the_archive_newest_first_and_ticked_read_only():
    closed = [dict(_issue(8, "Old ask"), state="closed", closed_at="2026-11-01T00:00:00Z"),
              dict(_issue(9, "New ask"), state="closed", closed_at="2026-11-04T00:00:00Z")]
    found, _ = _read([_issue(1)], closed=closed)
    assert [a.number for a in found.archive] == [9, 8]
    assert [a.number for a in found.done] == [9, 8]
    idx = Index()
    actions.attach(idx, found)
    idx.finalize()
    html = _html(idx, resolve("/actions"))
    done = html.split("<h2>Done · 2</h2>", 1)[1]
    assert "New ask" in done and "closed 2026-11-04" in done
    # Closed: ticked, but not a form a reader could untick.
    assert 'action="/actions/9"' not in html and "☑" in done
    with pytest.raises(actions.TickRefused):
        actions.tick(idx, 9, False, "brian")


def test_a_failed_archive_read_never_fails_the_list():
    class Flaky(FakeHost):
        def __call__(self, method, url, token, body):
            if "state=closed" in url:
                raise RuntimeError("HTTP 502: Bad Gateway")
            return super().__call__(method, url, token, body)

    found, _ = actions.read(actions.parse(DECL), "2026-11-05T12:00:00Z",
                            request=Flaky([_issue(1)]))
    assert found.error is None and [a.number for a in found.todo] == [1]
    assert found.archive_error == "HTTP 502: Bad Gateway"


def test_a_related_pr_merging_does_not_end_a_command_ask():
    """aec#10471: its ask is two gcloud deletions; atlas#656 is only context."""
    body = ("Related PR: https://github.com/acme/atlas/pull/656\n\n"
            "```\ngcloud storage rm -r gs://x\n```\n")
    found, _ = _read(
        [_issue(1, "Mothballing atlas leaves GCP storage", body=body)],
        prs={"/repos/acme/atlas/issues/656": {"state": "closed",
                                              "pull_request": {"merged_at": "2026-09-10T00:00:00Z"}}})
    assert [a.number for a in found.todo] == [1]
    idx = Index()
    actions.attach(idx, found)
    idx.finalize()
    html = _html(idx, resolve("/actions"))
    assert "<strong>Mothballing atlas leaves GCP storage</strong>" in html
    assert 'Related <a href="https://github.com/acme/atlas/pull/656">atlas#656</a> (merged)' in html
    assert "gcloud storage rm -r gs://x</code></pre>" in html


def test_the_ask_lists_every_pr_to_merge_and_every_command_to_copy():
    """Brian 2026-11-05: each row says the PRs to merge, linked, and the full
    set of commands, copyable, when the row is opened. Evidence blocks are
    never offered as commands."""
    body = ("When: after https://github.com/acme/ops/pull/2172 merges\n\n"
            "Related PR: https://github.com/acme/ops/pull/2169\n\n"
            "```\naws s3api head-object --bucket b --key k\n  LastModified 2026-10-27\n```\n\n"
            "```\nbash a.sh && bash a.sh --apply\n```\n\n"
            "Then:\n\n`gh workflow run tofu-apply-on-merge.yml --ref main`\n")
    found, _ = _read([_issue(1, "Apply the staging role", body=body)],
                     prs={"/repos/acme/ops/issues/2172": {"state": "open", "pull_request": {}},
                          "/repos/acme/ops/issues/2169": {"state": "closed",
                                                         "pull_request": {"merged_at": "x"}}})
    a = found.todo[0]
    assert a.commands == ("cd ~ && bash a.sh && bash a.sh --apply",
                          "cd ~ && gh workflow run tofu-apply-on-merge.yml --ref main")
    idx = Index()
    actions.attach(idx, found)
    idx.finalize()
    html = _html(idx, resolve("/actions"))
    assert 'Merge <a href="https://github.com/acme/ops/pull/2172">ops#2172</a></li>' in html
    assert 'Related <a href="https://github.com/acme/ops/pull/2169">ops#2169</a> (merged)' in html
    assert "Run, in order:" in html and html.count('class="action-copy"') == 2
    assert "LastModified" not in html.split('class="action-run"')[1]
    assert "merge ops#2172</a> · run 2 commands" in html
    doc = render_json.payload(idx, resolve("/actions"))
    assert doc["actions"][0]["commands"][1].startswith("cd ~ && gh workflow run")
    assert {p["ref"]: p["state"] for p in doc["actions"][0]["prs"]} == {
        "ops#2172": "open", "ops#2169": "merged"}


def test_a_crlf_issue_body_still_yields_its_fenced_command():
    """I13239 (codex ee3c591006774d77): a body edited in a browser carries
    CRLF, and the fence regex required a bare LF after the language tag."""
    body = "Run this:\r\n```bash\r\naws s3 ls s3://bucket/prefix/\r\n```\r\n"
    assert actions.command(body) == "aws s3 ls s3://bucket/prefix/"
    assert actions.commands(body) == ("aws s3 ls s3://bucket/prefix/",)


# --- I13239 pass 3 (codex findings) ------------------------------------------
def _page(url):
    from urllib.parse import parse_qs, urlsplit

    return int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])


def test_a_when_bound_keeps_its_operators_and_says_when_it_is_cut():
    # codex 942684eb6a5de678
    _, _, when, _ = actions.timing("When: **after** > 16:30 ET, once PR #12 lands")
    assert when == "after > 16:30 ET, once PR #12 lands"
    assert actions.timing("When: > 16:30 ET")[2] == "> 16:30 ET"
    _, _, when, _ = actions.timing("When: " + "word " * 60)
    assert when.endswith("…") and len(when) <= actions.WHEN_CHARS + 1


def test_a_repeated_step_is_kept_and_an_immediate_repeat_is_not():
    # codex 88ec14d066fdbf57
    body = ("```\naws sso login\n```\n\n```\ngh pr merge 1\n```\n\n"
            "```\naws sso login\n```\n\n`aws sso login`\n")
    assert actions.commands(body) == ("aws sso login", "gh pr merge 1", "aws sso login")


def test_open_actions_beyond_one_page_are_read():
    # codex e978e70a0e90aa2c
    class Paged(FakeHost):
        def __call__(self, method, url, token, body):
            self.calls.append((method, url, token, body))
            if "state=closed" in url:
                return []
            if _page(url) == 1:
                return [_issue(n) for n in range(1, actions.MAX_ACTIONS + 1)]
            if _page(url) == 2:
                return [_issue(actions.MAX_ACTIONS + 1)]
            return []

    found, _ = actions.read(actions.parse(DECL), "2026-11-05T12:00:00Z", request=Paged([]))
    assert len(found.actions) == actions.MAX_ACTIONS + 1 and not found.truncated


def test_a_read_that_hits_the_page_cap_says_so():
    class Endless(FakeHost):
        def __call__(self, method, url, token, body):
            if "state=closed" in url:
                return []
            base = (_page(url) - 1) * actions.MAX_ACTIONS
            return [_issue(base + n) for n in range(1, actions.MAX_ACTIONS + 1)]

    found, _ = actions.read(actions.parse(DECL), "2026-11-05T12:00:00Z", request=Endless([]))
    assert found.truncated and actions.as_json(found)["truncated"] is True
    idx = Index()
    actions.attach(idx, found)
    idx.finalize()
    assert "the rest are on the tracker only" in _html(idx, resolve("/actions"))


def test_the_archive_is_the_last_closed_not_the_last_updated():
    # codex eb6b5e9f7f84f623: 100 old closures touched recently fill page 1;
    # the newest closure is on page 2 and must still lead the archive.
    def closed(n, closed_at, updated):
        return dict(_issue(n), state="closed", closed_at=closed_at, updated_at=updated)

    class Paged(FakeHost):
        def __call__(self, method, url, token, body):
            if "state=closed" in url:
                if _page(url) == 1:
                    return [closed(100 + n, "2026-10-01T00:00:00Z", "2026-11-05T00:00:00Z")
                            for n in range(actions.MAX_ACTIONS)]
                if _page(url) == 2:
                    return [closed(7, "2026-11-04T00:00:00Z", "2026-11-04T00:00:00Z")]
                return []
            return super().__call__(method, url, token, body)

    found, _ = actions.read(actions.parse(DECL), "2026-11-05T12:00:00Z",
                            request=Paged([_issue(1)]))
    assert found.archive[0].number == 7 and len(found.archive) == actions.ARCHIVE_SIZE


def test_the_actions_page_says_how_current_it_is():
    # codex 859c65deadf22b93
    idx, _ = _index()
    assert "index build time unknown" in _html(idx, resolve("/actions"))


def test_every_command_starts_from_home_and_signs_in_first():
    """Brian 2026-11-06: commands include the login and the directory change, so
    an expired SSO session never stops a pasted command halfway."""
    cmd = ("aws s3 cp s3://b/run-x.sh ~/run-x.sh --profile ne-admin --region us-east-1 "
           "&& bash ~/run-x.sh")
    assert actions.complete(cmd) == (
        "cd ~ && (aws sts get-caller-identity --profile ne-admin >/dev/null 2>&1 "
        "|| aws sso login --profile ne-admin) && " + cmd)
    assert actions.logins(cmd) == ("PROD login (user cipher813)",)


def test_a_command_that_already_moves_and_signs_in_is_left_alone():
    cmd = "cd ~/Development/ops && aws sso login --profile ne-admin && aws s3 ls --profile ne-admin"
    assert actions.complete(cmd) == cmd


def test_a_cd_command_still_gets_the_login_it_lacks():
    cmd = "cd ~/Development/ops && git fetch -q origin && aws iam list-roles --profile ne-admin"
    assert actions.complete(cmd).startswith(
        "(aws sts get-caller-identity --profile ne-admin >/dev/null 2>&1 || aws sso login --profile ne-admin) && cd ~/")


def test_each_command_carries_the_line_that_says_where_it_runs():
    """Brian 2026-11-06: a command that runs on a box must say so on the page."""
    body = ("**Step 1. On your Mac: open a shell on the dashboard box.**\n\n"
            "```\naws ssm start-session --target i-1 --profile ne-admin --region us-east-1\n```\n\n"
            "**Step 2. In that box shell: run the sign-in script.**\n\n"
            "```\ncd ~ && sudo bash /home/ec2-user/x.sh\n```\n")
    steps = actions.command_steps(body)
    assert [lab for lab, _ in steps] == [
        "Step 1. On your Mac: open a shell on the dashboard box.",
        "Step 2. In that box shell: run the sign-in script.",
    ]
    found, _ = _read([_issue(1, "Sign in on the box", body=body)])
    idx = Index()
    actions.attach(idx, found)
    idx.finalize()
    html = _html(idx, resolve("/actions"))
    assert '<div class="action-step">Step 2. In that box shell: run the sign-in script.</div>' in html


# ---------------------------------------------------------------- rulings ---
_RULING = ("**Ask:** keep today's session?\n\n"
           "**Options:**\n- A) Leave it; pull at next boot. — recommended.\n"
           "- B) Stop, pull, restart.\n\n**SOTA:** x")


def test_options_are_read_from_a_bulleted_or_inline_options_paragraph():
    assert actions.options(_RULING) == (("A", "Leave it; pull at next boot"),
                                        ("B", "Stop, pull, restart"))
    assert actions.recommended(_RULING) == "A"
    inline = "**Options:** A) one B) two (recommended)\n\n**Recommendation:** B — because"
    assert actions.options(inline) == (("A", "one"), ("B", "two"))
    assert actions.recommended(inline) == "B"


def test_options_are_read_from_a_markdown_options_heading():
    # alpha-engine-config-I14536 / -I14318: a "## Options" heading with bold
    # bullet letters left a real ruling in "Decisions agents are rewriting".
    body = ("**Ask:** Should a waiting label hold the change?\n\n**Recommendation:** B\n\n"
            "## Context\nwhy\n\n## Options\n\n"
            "- **A. Keep as is (recommended).** Nothing changes.\n"
            "- **B.** Drop the label.\n\n"
            "B removes a hold, so Brian decides.\n\n## Done when\nx")
    assert actions.options(body) == (("A", "Keep as is (recommended). Nothing changes"),
                                     ("B", "Drop the label"))
    assert actions.options("## Options\n\n- **A.** only\n") == ()
    idx, _ = _index(issues=[_issue(7, body=body, labels=["gate:decision"])])
    found = actions.listing(idx)
    assert [a.number for a in found.decisions] == [7] and not found.needs_fixing


def test_prose_with_a_stray_letter_is_not_a_choice():
    assert actions.options("We chose A) earlier.") == ()
    assert actions.options("**Options:** B) only\n") == ()
    assert actions.options(None) == ()


def test_a_ruling_pick_ticks_and_writes_the_chosen_option():
    idx, _ = _index(issues=[_issue(7, body=_RULING)])
    act = actions.listing(idx).actions[0]
    assert act.has_step and act.options[1][0] == "B"
    host = FakeHost([])
    actions.tick(idx, 7, True, "brian@example.test", request=host, choice="B")
    assert host.calls[0][3] == {"labels": ["operator-done"]}
    note = host.calls[1][3]["body"]
    assert "option B) Stop, pull, restart" in note and "brian@example.test" in note


def test_a_pick_the_issue_does_not_offer_is_refused_before_any_write():
    idx, _ = _index(issues=[_issue(7, body=_RULING)])
    host = FakeHost([])
    with pytest.raises(actions.TickRefused) as exc:
        actions.tick(idx, 7, True, None, request=host, choice="Z")
    assert exc.value.status == 400 and host.calls == []


def test_a_row_with_no_command_pr_or_options_says_so_on_the_page():
    idx, _ = _index(issues=[_issue(8, body="Something broke.\n\nMore.")])
    assert not actions.listing(idx).actions[0].has_step
    page = render_html.actions_page(idx)
    assert "No command, PR or options yet: agents are working it" in page
    # Off the to-do list, listed apart so it never falls off the map.
    assert "0 to do · 0 done · 1 with agents" in page
    assert page.index('class="actions-waiting"') < page.index("/8")


def test_decisions_come_first_then_commands_and_prs():
    idx, _ = _index(issues=[_issue(1, body="Run:\n\n```\necho hi\n```"),
                            _issue(7, body=_RULING), _issue(8, body="Nothing yet.")])
    found = actions.listing(idx)
    assert [a.number for a in found.decisions] == [7]
    assert [a.number for a in found.steps] == [1]
    assert [a.number for a in found.not_ready] == [8]
    page = render_html.actions_page(idx)
    assert page.index("<h2>Decisions</h2>") < page.index("<h2>Commands and PRs</h2>")
    assert "2 to do · 0 done · 1 with agents" in page


def test_a_merged_pr_named_for_context_is_not_a_step():
    """Brian 2026-11-12: rows whose only PRs had merged sat under Commands and
    PRs with nothing to run, merge or pick. A merged PR is context; an open one
    is still a step."""
    merged = {"state": "closed", "pull_request": {"merged_at": "2026-11-05T09:00:00Z"}}
    found, _ = _read(
        [_issue(1, "Backfill the QQQ close",
                body="Related: https://github.com/acme/atlas/pull/7 (the capture fix)."),
         _issue(2, "Land the follow-up",
                body="Needs https://github.com/acme/atlas/pull/8 merged first.")],
        prs={"/repos/acme/atlas/issues/7": merged,
             "/repos/acme/atlas/issues/8": {"state": "open", "pull_request": {}}})
    assert [a.number for a in found.not_ready] == [1]
    assert [a.number for a in found.steps] == [2]
    assert found.steps[0].prs_to_merge[0][1] == "atlas#8"


def test_options_render_as_one_button_each_with_the_recommendation_marked():
    idx, _ = _index(issues=[_issue(7, body=_RULING)])
    page = render_html.actions_page(idx)
    assert 'name="choice" value="A"' in page and 'name="choice" value="B"' in page
    assert "recommended" in page


# ------------------------------------------- options restated in a comment ---

def _ruling_comment(assoc="MEMBER"):
    return {"author_association": assoc, "body": (
        "Restated.\n\n**Options:**\n- A) Ship it.\n- B) Leave it.\n\n"
        "**Recommendation:** A, it is reversible.")}


def _read_with_comments(comments):
    d = actions.parse(DECL)
    host = FakeHost([_issue(7, body="Decide the thing.")],
                    prs={"/issues/7/comments?per_page=100": comments})
    found, _ = actions.read(d, "2026-11-04T12:00:00Z", request=host)
    return found.actions[0]


def test_a_step_less_ask_takes_its_options_from_a_member_comment():
    a = _read_with_comments([{"author_association": "NONE", "body": "bot noise"},
                             _ruling_comment()])
    assert [x for x, _ in a.options] == ["A", "B"] and a.recommended == "A"
    assert a.has_step


def test_options_from_an_outside_commenter_put_no_buttons_on_the_page():
    a = _read_with_comments([_ruling_comment("NONE")])
    assert a.options == () and not a.has_step


def test_an_unreadable_comment_list_keeps_the_no_step_warning():
    a = _read_with_comments(RuntimeError("HTTP 502"))
    assert a.options == () and not a.has_step


# ------------------------------------------------------- decision cards ---

_BRIEFED = """Context the filer wrote.

**Brief:** The trader refused a session because two pointers disagreed. Option A keeps paging; B retries once. Retrying costs nothing when the forecast already exists.

**Links:** [the incident](https://example.test/inc) https://example.test/runbook

**Ask:** Should the trader retry once before paging?

**Options:**
- A) Keep paging.
- B) Retry once, then page.

**Recommendation:** B — it saves the session and still pages when the retry fails.
"""


def test_a_decision_is_a_card_with_its_brief_links_and_why():
    idx, _ = _index(issues=[_issue(9, body=_BRIEFED)])
    a = actions.listing(idx).decisions[0]
    assert a.brief_declared and a.brief.startswith("The trader refused")
    assert a.rec_reason.startswith("it saves the session")
    assert [u for u, _ in a.links] == ["https://example.test/inc", "https://example.test/runbook"]
    page = render_html.actions_page(idx)
    card = page[page.index('<article id="a9"'):page.index("</article>")]
    assert "Context the filer wrote." in card and "No brief written" not in card
    assert 'href="https://example.test/inc">the incident</a>' in card
    assert "Why B:" in card and 'class="decision-option decision-rec"' in card


def test_a_decision_without_a_brief_shows_the_opening():
    idx, _ = _index(issues=[_issue(7, body=_RULING)])
    page = render_html.actions_page(idx)
    assert "No brief written for this one yet" not in page
    assert render_html.esc(actions.summary(_RULING)) in page


# ------------------------------------------- a tick racing a rebuild ---

def test_a_tick_made_while_a_rebuild_reads_is_not_undone_by_it():
    d = actions.parse(DECL)
    # The rebuild's read begins, and only then is the tick accepted.
    stale, result = actions.read(d, "2026-11-04T12:00:00Z",
                                 request=FakeHost([_issue(1), _issue(2)]))
    idx, _ = _index(issues=[_issue(1), _issue(2)])
    actions.tick(idx, 1, True, None, request=FakeHost([]))
    rebuilt = Index()
    rebuilt.add_result(result)
    actions.attach(rebuilt, stale)
    rebuilt.finalize()
    found = actions.listing(rebuilt)
    assert [a.number for a in found.todo] == [2]
    # A read that began after the tick is the tracker's word, untouched.
    fresh, _ = actions.read(d, "2026-11-04T12:01:00Z", request=FakeHost([_issue(1)]))
    later = Index()
    actions.attach(later, fresh)
    assert [a.number for a in actions.listing(later).todo] == [1]


@pytest.mark.parametrize("first,second", [
    ("A)", "B)"), ("a)", "b)"), ("(A)", "(B)"),
    ("(a)", "(b)"), ("A.", "B."), ("a.", "b."),
])
def test_option_marker_forms_normalize_buttons_and_rulings(first, second):
    body = f"**Ask:** Ship it?\n\n**Options:** {first} Ship it {second} Leave it (recommended)"
    assert actions.options(body) == (("A", "Ship it"), ("B", "Leave it"))
    assert actions.recommended(body) == "B"
    idx, _ = _index(issues=[_issue(7, labels=("gate:decision",), body=body)])
    page = render_html.actions_page(idx)
    assert 'name="choice" value="A"' in page
    assert 'name="choice" value="B"' in page
    host = FakeHost([])
    actions.tick(idx, 7, True, None, request=host, choice="B")
    assert "option B) Leave it" in host.calls[1][3]["body"]


@pytest.mark.parametrize("body", ["Decide this.", "**Options:** A) only",
                                      "Decide this.\n\n```\necho context\n```"])
def test_malformed_decision_is_visible_and_counted(body):
    idx, _ = _index(issues=[
        _issue(7, labels=("gate:decision",), body=body),
        _issue(8, body="Agents working."),
        _issue(9, body=_RULING), _issue(10, body=_RULING),
    ])
    found = actions.listing(idx)
    assert [a.number for a in found.needs_fixing] == [7]
    assert [a.number for a in found.not_ready] == [8]
    assert not found.steps
    page = render_html.actions_page(idx)
    start = page.index('<section class="actions-fixing">')
    section = page[start:page.index('</section>', start)]
    assert "Decisions agents are rewriting" in section
    assert 'href="https://example.test/7"' in section
    assert "no options to choose from" in section
    assert "<details" not in section
    assert page.index("Decisions agents are rewriting") < page.index("With agents")
    assert "2 decisions · 1 needs fixing" in page
    assert actions.as_json(found)["needs_fixing"] == 1


@pytest.mark.parametrize("label", ["needs-agent", "operator-done"])
def test_malformed_decisions_already_handed_off_are_not_needs_fixing(label):
    idx, _ = _index(decl={**DECL, "agent_label": "needs-agent"}, issues=[
        _issue(7, labels=("gate:decision", label), body="Decide this.")])
    found = actions.listing(idx)
    assert not found.needs_fixing
    page = render_html.actions_page(idx)
    assert "Decisions agents are rewriting" not in page
    if label == "needs-agent":
        assert [a.number for a in found.not_ready] == [7]
        assert page.index("With agents") < page.index('<tr id="a7"')
    else:
        assert [a.number for a in found.done] == [7]


def test_only_malformed_decision_does_not_claim_nothing_to_do():
    idx, _ = _index(issues=[_issue(7, labels=("gate:decision",), body="Decide this.")])
    page = render_html.actions_page(idx)
    assert "0 decisions · 1 needs fixing" in page
    assert "Nothing to do." not in page


def test_decision_count_refreshes_after_a_ruling_with_malformed_decisions_visible():
    # Exercise the DOM recount with one of two decision cards already removed.
    prog = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const text = {nodeType: 3, nodeValue: "2 to do · 0 done · 0 with agents · 2 decisions · 1 needs fixing · issues labelled"};
const document = {
  querySelectorAll: selector => ({
    "table.actions": [], "article.decision": [{}],
    "body > p": [{firstChild: text}]
  }[selector] || []),
  querySelector: () => null
};
const recount = src.slice(src.indexOf("  function recountActions()"), src.indexOf("  function sendTick("));
// The docket bar's refresh lives outside the slice; it is not under test here.
new Function("document", "updateDocket", recount + "\nrecountActions();")(document, () => {});
console.log(text.nodeValue);
"""
    assert "1 decisions · 1 needs fixing" in _node(prog)


def test_a_well_formed_options_block_ignores_a_stray_loose_marker_in_its_text():
    """`a.` and `(b)` are accepted as markers only when the strict `A)` form
    finds no run, so prose inside a well-formed option never breaks it."""
    from console.index import actions as act
    body = ("**Options:** A) Keep plan a. Then re-test (b) on Monday "
            "B) Drop it — recommended")
    assert [letter for letter, _ in act.options(body)] == ["A", "B"]
    assert act.recommended(body) == "B"


_SHA = "a" * 40


def _pr_host(prs, ci="success", fail_repo=None):
    """A tracker with labelled pull requests in repo `ops` (and `lib`), as (number, draft, state, url)."""
    def host(method, url, token, b):
        if fail_repo and f"/repos/acme/{fail_repo}/" in url:
            raise RuntimeError("HTTP 403: Forbidden")
        if "/issues?" in url and "/repos/acme/ops/" in url:
            return [{"number": n, "pull_request": {}} for n, *_ in prs] + [{"number": 1, "title": "an issue"}]
        if "/issues?" in url:
            return []
        if "/pulls/" in url:
            n = int(url.rsplit("/", 1)[1])
            _, draft, state, link = next(p for p in prs if p[0] == n)
            return {"number": n, "title": f"PR {n}", "html_url": link, "draft": draft,
                    "mergeable_state": state, "created_at": "2026-11-02T12:00:00Z", "head": {"sha": _SHA}}
        if "/check-runs" in url:
            return {"total_count": 1, "check_runs": [{"status": "completed", "conclusion": ci}]}
        if url.endswith("/status?per_page=100"):
            return {"state": "pending", "statuses": []}
        return []
    return host


def _prs_found(prs, **kw):
    d = actions.parse({**DECL, "pr_repos": ["ops", "lib"]})
    found, _ = actions.read(d, "2026-11-04T12:00:00Z", request=_pr_host(prs, **kw))
    return found


def test_a_labelled_pull_request_with_green_checks_is_listed_as_ready_to_merge():
    from console.render.html import _waiting_section

    found = _prs_found([(7, False, "clean", "https://github.com/acme/ops/pull/7")])
    assert found.waiting_error is None and [r["number"] for r in found.waiting] == [7]
    row = found.waiting[0]
    assert (row["ci"], row["reason"], row["age_days"]) == ("green", "", 2)
    html = _waiting_section(found)
    assert '<a href="https://github.com/acme/ops/pull/7">ops#7</a>' in html and "ready to merge" in html


def test_a_pull_request_that_cannot_merge_yet_says_what_it_waits_on_and_sorts_after_the_ready_ones():
    found = _prs_found([(8, True, "clean", "https://github.com/acme/ops/pull/8"),
                        (9, False, "dirty", "https://github.com/acme/ops/pull/9"),
                        (7, False, "clean", "https://github.com/acme/ops/pull/7")])
    assert [(r["number"], r["reason"]) for r in found.waiting] == [
        (7, ""), (8, "draft"), (9, "a merge conflict")]
    failing = _prs_found([(7, False, "clean", "https://github.com/acme/ops/pull/7")], ci="failure")
    assert failing.waiting[0]["reason"] == "checks failing"


@pytest.mark.parametrize("state, reason", [
    ("unknown", "mergeability unknown"), (None, "mergeability unknown"),
    ("behind", "behind its base branch"), ("blocked", "")])
def test_a_pull_request_whose_mergeability_is_not_known_is_never_shown_as_ready(state, reason):
    found = _prs_found([(7, False, state, "https://github.com/acme/ops/pull/7")])
    assert found.waiting[0]["reason"] == reason


def test_checks_that_are_not_all_read_or_a_failing_commit_status_are_never_green():
    assert actions._ci({"total_count": 101, "check_runs": [{"status": "completed", "conclusion": "success"}]},
                       {"state": "success", "statuses": []}) == "unread"
    assert actions._ci({"total_count": 1, "check_runs": [{"status": "completed", "conclusion": "success"}]},
                       {"state": "failure", "statuses": [{"state": "failure"}]}) == "failing"
    assert actions._ci({"total_count": 0, "check_runs": []}, None) == "unread"


def test_a_repository_that_cannot_be_read_is_named_and_never_silently_dropped():
    from console.render.html import _waiting_section

    found = _prs_found([(7, False, "clean", "https://github.com/acme/ops/pull/7")], fail_repo="lib")
    assert [r["number"] for r in found.waiting] == [7]
    assert found.waiting_errors == ("acme/lib: HTTP 403: Forbidden",)
    assert "1 repository could not be read" in _waiting_section(found)
    none = _prs_found([], fail_repo="ops")
    d = actions.parse({**DECL, "pr_repos": ["ops"]})
    alone, _ = actions.read(d, "2026-11-04T12:00:00Z", request=_pr_host([], fail_repo="ops"))
    assert alone.waiting == () and alone.waiting_error == "no repository could be read"
    assert "could not read the pull requests" in _waiting_section(alone)
    assert none.waiting_error is None


def test_no_declared_repositories_is_an_error_not_an_empty_list():
    found, _ = actions.read(actions.parse(DECL), "2026-11-04T12:00:00Z", request=lambda *a: [])
    assert found.waiting == () and found.waiting_error == "no repositories are declared (actions.pr_repos)"


@pytest.mark.parametrize("url", [
    "javascript:alert(document.domain)",
    "https://example.com/acme/ops/pull/7",
    "https://github.com/acme/ops/pull/7/files",
])
def test_a_pull_request_row_links_only_a_github_pull_request_url(url):
    from console.render.html import _waiting_section

    html = _waiting_section(_prs_found([(7, False, "clean", url)]))
    assert "<a " not in html and "not a GitHub pull request link" in html


def test_pr_repos_must_be_plain_names():
    with pytest.raises(actions.ActionsConfigError, match="pr_repos"):
        actions.parse({**DECL, "pr_repos": ["acme/ops"]})


# ------------------------------------------- plain decisions (2026-11-30) ---
# Brian: "i can't read the decisions in console/actions. these should be
# rephrased more clearly!" A decision reaches his list only when it reads at a
# glance; otherwise it is shown apart, with the reasons, as agent work.

_PLAIN = ("**Ask:** Should a waiting label hold finished work for you?\n\n"
          "**Options:** A) Keep holding it. B) Let it merge once the wait clears.\n\n"
          "**Recommendation:** B — the wait still blocks on its own.")


def test_a_plain_decision_reaches_the_list_with_its_question_first():
    idx, _ = _index(issues=[_issue(7, labels=("gate:decision",), body=_PLAIN)])
    found = actions.listing(idx)
    assert [a.number for a in found.decisions] == [7] and not found.needs_fixing
    page = render_html.actions_page(idx)
    card = page[page.index('<article id="a7"'):page.index("</article>")]
    assert card.index('class="decision-ask"') < card.index('class="decision-options"')
    assert "Should a waiting label hold finished work for you?" in card


@pytest.mark.parametrize("body,fault", [
    (_PLAIN.replace("**Ask:** Should a waiting label hold finished work for you?\n\n", ""),
     "no Ask line"),
    (_PLAIN.replace("Should a waiting label", "Should `gate:dependency`"), "the Ask uses code names"),
    (_PLAIN.replace("Keep holding it.", "Keep `red_line` as is."), "option A uses code names"),
    (_PLAIN.replace("Keep holding it.", "Keep holding it " + "and more " * 25 + "."),
     "option A runs over 160 characters"),
    (_PLAIN.replace("\n\n**Recommendation:** B — the wait still blocks on its own.", ""),
     "no recommended option"),
])
def test_an_unreadable_decision_is_shown_apart_with_its_reason(body, fault):
    idx, _ = _index(issues=[_issue(7, labels=("gate:decision",), body=body)])
    found = actions.listing(idx)
    assert not found.decisions and [a.number for a in found.needs_fixing] == [7]
    page = render_html.actions_page(idx)
    assert "Decisions agents are rewriting" in page and fault in page
    assert 'name="choice"' not in page


def test_an_operator_ask_with_an_ask_line_is_on_the_to_do_list():
    """Brian 2026-12-01: every ask for him belongs on /actions. aec#15043 ("Close
    ops#2663 unmerged") had an Ask line but no command, PR or options, so it sat
    under "With agents" and he saw "Nothing to do"."""
    body = "**Ask:** Close ops#2663 without merging.\n\nOwner: cipher813\nDue: 2026-12-02"
    idx, _ = _index(issues=[_issue(5, labels=("gate:operator",), body=body)])
    found = actions.listing(idx)
    assert [a.number for a in found.steps] == [5] and not found.not_ready
    page = render_html.actions_page(idx)
    assert "Nothing to do." not in page and "ops#2663</a> without merging." in page
    # Without an Ask line it still waits with the agents.
    idx, _ = _index(issues=[_issue(6, labels=("gate:operator",), body="Notes only.")])
    assert [a.number for a in actions.listing(idx).not_ready] == [6]


def test_an_operator_ask_with_no_link_or_command_waits_with_the_agents():
    """Brian 2026-12-02: "these items in console/actions are useless to me! ...
    there is no explicit pr to merge or command to run". "Sweep not ready"
    and "Close two superseded pull requests" had Ask lines and nothing else."""
    for n, ask in ((7, "nothing for you unless a line below names Brian."),
                   (8, "Close two pull requests whose work already merged in other PRs.")):
        idx, _ = _index(issues=[_issue(n, labels=("gate:operator",), body=f"**Ask:** {ask}\n\nOwner: x")])
        found = actions.listing(idx)
        assert not found.steps and [a.number for a in found.not_ready] == [n]
    body = "**Ask:** Open and merge https://github.com/acme/x/compare/main...fix-y\n\nOwner: x"
    idx, _ = _index(issues=[_issue(9, labels=("gate:operator",), body=body)])
    assert [a.number for a in actions.listing(idx).steps] == [9]


def test_an_ask_links_every_pr_issue_and_page_it_names():
    """Brian 2026-12-01: "the actions should have links to the files i need to
    do something about"."""
    segs = actions.ask_segments(
        "Close ops#2663; see nous-ergon-ops#2692 and /page/back-office, or https://example.test/x.", "nousergon")
    links = [u for _, u in segs if u]
    assert links == ["https://github.com/nousergon/nous-ergon-ops/issues/2663",
                     "https://github.com/nousergon/nous-ergon-ops/issues/2692",
                     "/page/back-office", "https://example.test/x"]
    assert "".join(t for t, _ in segs).startswith("Close ops#2663; see")
    # Unknown short names and prose stay text.
    assert [u for _, u in actions.ask_segments("issue #5 and foo#3", "nousergon") if u] == []
    body = "**Ask:** Close ops#2663 without merging.\n\nOwner: cipher813\nDue: 2026-12-02"
    idx, _ = _index(issues=[_issue(5, labels=("gate:operator",), body=body)])
    page = render_html.actions_page(idx)
    assert '<a href="https://github.com/acme/nous-ergon-ops/issues/2663">ops#2663</a>' in page or \
        'nous-ergon-ops/issues/2663">ops#2663</a>' in page


def test_an_old_list_is_re_read_when_the_page_is_opened():
    """Brian 2026-12-01: a decision filed two minutes earlier was not on the
    page; the list now re-reads the tracker when it is over a minute old."""
    idx, _ = _index(issues=[_issue(1)])
    fresh = FakeHost([_issue(1), _issue(2, "New ask", body="**Ask:** Do it.\n\nRun:\n```sh\necho hi\n```")])
    actions.refresh_if_old(idx, request=fresh, max_age=3600, wait=True)
    assert [a.number for a in actions.listing(idx).actions] == [1]  # young: not re-read
    actions.refresh_if_old(idx, request=fresh, max_age=0, wait=True)
    assert sorted(a.number for a in actions.listing(idx).actions) == [1, 2]

    class Down(FakeHost):
        def __call__(self, *a, **k):
            raise RuntimeError("HTTP 502")
    actions.refresh_if_old(idx, request=Down([]), max_age=0, wait=True)
    assert sorted(a.number for a in actions.listing(idx).actions) == [1, 2]  # kept on failure


def test_an_old_list_is_re_read_without_holding_the_page():
    """Brian 2026-12-03: "console/actions keeps timing out!!!". The re-read is
    many GitHub calls; the page is served from the list it has meanwhile."""
    import threading
    idx, _ = _index(issues=[_issue(1)])
    gate = threading.Event()

    class Slow(FakeHost):
        def __call__(self, *a, **k):
            gate.wait(5)
            return super().__call__(*a, **k)
    actions.refresh_if_old(idx, request=Slow([_issue(1), _issue(2)]), max_age=0)
    # Returned at once, with the list it had.
    assert [a.number for a in actions.listing(idx).actions] == [1]
    gate.set()
    for _ in range(100):
        if len(actions.listing(idx).actions) == 2:
            break
        import time as _t
        _t.sleep(0.05)
    assert sorted(a.number for a in actions.listing(idx).actions) == [1, 2]


def test_run_lines_are_commands_on_the_page():
    """A body whose commands are ``# Run:`` lines (the filers' form) offers
    them to run, in order, each labelled by the prose before the first."""
    body = ("**Ask:** Turn it on.\n\nTurn it on, on your laptop:\n\n"
            "# Run: env -u GH_TOKEN gh api repos/o/r/actions/variables -X POST -f name=X -f value=on\n"
            "# Run: `gh api repos/o/s/actions/variables -X POST -f name=X -f value=on`\n")
    steps = actions.command_steps(body)
    assert [c for _, c in steps] == [
        "env -u GH_TOKEN gh api repos/o/r/actions/variables -X POST -f name=X -f value=on",
        "gh api repos/o/s/actions/variables -X POST -f name=X -f value=on"]
    assert steps[0][0] == "Turn it on, on your laptop:"
    assert steps[1][0] == ""


def test_a_run_line_already_shown_is_not_repeated():
    body = "Run:\n\n```\naws s3 ls\n```\n\n# Run: aws s3 ls\n\n## Run: the nightly backfill\n"
    assert [c for _, c in actions.command_steps(body)] == ["aws s3 ls"]


def test_a_run_line_inside_a_command_fence_is_part_of_it():
    body = "```\n# Run: aws s3 ls\naws s3 ls\n```\n"
    assert [c for _, c in actions.command_steps(body)] == ["# Run: aws s3 ls\naws s3 ls"]
