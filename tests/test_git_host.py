"""git-host adapter tests — recorded fixtures, no live host."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from console.adapters import git_host
from console.model.envelope import AdapterStatus
from console.model.kinds import Kind, State

FIXTURE_ISSUES = [
    {"number": 327, "title": "Build the console entity index", "state": "OPEN",
     "labels": [{"name": "P1"}, {"name": "complexity:high"}],
     "updatedAt": "2026-07-31T17:53:39Z", "url": "https://example/327"},
    {"number": 12, "title": "weekly-sf rough weekend", "state": "CLOSED",
     "labels": [{"name": "incident"}], "updatedAt": "2026-07-20T00:00:00Z",
     "url": "https://example/12"},
]


def _lister(org, repo):
    return FIXTURE_ISSUES


def test_issues_become_decisions_with_tracker_refs():
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "incident_label": "incident"},
        lister=_lister,
    )
    assert result.status is AdapterStatus.OK
    decision = next(e for e in result.entities if e.kind is Kind.DECISION)
    assert decision.id == "some-repo-I327"
    assert decision.facets["repo"] == "example-org/some-repo"


def test_incident_label_becomes_incident_kind():
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "incident_label": "incident"},
        lister=_lister,
    )
    incident = next(e for e in result.entities if e.kind is Kind.INCIDENT)
    assert incident.id == "some-repo-I12"
    assert incident.state == "resolved"  # closed incident = resolved record


def test_open_decision_carries_the_trackers_own_value():
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"]}, lister=_lister)
    open_decision = next(e for e in result.entities if e.id == "some-repo-I327")
    # An issue is open or closed — not HEALTHY, and certainly not FAILED.
    # Forcing it into the component vocabulary is what produced the UNKNOWN
    # fall-through §8.3 forbids by name (§5.1 second half).
    assert open_decision.state == "open"


def test_lister_failure_is_failed_state_not_empty():
    def boom(org, repo):
        raise RuntimeError("host unreachable")

    result = git_host.fetch({"org": "o", "repos": ["r"]}, lister=boom)
    assert result.status is AdapterStatus.FAILED


def test_missing_org_is_failed():
    result = git_host.fetch({"repos": ["r"]}, lister=_lister)
    assert result.status is AdapterStatus.FAILED


# ------------------------------------------------------------- pull requests
# nousergon-console#59: merged PRs (47_Merged_PRs, Artifact) and open PRs
# joining the Decision Queue (49_Decision_Queue's own declared source names
# "GitHub Issues/PRs", not issues alone).

FIXTURE_PRS = [
    {"number": 66, "title": "feat(index): compute the nine numbers",
     "state": "MERGED", "labels": [], "updatedAt": "2026-08-10T15:48:23Z",
     "url": "https://example/pull/66", "mergedAt": "2026-08-10T15:48:23Z"},
    {"number": 70, "title": "wip: still cooking", "state": "OPEN",
     "labels": [{"name": "gate:decision"}], "updatedAt": "2026-08-10T16:00:00Z",
     "url": "https://example/pull/70", "mergedAt": None},
    {"number": 55, "title": "abandoned approach", "state": "CLOSED",
     "labels": [], "updatedAt": "2026-08-01T00:00:00Z",
     "url": "https://example/pull/55", "mergedAt": None},
]


def _pr_lister(org, repo):
    return FIXTURE_PRS


def test_prs_not_fetched_by_default():
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"]},
        lister=_lister, pr_lister=_pr_lister,
    )
    assert not any(e.id.startswith("some-repo-PR") for e in result.entities)
    assert not any(e.id == "example-org/some-repo#66" for e in result.entities)


def test_merged_pr_becomes_an_artifact():
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "include_prs": True},
        lister=_lister, pr_lister=_pr_lister,
    )
    artifact = next(e for e in result.entities if e.id == "example-org/some-repo#66")
    assert artifact.kind is Kind.ARTIFACT
    assert artifact.state == "merged"


def test_open_pr_becomes_a_decision_in_its_own_namespace():
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "include_prs": True},
        lister=_lister, pr_lister=_pr_lister,
    )
    decision = next(e for e in result.entities if e.id == "some-repo-PR70")
    assert decision.kind is Kind.DECISION
    assert decision.state == "open"
    assert decision.detail["is_pull_request"] is True


def test_closed_unmerged_pr_is_not_emitted():
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "include_prs": True},
        lister=_lister, pr_lister=_pr_lister,
    )
    assert not any("55" in e.id for e in result.entities)


def test_pr_and_issue_numbers_do_not_collide():
    """A repo's issue #12 and PR #12 must render as two distinct entities —
    `<repo>-I<N>` vs `<repo>-PR<N>` are different identifiers on purpose."""
    def lister(org, repo):
        return [{"number": 66, "title": "an issue, not the PR above", "state": "OPEN",
                  "labels": [], "updatedAt": "2026-08-10T00:00:00Z", "url": "https://example/66"}]

    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "include_prs": True},
        lister=lister, pr_lister=_pr_lister,
    )
    ids = {e.id for e in result.entities}
    assert "some-repo-I66" in ids
    assert "example-org/some-repo#66" in ids  # the merged PR, same number, different namespace


def test_pr_lister_failure_does_not_drop_already_read_issues():
    def boom(org, repo):
        raise RuntimeError("PR search unreachable")

    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "include_prs": True},
        lister=_lister, pr_lister=boom,
    )
    assert any(e.id == "some-repo-I327" for e in result.entities)


def test_no_consumed_by_edges_declared_structural_leaf():
    """nousergon-console#52: git-host is a documented structural leaf for
    `consumed-by` — a Decision/Incident is a terminal record a human rules
    on, and the host API this adapter reads (number, title, tracker state,
    labels, timestamps) carries no consumer identifier to declare. This is
    the explicit "no consumer relation" record §6/§3.3 asks for, so a future
    audit does not re-flag the adapter as an oversight."""
    result = git_host.fetch(
        {"org": "example-org", "repos": ["some-repo"], "incident_label": "incident"},
        lister=_lister,
    )
    assert result.entities  # sanity: the fixture does produce entities
    assert result.edges == ()


# ---------------------------------------------------------------------------
# include_workflow_runs — `alpha-engine-config-I6835`.
#
# 55 of the fleet's registered components are `github-actions` and NONE of them
# emitted anything the console could see: this adapter read issues and PRs and
# never looked at what a repo actually RUNS. Folded in here rather than built as
# a new adapter per docs/adapters.md's boundary test — same source shape (a Git
# host's API), a different resource.
# ---------------------------------------------------------------------------

def _wf(path, name, state="active", last_run=None):
    return {"id": 1, "name": name, "path": path, "state": state, "last_run": last_run}


def _run(conclusion=None, status="completed", updated="2026-08-10T12:00:00Z"):
    return {"conclusion": conclusion, "status": status, "updatedAt": updated,
            "url": "https://host/run/1", "headBranch": "main"}


def _fetch_workflows(workflows, **extra):
    return git_host.fetch(
        {"org": "o", "repos": ["alpha-engine-config"], "include_workflow_runs": True, **extra},
        lister=lambda org, repo: [],
        pr_lister=lambda org, repo: [],
        workflow_lister=lambda org, repo: workflows,
    )


class TestTheIdentifierMatchesTheRegistrysOwnDerivation:
    """The ONE thing that must not drift. `authority_surface.py::_slugify`
    derives a registry component's id from (repo, workflow file stem); if this
    adapter derived a different id, the same workflow would render TWICE — once
    UNREGISTERED from here, once UNREPORTED from the registry row — which is the
    exact defect I6835 was filed for at the check layer."""

    def test_the_slug_is_repo_plus_workflow_file_stem(self):
        result = _fetch_workflows([_wf(".github/workflows/ci-runner-mode-guard.yml", "CI Runner Mode Guard")])
        assert [e.id for e in result.entities] == ["alpha-engine-config-ci-runner-mode-guard"]

    def test_underscores_and_dots_collapse_like_the_discoverers_slugify(self):
        result = _fetch_workflows([_wf(".github/workflows/lib_pin.drift.sweep.yaml", "X")])
        assert [e.id for e in result.entities] == ["alpha-engine-config-lib-pin-drift-sweep"]

    def test_the_slug_comes_from_the_PATH_not_the_display_name(self):
        """A workflow's `name:` is prose and changes freely; its file path is
        what the discoverer sees."""
        result = _fetch_workflows([_wf(".github/workflows/stable-path.yml", "Some Renamed Title")])
        assert [e.id for e in result.entities] == ["alpha-engine-config-stable-path"]

    def test_a_workflow_with_no_path_is_skipped_not_given_a_minted_id(self):
        assert _fetch_workflows([_wf(None, "pathless")]).entities == ()


class TestTheFourStatesStayFourFacts:
    def test_a_successful_run_is_healthy(self):
        result = _fetch_workflows([_wf(".github/workflows/a.yml", "A", last_run=_run("success"))])
        assert result.entities[0].state is State.HEALTHY

    def test_a_failed_run_is_failed(self):
        result = _fetch_workflows([_wf(".github/workflows/a.yml", "A", last_run=_run("failure"))])
        assert result.entities[0].state is State.FAILED

    def test_a_workflow_that_has_NEVER_run_says_exactly_that(self):
        """The most serious finding this adapter can make about a scheduled
        workflow, and the one invisible in any runs-only listing — which is why
        the lister enumerates workflows first and joins runs onto them."""
        e = _fetch_workflows([_wf(".github/workflows/never.yml", "Never")]).entities[0]
        assert e.state is State.NEVER_RAN, (
            "§8.3 has a member for exactly this — UNREPORTED would blur "
            "'never executed' into 'we cannot see it'"
        )
        assert e.provenance.as_of is None, "a never-run workflow must not carry an invented timestamp"

    def test_an_in_flight_run_keeps_the_last_state_and_flags_itself(self):
        """§8.3's thirteen have no in-progress member (`alpha-engine-config-I6358`).
        Inventing a thirteenth breaks the closed vocabulary every consumer
        switches on; rendering UNREPORTED would blink a healthy nightly job to
        'nothing reported' every night while it ran. The fact is carried in
        detail instead of being lost or faked."""
        e = _fetch_workflows([
            _wf(".github/workflows/a.yml", "A", last_run=_run("success", status="in_progress"))
        ]).entities[0]
        assert e.state is State.HEALTHY
        assert e.detail["in_flight"] is True

    def test_an_in_flight_run_with_no_prior_conclusion_is_not_green(self):
        """The first-ever run being in flight must not resolve to HEALTHY off an
        empty conclusion string."""
        e = _fetch_workflows([
            _wf(".github/workflows/a.yml", "A", last_run=_run(None, status="in_progress"))
        ]).entities[0]
        assert e.state is State.DEGRADED

    def test_a_host_disabled_workflow_is_DISABLED_not_failed(self):
        e = _fetch_workflows([
            _wf(".github/workflows/a.yml", "A", state="disabled_manually", last_run=_run("failure"))
        ]).entities[0]
        assert e.state is State.DISABLED

    def test_an_unrecognised_conclusion_is_DEGRADED_never_healthy(self):
        """A conclusion this adapter has never seen is a fact about the host,
        not a healthy workflow. `success` is the only value that may be green."""
        e = _fetch_workflows([
            _wf(".github/workflows/a.yml", "A", last_run=_run("some_new_thing"))
        ]).entities[0]
        assert e.state is State.DEGRADED


class TestItDoesNotDisturbWhatTheAdapterAlreadyDid:
    def test_workflows_are_not_emitted_unless_opted_in(self):
        result = git_host.fetch(
            {"org": "o", "repos": ["r"]},
            lister=lambda org, repo: [],
            pr_lister=lambda org, repo: [],
            workflow_lister=lambda org, repo: [_wf(".github/workflows/a.yml", "A")],
        )
        assert result.entities == ()

    def test_a_workflow_listing_failure_never_drops_the_issues_already_read(self):
        def boom(org, repo):
            raise RuntimeError("host unreachable")

        result = git_host.fetch(
            {"org": "o", "repos": ["r"], "include_workflow_runs": True},
            lister=lambda org, repo: [
                {"number": 1, "title": "t", "state": "OPEN", "labels": [],
                 "updatedAt": "2026-08-10T12:00:00Z", "url": "u"},
            ],
            pr_lister=lambda org, repo: [],
            workflow_lister=boom,
        )
        assert [e.id for e in result.entities] == ["r-I1"]
        assert result.status is AdapterStatus.OK, (
            "entities were read; a partial failure must not discard them"
        )


def test_a_minted_token_is_never_truncated(monkeypatch):
    """codex 9959441e28fccc24: the token went through the 240-char reason
    bound, so a longer credential was sent cut short."""
    import subprocess

    long_token = "ghs_" + "x" * 400
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=f"\n{long_token}\nextra\n", stderr=""),
    )
    assert git_host._mint_token(["helper"], "org", "repo") == long_token


# ------------------------------------------------------- merged PRs over REST
# The /page/merges feed reads the host directly (it replaced a merged-PR
# ledger a separate job published to S3): one issues listing per repo, which
# carries pull requests too, read with the configured read token.

class _Resp:
    """A host response: JSON body, and the cursor ``Link`` header the host
    sends while more pages follow."""

    def __init__(self, body, next_url=None):
        self._body = json.dumps(body).encode()
        self.headers = {"Link": f'<{next_url}>; rel="next"'} if next_url else {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def read(self):
        return self._body


NOW = datetime(2026, 12, 23, 18, 0, tzinfo=timezone.utc)
API = "https://api.test"


def _cursor_host(pages, calls):
    """Pages served by an opaque cursor, as the host does on large repos."""
    def urlopen(req, timeout=None):
        calls.append(req.full_url)
        i = int(req.full_url.split("after=", 1)[1]) if "after=" in req.full_url else 0
        nxt = f"{API}/repos/o/r/issues?after={i + 1}" if i + 1 < len(pages) else None
        return _Resp(pages[i], nxt)
    return urlopen


def _issue(n, updated, **extra):
    return {"number": n, "title": f"t{n}", "state": "closed", "labels": [{"name": "P1"}],
            "updated_at": updated, "html_url": f"https://h/{n}", "user": {"login": "ne-groomer[bot]"},
            **extra}


def _rest(monkeypatch, pages, calls):
    """fetch over the production REST path, served by the fake host."""
    import subprocess
    monkeypatch.setattr(git_host, "_REST_CACHE", {})
    monkeypatch.setattr(git_host.subprocess, "run",
                        lambda argv, **k: subprocess.CompletedProcess(argv, 0, stdout="tok\n", stderr=""))
    host = _cursor_host(pages, calls)
    return lambda **extra: git_host.fetch(
        {"org": "o", "repos": ["r"], "include_prs": True, "include_open_prs": False,
         "window_days": 7, "token_command": ["helper", "{repo}"], "api_url": API, **extra},
        now=NOW, urlopen=host)


def _merges(issues, pulls, **extra):
    return git_host.fetch({"org": "o", "repos": ["r"], "include_issues": False, "include_prs": True,
                           "include_open_prs": False, "window_days": 7, **extra},
                          lister=issues, pr_lister=pulls, now=NOW)


def test_one_cursor_listing_maps_merged_prs_and_merges_per_day(monkeypatch):
    """The production path: the windowed query, cursor paging, the merged PR's
    declared fields and the per-day count all come from one listing."""
    page1 = [_issue(9, "2026-12-23T01:00:00Z", pull_request={"merged_at": "2026-12-22T10:00:00Z"}),
             _issue(7, "2026-12-21T00:00:00Z")]
    page2 = [_issue(5, "2026-12-16T01:00:00Z", pull_request={"merged_at": "2026-12-16T00:30:00Z"})]
    calls = []
    read = _rest(monkeypatch, [page1, page2], calls)
    result = read()
    assert calls[0] == (f"{API}/repos/o/r/issues?state=all&sort=updated&direction=desc"
                        "&since=2026-12-16T00:00:00Z&per_page=100")
    assert calls[1] == f"{API}/repos/o/r/issues?after=1" and result.unavailable == ()
    assert [e.id for e in result.entities if e.kind is Kind.DECISION] == ["r-I7"]  # PRs are not issues
    fields = next(e for e in result.entities if e.id == "o/r#9").detail["fields"]
    assert fields["author"]["value"] == "ne-groomer[bot]" and fields["pr"]["value"] == "https://h/9"
    days = {e.facets["day"]: e.detail["fields"]["prs_merged"]["value"]
            for e in result.entities if e.facets.get("record") == "merged-day"}
    assert sorted(days) == [f"2026-12-{d}" for d in range(16, 24)]  # the first day is whole
    assert (days["2026-12-16"], days["2026-12-22"], days["2026-12-21"]) == (1, 1, 0)
    assert result.status is AdapterStatus.OK
    read()
    assert len(calls) == 2  # the next build: the whole listing is one cache entry


def test_a_listing_longer_than_the_backstop_is_reported_and_counts_unknown(monkeypatch):
    monkeypatch.setattr(git_host, "LIST_PAGES", 2)
    pages = [[_issue(n, "2026-12-22T00:00:00Z", pull_request={"merged_at": "2026-12-22T00:00:00Z"})]
             for n in range(3)]
    result = _rest(monkeypatch, pages, [])(include_issues=False)
    assert result.unavailable == ("r (listing stopped at 2 pages inside the window)",)
    assert next(e for e in result.entities if e.id == "o/r#unread").state == "unreadable"
    days = [e for e in result.entities if e.facets.get("record") == "merged-day"]
    assert all(e.detail["fields"]["prs_merged"]["value"] is None for e in days)


def test_a_row_that_moves_between_pages_is_counted_once(monkeypatch):
    """A PR updated mid-read shifts down a page and is served twice."""
    pr = _issue(9, "2026-12-22T00:00:00Z", pull_request={"merged_at": "2026-12-22T00:00:00Z"})
    days = {e.facets["day"]: e.detail["fields"]["prs_merged"]["value"]
            for e in _rest(monkeypatch, [[pr], [pr]], [])(include_issues=False).entities if e.facets.get("record") == "merged-day"}
    assert days["2026-12-22"] == 1


def test_a_merged_pr_feed_puts_no_open_pr_on_the_decision_queue():
    prs = [{"number": 1, "title": "open", "state": "OPEN", "labels": [], "updatedAt": "u",
            "url": "x", "mergedAt": None},
           {"number": 2, "title": "merged", "state": "CLOSED", "labels": [], "updatedAt": "u",
            "url": "y", "mergedAt": "2026-12-22T00:00:00Z"}]
    result = _merges(lambda o, r: [], lambda o, r: prs)
    assert not any(e.kind is Kind.DECISION for e in result.entities)
    assert any(e.id == "o/r#2" for e in result.entities)


def test_a_token_that_sees_no_pull_request_anywhere_is_unknown_not_zero():
    """An issues-only read can list issues and silently show no PRs; every
    repo empty is an unproven read, while one idle repo stays a count."""
    result = git_host.fetch({"org": "o", "repos": ["a", "b"], "include_issues": False,
                             "include_prs": True, "window_days": 1},
                            lister=lambda o, r: [], pr_lister=lambda o, r: [], now=NOW)
    days = [e for e in result.entities if e.facets.get("record") == "merged-day"]
    assert all(e.detail["fields"]["prs_merged"]["value"] is None for e in days)
    assert "no pull requests visible in any repo inside the window" in result.unavailable

    merged = [{"number": 2, "title": "m", "state": "CLOSED", "labels": [], "updatedAt": "u",
               "url": "y", "mergedAt": "2026-12-23T00:00:00Z"}]
    result = git_host.fetch({"org": "o", "repos": ["a", "b"], "include_issues": False,
                             "include_prs": True, "window_days": 1},
                            lister=lambda o, r: [], pr_lister=lambda o, r: merged if r == "a" else [],
                            now=NOW)
    days = {e.facets["day"]: e.detail["fields"]["prs_merged"]["value"]
            for e in result.entities if e.facets.get("record") == "merged-day"}
    assert days["2026-12-23"] == 1
    assert next(e for e in result.entities if e.id == "o/b#unread").state == "none-in-window"


def test_an_unreadable_repo_is_unknown_with_its_reason_never_a_quiet_day():
    """A repo that cannot be read must not read as 'no merges': it is its own
    `unreadable` row with the reason, and every day's count is unknown."""
    def denied(org, repo):
        raise RuntimeError("HTTP 403: Forbidden")

    result = git_host.fetch({"org": "o", "repos": ["r"], "include_issues": False,
                             "include_prs": True, "window_days": 2},
                            lister=denied, pr_lister=denied, now=NOW)
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == ("r pull requests (HTTP 403: Forbidden)",)
    unread = next(e for e in result.entities if e.id == "o/r#unread")
    assert unread.state == "unreadable"
    assert "HTTP 403" in unread.detail["fields"]["title"]["value"]
    days = [e for e in result.entities if e.facets.get("record") == "merged-day"]
    assert days and all(e.detail["fields"]["prs_merged"]["value"] is None for e in days)
    assert all(e.detail["fields"]["unread"]["value"] == "r" for e in days)


def test_no_token_command_is_a_named_reason_not_an_empty_feed(monkeypatch):
    monkeypatch.setattr(git_host, "_REST_CACHE", {})
    result = git_host.fetch({"org": "o", "repos": ["r"]}, now=NOW)
    assert result.status is AdapterStatus.FAILED
    assert "token_command" in result.unavailable[0]


def test_raw_exception_text_never_reaches_the_page():
    def leaky(org, repo):
        raise ValueError("Authorization: Bearer ghs_secret")

    result = git_host.fetch({"org": "o", "repos": ["r"], "include_issues": False,
                             "include_prs": True, "window_days": 1},
                            lister=leaky, pr_lister=leaky, now=NOW)
    assert result.unavailable == ("r pull requests (ValueError)",)
    assert "ghs_secret" not in str([e.detail for e in result.entities])


def test_the_rest_cache_drops_earlier_days_listings_and_stays_bounded(monkeypatch):
    """A listing's key carries its daily window start, so yesterday's key is
    never read again: without eviction each day's listings stayed in memory
    until the serving worker hit its memory cap."""
    monkeypatch.setattr(git_host, "_REST_CACHE", {})
    monkeypatch.setattr(git_host, "_REST_CACHE_MAX", 3)
    git_host._cache_put("since=2026-11-22", 100.0, ["yesterday"], now=50.0)
    git_host._cache_put("since=2026-11-23", 1000.0, ["today"], now=200.0)
    assert list(git_host._REST_CACHE) == ["since=2026-11-23"]  # the expired day is gone
    for n in range(5):
        git_host._cache_put(f"ref-{n}", 1000.0, n, now=200.0)
    assert len(git_host._REST_CACHE) == 3
    assert list(git_host._REST_CACHE) == ["ref-2", "ref-3", "ref-4"]  # oldest written go first
    assert git_host._cache_get("ref-4", 300.0) == (True, 4)
