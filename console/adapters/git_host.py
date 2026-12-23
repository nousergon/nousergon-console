"""git-host adapter — Decision, Incident and Artifact entities from a Git
host's trackers.

Issues become Decision entities; anything carrying the configured incident
label becomes an Incident (`config.example.yaml`'s `git-host` block). The
identifier is the tracker ref the host assigns — `<repo>-I<N>` — never
console-minted (§2.1).

**Workflow runs, when `include_workflow_runs` is set
(`alpha-engine-config-I6835`).** Each workflow the repo declares becomes a
**Component** at the id the fleet's own discoverer derives for it —
``<repo>-<workflow-file-stem>``, slugified identically — so the registry's
declaration and this observation MERGE (§2.5) instead of rendering the same
workflow twice. 55 registered `github-actions` components emitted nothing the
console could see before this: the tracker half of this adapter reads issues
and PRs and never looked at what a repo actually RUNS.

Folded in here rather than built as a new adapter, per `docs/adapters.md`'s
boundary test: the same source SHAPE (a Git host's API), a different resource.

**Pull requests, when `include_prs` is set (`nousergon-console#59`).** An
open PR becomes a Decision at `<repo>-PR<N>` — a separate namespace from
issues so a repo's issue #12 and PR #12 never collide — answering "what is
waiting on Brian's ruling" alongside open issues. A **merged** PR becomes an
**Artifact** at `<org>/<repo>#<N>` — "which PRs merged, human or agent" is a
fact about a durable produced thing, not an open ruling, so it takes the
kind whose identifier the issue itself declares (`org/repo#N`). A closed,
unmerged PR answers neither question and is not emitted. `include_prs`
defaults false: every existing deployment of this adapter reads issues only
until it opts in, so enabling PR support never changes what an unchanged
config emits.

The host API shape is known to this adapter and nothing else (§2.3). All
topology — org, repo list, the incident label — comes from configuration.

The adapter is hermetic: the network calls are injectable functions,
``lister`` (issues) and ``pr_lister`` (pull requests), so tests run over
recorded fixtures with no live host. In production both come from ONE REST
listing per repo (`rest_listers`: the host's issues endpoint, which returns
pull requests too), with a token from the configured ``token_command`` and the
same in-process response cache as the named-ref reader. That listing is what
replaced the merged-PR ledger a separate job used to publish to S3: the page
reads the host, so there is no copy to go stale.

**Merged PRs per day.** With ``include_prs``, each UTC day inside
``window_days`` is one Signal (`record: merged-day`) carrying the count of
PRs merged that day across every configured repo. A repo that could not be
read makes every day's count unknown (``None``) and names the repo and the
reason, and the repo itself is a row whose value is ``unreadable``: a missing
repo never shows as a quiet day.

**Structural leaf for `consumed-by` (§3.3/§6, `nousergon-console#52`).** A
Decision, Incident or a merged-PR Artifact is a terminal record — it is read
by a human making a ruling or auditing what shipped, not consumed by another
fleet component with a declarable id. The host API this adapter reads
(its issues listing) carries only number, title, tracker state, labels,
author and timestamps: no field names a consuming component, and §2.3 forbids
minting one by reaching into another adapter's output. Unlike
`checks_envelope`/`yaml_directory`/`object_store`/`state_machine`, there is no
config or source field here to declare a consumer from — this is not an
oversight, it is the adapter genuinely having nothing to declare.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import threading
import dataclasses
import json
import re
import shutil
import subprocess
import time
from typing import Any, Callable, Iterable, Mapping, Protocol, TypedDict, cast

from ..model.entity import LABEL_DETAIL, Entity, Provenance
from ..index.build import now_iso
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass
from ..model.kinds import Kind, State

#: A tracker is an OBSERVATION (§2.5): it reports the current state of issues
#: and pull requests, which is a fact about them at a moment in time.
CLAIM_CLASS = ClaimClass.OBSERVATION

name = "repos"
produces = ("decision", "incident", "artifact", "signal")

#: A lister takes (org, repo) and returns the issue (or PR) rows of one repo.
#: Injectable for hermetic tests; the default is `rest_listers`.
Lister = Callable[[str, str], list[dict[str, Any]]]


def _gh_workflow_lister(org: str, repo: str) -> list[dict[str, Any]]:
    """One dict per workflow, carrying its file path and its LAST run.

    Two calls rather than one: `gh workflow list` names every workflow the repo
    has (including ones that have never run — the case that matters most, since
    a scheduled workflow that has never fired is invisible in a runs-only
    listing), and `gh run list` supplies the latest conclusion per workflow.
    """
    wf = subprocess.run(
        [
            "gh", "workflow", "list", "--repo", f"{org}/{repo}",
            "--limit", "200", "--json", "id,name,path,state",
        ],
        capture_output=True, text=True, check=True,
    )
    workflows = json.loads(wf.stdout or "[]")
    runs = subprocess.run(
        [
            "gh", "run", "list", "--repo", f"{org}/{repo}", "--limit", "200",
            "--json", "workflowName,conclusion,status,updatedAt,url,headBranch",
        ],
        capture_output=True, text=True, check=True,
    )
    latest: dict[str, dict[str, Any]] = {}
    for run in json.loads(runs.stdout or "[]"):
        # `gh run list` returns newest first, so the first run seen for a
        # workflow IS its latest — no timestamp comparison, no tie to break.
        latest.setdefault(str(run.get("workflowName")), run)
    for w in workflows:
        w["last_run"] = latest.get(str(w.get("name")))
    return workflows


#: Reads named issues directly (``issue_refs``), one dict per readable issue
#: shaped like the tracker listing's rows plus ``closedAt`` and ``blockedBy`` (the
#: refs of OPEN issues the host records as blocking it). Takes
#: (org, repo, numbers, cache) and may omit a number it could not read: the
#: reader of a missing ref renders it as unreadable, never as closed.
RefReader = Callable[[str, str, list[int], str], list[dict[str, Any]]]

#: `<repo>-I<N>`, the fleet's tracker ref — the same id `_to_entity` assigns,
#: so a named ref and a listed issue are one entity (§2.5's claim merge).
_ISSUE_REF = re.compile(r"^(?P<repo>[A-Za-z0-9._-]+)-I(?P<number>[0-9]+)$")


def parse_issue_ref(ref: str) -> tuple[str, int] | None:
    """``alpha-engine-config-I12`` -> (``alpha-engine-config``, 12), or None."""
    m = _ISSUE_REF.match(str(ref).strip())
    return (m.group("repo"), int(m.group("number"))) if m else None


class RefReadError(RuntimeError):
    """A reader could not read ANY of a repo's named refs, and says why.

    Raised instead of returning an empty list, because an empty list is
    indistinguishable from "every ref was a PR number" and leaves the source
    reading FAILED with no reason (alpha-engine-config-I12937: all 60 refs
    unavailable for days, each failing in well under a millisecond, and
    nothing on the surface naming the missing CLI that caused it).
    """


#: Bound on host error text carried into ``unavailable`` — a reason, not a log.
_REASON_CHARS = 240


def _first_line(text: str) -> str:
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()[:_REASON_CHARS]
    return ""


def _describe(exc: BaseException, *, stdout: bool = True) -> str:
    """One line naming why a host call failed, never its full output.

    ``stdout=False`` for a command whose stdout is a credential (the token
    command): there the reason comes from stderr or the exit code only.
    """
    if isinstance(exc, subprocess.CalledProcessError):
        detail = _first_line(exc.stderr) or (_first_line(exc.stdout) if stdout else "")
        return f"exit {exc.returncode}" + (f": {detail}" if detail else "")
    return _first_line(f"{type(exc).__name__}: {exc}") or type(exc).__name__


def _issue_row(get_json: Callable[[str], Any], repo: str,
               base: str) -> dict[str, Any] | None:
    """One named issue as a ref-reader row, or None for a PR number.

    ``get_json`` reads one host path and RAISES on failure; the issue read's
    error propagates (the caller counts it), the dependency read's never does —
    no dependency read is no claim, not an unread ref.
    """
    issue = get_json(base) or {}
    if not issue or "pull_request" in issue:
        return None  # a PR number is not an issue ref (the key, whatever its body)
    blocked_by: list[str] = []
    if str(issue.get("state", "")).lower() == "open":
        try:
            deps = get_json(f"{base}/dependencies/blocked_by") or []
        except Exception:  # noqa: BLE001 - no dependency read is no claim
            deps = []
        for dep in deps if isinstance(deps, list) else []:
            if str(dep.get("state", "")).lower() != "open":
                continue
            dep_repo = str(dep.get("repository_url", "")).rsplit("/", 1)[-1] or repo
            blocked_by.append(f"{dep_repo}-I{dep.get('number')}")
    return {
        "number": issue.get("number"),
        "title": issue.get("title", ""),
        "state": str(issue.get("state", "")).upper(),
        "labels": [{"name": lab.get("name", "")} for lab in issue.get("labels", [])],
        "updatedAt": issue.get("updated_at"),
        "closedAt": issue.get("closed_at"),
        "stateReason": issue.get("state_reason"),  # pyright: ignore[reportUnknownMemberType]
        "url": issue.get("html_url"),
        "blockedBy": blocked_by,
    }


def _read_named(get_json: Callable[[str], Any], org: str, repo: str,
                numbers: list[int], how: str) -> list[dict[str, Any]]:
    """Every named issue of one repo through ``get_json``. A ref that errors is
    omitted, never guessed; EVERY ref erroring raises `RefReadError` carrying
    the first error, because that is a fact about the reader, not the refs."""
    out: list[dict[str, Any]] = []
    first_error: str | None = None
    errors = 0
    def read(number: int) -> tuple[dict[str, object] | None, str | None]:
        try:
            return _issue_row(get_json, repo, f"repos/{org}/{repo}/issues/{number}"), None
        except Exception as exc:  # unread ref stays visible in the ordered fold below
            return None, _describe(exc)

    # Small JSON reads, bounded independently of the outer adapter pool.
    # Preserve declared order and first-error attribution despite completion order.
    with ThreadPoolExecutor(max_workers=3) as pool:
        for row, error in pool.map(read, numbers):
            if error is not None:
                errors += 1
                if first_error is None:
                    first_error = error
            elif row is not None:
                out.append(row)
    if numbers and errors == len(numbers):
        raise RefReadError(f"every {how} read failed; first: {first_error}")
    return out


def _gh_ref_reader(org: str, repo: str, numbers: list[int],
                   cache: str) -> list[dict[str, Any]]:
    """REST, one issue per call, through `gh api --cache` so a rebuild every
    few minutes costs the host one read per ref per cache window rather than
    one per build. A ref that errors is omitted, never guessed.

    Two failures are not per-ref and are raised as `RefReadError` so the
    source carries the reason: `gh` absent from the process's PATH (checked
    once, before any call — a service unit's PATH is not a login shell's), and
    EVERY ref in the repo erroring (unauthenticated, no network), where the
    first error's message is the reason.
    """
    gh = shutil.which("gh")
    if gh is None:
        raise RefReadError(
            "gh CLI not found on this process's PATH; named issue refs are read "
            "through an authenticated `gh`, or set `planner.fetch.token_command` "
            "to read them over REST with no CLI (alpha-engine-config-I12821)")

    def get_json(path: str) -> Any:
        return json.loads(subprocess.run(
            [gh, "api", "--cache", cache, path],
            capture_output=True, text=True, check=True,
        ).stdout or "null")

    return _read_named(get_json, org, repo, numbers, "`gh api`")


#: ``15m`` / ``1h`` / ``30s`` / ``0`` -> seconds. Same vocabulary `gh --cache`
#: takes, so one config key means one thing whichever reader is configured.
_DURATION = re.compile(r"^\s*(?P<n>[0-9]+)\s*(?P<unit>[smhd]?)\s*$")
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def _cache_seconds(cache: str) -> float:
    m = _DURATION.match(str(cache))
    if not m:
        return 0.0
    return float(int(m.group("n")) * _UNIT_SECONDS[m.group("unit")])


#: In-process, per-path response memo for the REST reader: what `gh api
#: --cache` keeps on disk, kept in memory instead, so the reader needs no
#: writable home (the console unit is `ProtectHome=read-only`). Successful
#: reads only — an error is retried on the next build, never remembered.
_REST_CACHE: dict[str, tuple[float, Any]] = {}

#: Most entries `_REST_CACHE` holds. In use per window (2026-12-23): about 150
#: named refs, as many dependency reads, a few epic pages and one listing per
#: merged-PR repo (about 40), so about 350; 4096 is over 10x that. Past it
#: the oldest-written entries go first.
_REST_CACHE_MAX = 4096
_REST_CACHE_LOCK = threading.Lock()


def _cache_get(key: str, now: float) -> tuple[bool, object]:
    """(hit, value) for a live entry of `_REST_CACHE`."""
    with _REST_CACHE_LOCK:
        hit = _REST_CACHE.get(key)
    if hit is not None and hit[0] > now:
        return True, cast(object, hit[1])
    return False, None


def _cache_put(key: str, expires: float, value: object, now: float) -> None:
    """Store one entry, dropping every expired entry first and then the
    oldest-written ones past `_REST_CACHE_MAX`. A key that changes over time
    (a listing's daily window start) never leaves its old entries behind."""
    with _REST_CACHE_LOCK:
        for k in [k for k, (until, _) in _REST_CACHE.items() if until <= now]:
            del _REST_CACHE[k]
        _REST_CACHE.pop(key, None)  # re-inserted last: dict order is write order
        _REST_CACHE[key] = (expires, value)
        while len(_REST_CACHE) > _REST_CACHE_MAX:
            del _REST_CACHE[next(iter(_REST_CACHE))]

#: Bound on one host call, so one hung read cannot stall an index build.
_REST_TIMEOUT_SECONDS = 20
_TOKEN_TIMEOUT_SECONDS = 60


def _mint_token(token_command: list[str], org: str, repo: str) -> str:
    """Run the configured command and return the first line of its stdout.

    The command is configuration (e.g. a credential helper that mints a
    short-lived, repo-scoped token), so the console holds no secret and stores
    none: the token lives for one repo's reads inside one build. Its stderr is
    carried as the reason when it fails; its stdout never is.
    """
    argv = [str(a).replace("{org}", org).replace("{repo}", repo)
            for a in token_command]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, check=True,
                             timeout=_TOKEN_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - becomes the source's reason
        raise RefReadError(f"token_command failed: {_describe(exc, stdout=False)}") from None
    # The first non-blank line, untruncated: `_first_line` bounds REASON text
    # to _REASON_CHARS, and a token cut to that length is a wrong credential.
    token = next((ln.strip() for ln in str(out.stdout or "").splitlines() if ln.strip()), "")
    if not token:
        raise RefReadError("token_command printed no token")
    return token


#: The ``rel="next"`` URL of a ``Link`` response header (RFC 8288).
_LINK_NEXT = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


def _rest_session(token_command: list[str], api_url: str,
                  urlopen: Callable[..., object] | None, org: str,
                  repo: str) -> Callable[[str], tuple[object, str | None]]:
    """One repo's uncached REST call: ``url -> (body, next page URL)``, with a
    token minted lazily from ``token_command`` on the first call. A next URL
    off ``api_url`` is dropped, so the token is only ever sent to the host."""
    import urllib.error
    import urllib.request

    opener: Callable[..., object] = urlopen or urllib.request.urlopen
    base_url = str(api_url).rstrip("/")
    token: list[str] = []
    token_lock = threading.Lock()

    def call(url: str) -> tuple[object, str | None]:
        with token_lock:
            if not token:
                token.append(_mint_token(token_command, org, repo))
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token[0]}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "nousergon-console",
        })
        try:
            with cast(_Response, opener(req, timeout=_REST_TIMEOUT_SECONDS)) as resp:
                body = cast(object, json.loads(resp.read().decode("utf-8") or "null"))
                headers = cast("Mapping[str, str] | None", getattr(resp, "headers", None))
                link = str(headers.get("Link") or "") if headers is not None else ""
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from None
        m = _LINK_NEXT.search(link)
        nxt = m.group(1) if m and m.group(1).startswith(base_url + "/") else None
        return body, nxt

    return call


def _rest_getter(token_command: list[str], api_url: str,
                 urlopen: Callable[..., object] | None, org: str, repo: str,
                 ttl: float) -> Callable[[str], object]:
    """One repo's REST ``get_json``: a token minted lazily from
    ``token_command`` (a fully cached repo mints nothing) and each successful
    response memoised for ``ttl`` seconds in `_REST_CACHE`."""
    base_url = str(api_url).rstrip("/")
    call = _rest_session(token_command, api_url, urlopen, org, repo)

    def get_json(path: str) -> object:
        url = f"{base_url}/{path}"
        now = time.monotonic()
        found, cached = _cache_get(url, now)
        if found:
            return cached
        body = call(url)[0]
        if ttl > 0:
            _cache_put(url, now + ttl, body, now)
        return body

    return get_json


class _Response(Protocol):
    def __enter__(self) -> "_Response": ...
    def __exit__(self, *exc: object) -> None: ...
    def read(self) -> bytes: ...


def rest_ref_reader(token_command: list[str],
                    api_url: str = "https://api.github.com",
                    urlopen: Callable[..., Any] | None = None) -> RefReader:
    """A `RefReader` that calls the host's REST API directly with a token
    from ``token_command`` — no `gh`, no PATH dependency, no writable home
    (alpha-engine-config-I12821 / -I12937: the box has no `gh`, so the gh
    reader failed every ref in well under a millisecond).

    ``urlopen`` is injectable for hermetic tests; the default is urllib's.
    """
    def reader(org: str, repo: str, numbers: list[int],
               cache: str) -> list[dict[str, Any]]:
        get_json = _rest_getter(token_command, api_url, urlopen, org, repo,
                                _cache_seconds(cache))
        return _read_named(get_json, org, repo, numbers, "REST")

    return reader


#: One raw JSON object from the host.
JsonObject = dict[str, object]

#: Reads one epic's sub-issues: (org, repo, number, cache) -> the host's raw
#: sub-issue rows. Raises when the epic cannot be read; an epic with no
#: sub-issues is an empty list, which is a different answer.
SubIssueReader = Callable[[str, str, int, str], list[JsonObject]]

#: Sub-issue pages read per epic (100 rows each).
SUB_ISSUE_PAGES = 3


class SubIssue(TypedDict):
    """One sub-issue in the planning board's item shape."""

    ref: str
    title: str
    closed: bool
    url: str | None
    labels: list[str]
    updated_at: str | None
    closed_at: str | None


def _objects(value: object) -> list[JsonObject]:
    """The JSON objects in a JSON array; raises when it is not an array."""
    if not isinstance(value, list):
        raise RuntimeError(f"the host answered {type(value).__name__}, not a list")
    return [cast(JsonObject, r) for r in cast(list[object], value) if isinstance(r, dict)]


def _sub_issues(get_json: Callable[[str], object], org: str, repo: str,
                number: int) -> list[JsonObject]:
    rows: list[JsonObject] = []
    for page in range(1, SUB_ISSUE_PAGES + 1):
        batch = _objects(get_json(f"repos/{org}/{repo}/issues/{number}/sub_issues"
                                  f"?per_page=100&page={page}") or [])
        rows.extend(batch)
        if len(batch) < 100:
            break
    return rows


def rest_sub_issue_reader(token_command: list[str],
                          api_url: str = "https://api.github.com",
                          urlopen: Callable[..., object] | None = None) -> SubIssueReader:
    """A `SubIssueReader` over REST with a minted token, cached like the ref
    reader: one call per epic per cache window, on the box's App token and
    never on a person's API limit."""
    getters: dict[tuple[str, str, str], Callable[[str], object]] = {}
    getter_lock = threading.Lock()

    def reader(org: str, repo: str, number: int, cache: str) -> list[JsonObject]:
        # One lazy token per repository, not per epic. Scope stays at this batch;
        # the next build creates a new reader and obtains a fresh token if needed.
        key = (org, repo, cache)
        with getter_lock:
            if key not in getters:
                getters[key] = _rest_getter(token_command, api_url, urlopen, org, repo,
                                            _cache_seconds(cache))
            get_json = getters[key]
        return _sub_issues(get_json, org, repo, number)

    return reader


#: Reads one file of one repository: path -> (text, its page on the host).
#: Raises with the host's reason when the file cannot be read; an unreadable
#: file is never returned as empty text.
FileReader = Callable[[str], tuple[str, str | None]]


def rest_file_reader(config: Mapping[str, object], repo: str,
                     urlopen: Callable[..., object] | None = None) -> FileReader:
    """A repository's files over the host's contents API, on the same minted
    token and response cache as the issue readers (`_rest_getter`).

    ``config`` carries ``org`` and ``token_command``, and optionally ``ref``
    (default: the repository's default branch), ``cache`` and ``api_url``.
    REST only: the box has no `gh`, and a workstation can still name
    ``gh auth token`` as its token command."""
    import base64
    from urllib.parse import quote

    org = str(config.get("org") or "")
    ref = str(config.get("ref") or "")
    get_json = _rest_getter(_token_command(config),
                            str(config.get("api_url") or "https://api.github.com"),
                            urlopen, org, repo, _cache_seconds(str(config.get("cache") or "15m")))

    def read(path: str) -> tuple[str, str | None]:
        query = f"?ref={quote(ref, safe='')}" if ref else ""
        body = get_json(f"repos/{org}/{repo}/contents/{quote(path)}{query}")
        if not isinstance(body, dict):
            raise RuntimeError(f"{path} is a directory, not a file")
        doc = cast(JsonObject, body)
        if doc.get("type") != "file" or doc.get("encoding") != "base64":
            raise RuntimeError(f"{path} is not a file the contents API returns whole "
                               f"(type {doc.get('type')!r}, encoding {doc.get('encoding')!r})")
        text = base64.b64decode(str(doc.get("content") or "")).decode("utf-8")
        return text, _opt_str(doc.get("html_url"))

    return read


def _gh_sub_issue_reader(org: str, repo: str, number: int,
                         cache: str) -> list[JsonObject]:
    gh = shutil.which("gh")
    if gh is None:
        raise RefReadError("gh CLI not found on this process's PATH and no "
                           "`planner.fetch.token_command` is set")

    def get_json(path: str) -> object:
        return cast(object, json.loads(subprocess.run(
            [gh, "api", "--cache", cache, path],
            capture_output=True, text=True, check=True,
        ).stdout or "null"))

    return _sub_issues(get_json, org, repo, number)


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def sub_issue_row(row: Mapping[str, object], repo: str) -> SubIssue:
    """One host sub-issue row in the planner's item shape."""
    sub_repo = str(row.get("repository_url") or "").rsplit("/", 1)[-1] or repo
    raw_labels = row.get("labels")
    labels = [str(cast(JsonObject, lab).get("name", ""))
              for lab in (cast(list[object], raw_labels) if isinstance(raw_labels, list) else [])
              if isinstance(lab, dict)]
    return SubIssue(
        ref=f"{sub_repo}-I{row.get('number')}",
        title=str(row.get("title") or ""),
        closed=str(row.get("state", "")).lower() == "closed",
        url=_opt_str(row.get("html_url")),
        labels=sorted(labels),
        updated_at=_opt_str(row.get("updated_at")),
        closed_at=_opt_str(row.get("closed_at")),
    )


def _token_command(config: Mapping[str, object]) -> list[str]:
    raw = config.get("token_command")
    if isinstance(raw, str):
        return raw.split()
    if isinstance(raw, list):
        return [str(a) for a in cast(list[object], raw)]
    return []


def fetch_sub_issues(
    config: Mapping[str, object],
    epics: Iterable[str],
    reader: SubIssueReader | None = None,
) -> tuple[dict[str, list[SubIssue]], AdapterResult]:
    """Every named epic's sub-issues, keyed by epic ref, plus the source's
    envelope. An epic that cannot be read is absent from the mapping and
    named in ``unavailable`` with the reason: unread, never "no issues"."""
    org = str(config.get("org") or "")
    name = str(config.get("_name") or "planner-epics")
    cache = str(config.get("cache") or "15m")
    wanted = [e for e in dict.fromkeys(epics) if parse_issue_ref(e) is not None]
    if not org:
        return {}, AdapterResult(claim_class=CLAIM_CLASS, fetched_at=now_iso(), name=name,
                                 status=AdapterStatus.FAILED, unavailable=("all",))
    if reader is None:
        token_command = _token_command(config)
        reader = (rest_sub_issue_reader(token_command,
                                        str(config.get("api_url") or "https://api.github.com"))
                  if token_command else _gh_sub_issue_reader)
    out: dict[str, list[SubIssue]] = {}
    unavailable: list[str] = []
    def read(epic: str) -> tuple[str, list[SubIssue] | None, str | None]:
        parsed = parse_issue_ref(epic)
        assert parsed is not None  # filtered above
        repo, number = parsed
        try:
            raw = reader(org, repo, number, cache)
            return epic, [sub_issue_row(r, repo) for r in raw], None
        except Exception as exc:  # this epic remains unread, not empty
            return epic, None, f"{epic} ({_describe(exc)})"

    with ThreadPoolExecutor(max_workers=3) as pool:
        for epic, rows, error in pool.map(read, wanted):
            if error is not None:
                unavailable.append(error)
            elif rows is not None:
                out[epic] = rows
    status = AdapterStatus.FAILED if unavailable and not out else AdapterStatus.OK
    return out, AdapterResult(claim_class=CLAIM_CLASS, fetched_at=now_iso(), name=name,
                              status=status, unavailable=tuple(unavailable))


def fetch_refs(
    config: dict[str, Any],
    refs: Iterable[str],
    ref_reader: RefReader | None = None,
) -> AdapterResult:
    """Read NAMED issues, whatever their age (`alpha-engine-config-I12152`).

    `fetch` lists the newest 200 issues per repo, which is the right window for
    the Decision Queue and the wrong one for a plan: a milestone that requires
    an issue filed months ago would read it as absent. The planner declares
    exactly which refs it needs, and this reads those and nothing else. Same
    source shape as `fetch` — a Git host's issues API — so it lives here, per
    `docs/adapters.md`'s boundary test, and emits the same entity at the same
    id, carrying ``closed_at`` and ``blocked_by`` as well.
    """
    org = config.get("org")
    name = config.get("_name", "planner-issues")
    incident_label = config.get("incident_label", "incident")
    cache = str(config.get("cache", "15m"))
    by_repo: dict[str, list[int]] = {}
    for ref in refs:
        parsed = parse_issue_ref(ref)
        if parsed is not None:
            by_repo.setdefault(parsed[0], []).append(parsed[1])
    if not org:
        return AdapterResult(claim_class=CLAIM_CLASS, fetched_at=now_iso(), name=name,
                             status=AdapterStatus.FAILED, unavailable=("all",))
    reader = ref_reader
    if reader is None:
        # A configured token command selects the CLI-free REST reader; without
        # one the `gh` reader is unchanged (alpha-engine-config-I12821).
        token_command = config.get("token_command")
        if isinstance(token_command, str):
            token_command = token_command.split()
        if token_command:
            reader = rest_ref_reader(
                [str(a) for a in token_command],
                str(config.get("api_url") or "https://api.github.com"))
        else:
            reader = _gh_ref_reader
    entities: list[Entity] = []
    unavailable: list[str] = []
    reasons: list[str] = []
    for repo, numbers in sorted(by_repo.items()):
        wanted = sorted(set(numbers))
        try:
            items = reader(org, repo, wanted, cache)
        except Exception as exc:  # noqa: BLE001 - this repo's refs are unread, not empty
            unavailable.extend(f"{repo}-I{n}" for n in wanted)
            # The reason rides in ``unavailable`` beside the refs it explains,
            # the same carrier `config._config_error_result` uses, so a FAILED
            # source says WHY on every surface that lists it — once per
            # distinct reason, not once per repo.
            reason = f"reason: {_describe(exc)}"
            if reason not in reasons:
                reasons.append(reason)
            continue
        seen = set()
        for item in items:
            ent = _to_entity(org, repo, item, incident_label)
            detail = dict(ent.detail)
            detail["closed_at"] = item.get("closedAt")
            detail["state_reason"] = item.get("stateReason")
            detail["blocked_by"] = sorted(item.get("blockedBy") or [])
            entities.append(dataclasses.replace(ent, detail=detail))
            seen.add(item.get("number"))
        unavailable.extend(f"{repo}-I{n}" for n in wanted if n not in seen)
    status = (AdapterStatus.FAILED if unavailable and not entities
              else AdapterStatus.OK)
    return AdapterResult(claim_class=CLAIM_CLASS, fetched_at=now_iso(), name=name,
                         status=status, entities=tuple(entities),
                         unavailable=tuple(reasons + unavailable))


#: Listing pages followed per repo (100 rows each, by ``Link: rel="next"``,
#: the host's cursor; numbered pages are refused past a depth on big repos).
#: A backstop, not a limit: measured 2026-12-23, the busiest repo had 4,370
#: rows updated in 30 days (44 pages), so 200 pages is 4.6x that. Reaching it
#: is named in ``unavailable`` and makes the day counts unknown, never short.
LIST_PAGES = 200

#: Days of merges the default listing covers, newest first.
DEFAULT_WINDOW_DAYS = 30


def _list_tracker(call: Callable[[str], tuple[object, str | None]], first_url: str,
                  ) -> tuple[list[JsonObject], bool]:
    """Every row of one listing, following the next-page cursor from
    ``first_url``, and whether `LIST_PAGES` stopped it first. A row seen on
    an earlier page wins: rows move between pages as they are updated during
    the read, so a number is kept once, at its newest position."""
    rows: list[JsonObject] = []
    seen: set[object] = set()
    url: str | None = first_url
    for _ in range(LIST_PAGES):
        if url is None:
            return rows, False
        body, url = call(url)
        for row in _objects(body or []):
            if row.get("number") not in seen:
                seen.add(row.get("number"))
                rows.append(row)
    return rows, url is not None


def tracker_row(raw: Mapping[str, object]) -> dict[str, object]:
    """One host issue-listing row in the shape `fetch` reads; a pull request
    carries ``mergedAt`` (None when unmerged), an issue does not."""
    raw_labels = raw.get("labels")
    labels = [{"name": str(cast(JsonObject, lab).get("name", ""))}
              for lab in (cast(list[object], raw_labels) if isinstance(raw_labels, list) else [])
              if isinstance(lab, dict)]
    user = raw.get("user")
    row: dict[str, object] = {
        "number": raw.get("number"),
        "title": str(raw.get("title") or ""),
        "state": str(raw.get("state") or "").upper(),
        "labels": labels,
        "updatedAt": raw.get("updated_at"),
        "url": raw.get("html_url"),
        "author": str(cast(JsonObject, user).get("login") or "") if isinstance(user, dict) else "",
    }
    pull = raw.get("pull_request")
    if isinstance(pull, dict):
        row["mergedAt"] = cast(JsonObject, pull).get("merged_at")
    return row


def rest_listers(token_command: list[str], api_url: str, cache: str, since: str,
                 urlopen: Callable[..., object] | None = None,
                 ) -> tuple[Lister, Lister, list[str]]:
    """(issue lister, PR lister, notes) over ONE REST listing per repo.

    The two listers share the read, so a repo costs the host one paged
    listing per cache window whichever resources are enabled. ``notes`` names
    each repo whose listing stopped at `LIST_PAGES`; ``since`` is passed to
    the host, so the listing ends at the window's edge. A failed read is
    remembered for this fetch and raised to both listers: one reason, not two
    reads."""
    read: dict[str, list[dict[str, object]] | Exception] = {}
    notes: list[str] = []
    ttl = _cache_seconds(cache)
    base_url = str(api_url).rstrip("/")

    def rows(org: str, repo: str) -> list[dict[str, object]]:
        if repo not in read:
            try:
                first = (f"{base_url}/repos/{org}/{repo}/issues?state=all&sort=updated"
                         f"&direction=desc&since={since}&per_page=100")
                # The WHOLE listing is one cache entry, so a build never mixes
                # fresh pages with cached ones.
                now = time.monotonic()
                found, cached = _cache_get(first, now)
                if found:
                    projected, truncated = cast(tuple[list[dict[str, object]], bool], cached)
                else:
                    if not token_command:
                        raise RefReadError("no `token_command` is configured to mint a read token")
                    raw, truncated = _list_tracker(
                        _rest_session(token_command, api_url, urlopen, org, repo), first)
                    # Only the fields `fetch` reads are kept, never whole rows.
                    projected = [tracker_row(r) for r in raw]
                    if ttl > 0:
                        _cache_put(first, now + ttl, (projected, truncated), now)
                if truncated:
                    notes.append(f"{repo} (listing stopped at {LIST_PAGES} pages inside the window)")
                read[repo] = projected
            except Exception as exc:  # noqa: BLE001 - re-raised below, to each lister
                read[repo] = exc
        got = read[repo]
        if isinstance(got, Exception):
            raise got
        return got

    def issues(org: str, repo: str) -> list[dict[str, object]]:
        return [r for r in rows(org, repo) if "mergedAt" not in r]

    def pulls(org: str, repo: str) -> list[dict[str, object]]:
        return [r for r in rows(org, repo) if "mergedAt" in r]

    return issues, pulls, notes


#: A reason this adapter wrote itself: the REST getter's ``HTTP <code>: ...``.
_OWN_HTTP_REASON = re.compile(r"^HTTP [0-9]{3}\b")


def _listing_reason(exc: BaseException) -> str:
    """Why a listing failed, in words this adapter or the token reader wrote
    (an HTTP status, a missing token command); any other exception is named by
    its type only, so no raw host or library text reaches a page."""
    text = _first_line(str(exc))
    if isinstance(exc, RefReadError) or _OWN_HTTP_REASON.match(text):
        return text
    return type(exc).__name__


def _unread_prs(org: str, repo: str, reason: str, state: str = "unreadable") -> Entity:
    """The row a repo with no merged PR read shows in the merged list:
    ``unreadable`` with the reason, so its absence is never read as no merges,
    or ``none-in-window`` for a repo the host showed no pull request at all."""
    return Entity(
        kind=Kind.ARTIFACT,
        id=f"{org}/{repo}#unread",
        state=state,
        provenance=Provenance(source=f"{org}/{repo}", as_of=None, evidence=None),
        facets={"repo": f"{org}/{repo}", "record": "merged-pr"},
        detail={
            LABEL_DETAIL: f"{repo}: no merged PRs read",
            "fields": {
                "repo": {"value": repo, "render": "text"},
                "title": {"value": f"{'not read' if state == 'unreadable' else 'none'}: {reason}",
                          "render": "text"},
            },
        },
    )


def _merged_days(org: str, merged: list[str], since: datetime, now: datetime,
                 unread: list[str]) -> list[Entity]:
    """One Signal per UTC day from ``since``'s day (a midnight) through today: the PRs
    merged that day across the configured repos, or unknown (``None``) with
    the unread repos named when any repo was not fully read."""
    counts: dict[str, int] = {}
    for at in merged:
        day = str(at)[:10]
        counts[day] = counts.get(day, 0) + 1
    out: list[Entity] = []
    day = since.date()
    while day <= now.date():
        iso = day.isoformat()
        known = not unread
        out.append(Entity(
            kind=Kind.SIGNAL,
            id=f"merged-prs:{org}@{iso}",
            state="complete" if known else "incomplete",
            provenance=Provenance(source=f"git-host:{org}", as_of=f"{iso}T00:00:00Z",
                                  evidence=None),
            facets={"record": "merged-day", "day": iso},
            detail={
                LABEL_DETAIL: f"PRs merged {iso}",
                "fields": {
                    "day": {"value": iso, "render": "text"},
                    "prs_merged": {"value": counts.get(iso, 0) if known else None,
                                   "render": "count", "unit": "PRs", "baseline": None},
                    "unread": {"value": "; ".join(unread), "render": "text"},
                },
            },
        ))
        day += timedelta(days=1)
    return out


def fetch(
    config: dict[str, Any],
    lister: Lister | None = None,
    pr_lister: Lister | None = None,
    workflow_lister: Lister | None = None,
    now: datetime | None = None,
    urlopen: Callable[..., object] | None = None,
) -> AdapterResult:
    org = config.get("org")
    repos: object = config.get("repos") or []
    incident_label = config.get("incident_label", "incident")
    include_issues = config.get("include_issues", True) is not False
    include_prs = bool(config.get("include_prs"))
    # false: merged PRs only, for a merged-PR feed that must not put every open
    # PR on the decision queue.
    include_open_prs = config.get("include_open_prs", True) is not False
    include_workflow_runs = bool(config.get("include_workflow_runs"))
    source_name = config.get("_name", name)
    # No repository is no reading at all: FAILED, never a window of quiet days.
    if not org or not isinstance(repos, list) or not repos:
        return AdapterResult(
            claim_class=CLAIM_CLASS,
            fetched_at=now_iso(),
            name=source_name,
            status=AdapterStatus.FAILED,
            unavailable=("all",) if not org else ("reason: `repos` must be a non-empty list of repository names",),
        )
    now = now or datetime.now(timezone.utc)
    # The window starts at a UTC midnight: its first day is whole, and the
    # listing URL (which carries it) stays one cache key for the whole day.
    since = (now - timedelta(days=float(config.get("window_days") or DEFAULT_WINDOW_DAYS))
             ).replace(hour=0, minute=0, second=0, microsecond=0)
    notes: list[str] = []
    if lister is None or pr_lister is None:
        rest_issues, rest_prs, notes = rest_listers(
            _token_command(config), str(config.get("api_url") or "https://api.github.com"),
            str(config.get("cache") or "15m"), since.strftime("%Y-%m-%dT%H:%M:%SZ"), urlopen)
        lister = lister or rest_issues
        pr_lister = pr_lister or rest_prs
    workflow_lister = workflow_lister or _gh_workflow_lister

    entities: list[Entity] = []
    unavailable: list[str] = []
    unread: list[str] = []
    merged: list[str] = []
    no_prs: list[str] = []
    reads = 0
    names = [str(r) for r in cast(list[object], repos)]
    for repo in names:
        if include_issues:
            try:
                items = lister(org, repo)
                reads += 1
            except Exception as exc:  # noqa: BLE001 - host unreachable: FAILED with the reason, not empty
                unavailable.append(f"{repo} issues ({_listing_reason(exc)})")
                items = []
            for item in items:
                entities.append(_to_entity(org, repo, item, incident_label))

        # Each optional resource is its own guarded block, NOT a `continue`.
        # A `continue` here reads as "skip PRs" and actually means "skip
        # everything after PRs", so adding a third resource below one silently
        # disables it for every config that did not opt into the second —
        # caught by this adapter's own tests, which enable workflows without
        # enabling PRs.
        if include_prs:
            try:
                prs = pr_lister(org, repo)
                reads += 1
            except Exception as exc:  # noqa: BLE001 - never drops the issue claims already read
                reason = _listing_reason(exc)
                unavailable.append(f"{repo} pull requests ({reason})")
                unread.append(repo)
                entities.append(_unread_prs(org, repo, reason))
                prs = []
            if not prs and repo not in unread:
                no_prs.append(repo)
            for pr in prs:
                if not (pr.get("mergedAt") or include_open_prs):
                    continue
                entity = _pr_to_entity(org, repo, pr)
                if entity is not None:
                    entities.append(entity)
                    if pr.get("mergedAt"):
                        merged.append(str(pr["mergedAt"]))

        if include_workflow_runs:
            try:
                workflows = workflow_lister(org, repo)
                reads += 1
            except Exception as exc:  # noqa: BLE001 - never drops the issue/PR claims already read
                unavailable.append(f"{repo} workflows ({_listing_reason(exc)})")
                workflows = []
            for wf in workflows:
                entity = _workflow_to_entity(repo, wf)
                if entity is not None:
                    entities.append(entity)

    unavailable.extend(notes)
    for note in notes:
        repo = note.split(" ", 1)[0]
        if include_prs and repo not in unread:
            # A listing cut short is not a list of merges: the repo row says so,
            # as a failed read's does.
            entities.append(_unread_prs(org, repo, note.split(" ", 1)[1].strip("()")))
    if include_prs and names and len(no_prs) == len(names):
        # Fail closed on a token that reads issues but sees no pull request
        # at all: every repo with none in the window is not a quiet month, it
        # is an unproven read. One idle repo is ordinary and stays a count.
        unread.extend(no_prs)
        unavailable.append("no pull requests visible in any repo inside the window")
        for repo in no_prs:
            entities.append(_unread_prs(org, repo, "no pull requests visible"))
    else:
        # An idle repo says so on the list (not an exception), so a reader
        # can see which repos showed no PR at all.
        for repo in no_prs:
            entities.append(_unread_prs(org, repo, "no pull requests in the window",
                                        state="none-in-window"))
    if include_prs:
        entities.extend(_merged_days(str(org), merged, since, now,
                                     unread + [n.split(" ", 1)[0] for n in notes]))
    return AdapterResult(
        claim_class=CLAIM_CLASS,
        fetched_at=now_iso(),
        name=source_name,
        status=AdapterStatus.FAILED if unavailable and not reads else AdapterStatus.OK,
        entities=tuple(entities),
        unavailable=tuple(unavailable),
    )


def _to_entity(
    org: str, repo: str, item: dict[str, Any], incident_label: str
) -> Entity:
    labels = {l.get("name", "") for l in item.get("labels", [])}
    number = item.get("number")
    is_incident = incident_label in labels
    kind = Kind.INCIDENT if is_incident else Kind.DECISION
    ref = f"{repo}-I{number}"  # tracker ref, the source-assigned id (§2.1)
    state = _state(item, is_incident)
    return Entity(
        kind=kind,
        id=ref,
        state=state,
        provenance=Provenance(
            source=f"{org}/{repo}",
            as_of=item.get("updatedAt"),
            evidence=item.get("url"),
        ),
        facets={"repo": f"{org}/{repo}"},
        detail={
            "title": item.get("title", ""),
            "tracker_state": item.get("state", ""),
            "labels": sorted(labels),
        },
    )


def _state(item: dict[str, Any], is_incident: bool) -> str:
    """A Decision or an Incident is not a component, so §5.1's second half
    applies and the row carries the tracker's own value.

    An issue is open or closed. It is not HEALTHY, and it is certainly not
    FAILED — mapping it into observability-policy.md §8.3's component
    vocabulary was what forced an open decision to render `UNKNOWN`, the escape
    hatch §8.3 forbids by name. Open decisions belong on the "waiting on Brian"
    half of the landing view (§4.3), not in the transparency-gap count, whose
    objective is zero and which an open backlog would inflate on sight."""
    tracker_state = (item.get("state") or "").strip().lower()
    if not tracker_state:
        return "unreported-by-tracker"
    if is_incident:
        return "open-incident" if tracker_state == "open" else "resolved"
    return tracker_state


def _pr_to_entity(org: str, repo: str, item: dict[str, Any]) -> Entity | None:
    """A merged PR is an Artifact (`org/repo#N`, `nousergon-console#59`'s
    47_Merged_PRs question: which PRs merged, human or agent). An open PR is
    a Decision (`<repo>-PR<N>`, a distinct namespace from `<repo>-I<N>` so an
    issue and a PR sharing a number never collide) — it joins issues on the
    "waiting on Brian" queue. A closed, unmerged PR answers neither question
    and is intentionally dropped here rather than carried as a third,
    unused shape."""
    number = item.get("number")
    tracker_state = (item.get("state") or "").strip().lower()
    merged_at = item.get("mergedAt")

    if merged_at:
        return Entity(
            kind=Kind.ARTIFACT,
            id=f"{org}/{repo}#{number}",
            state="merged",
            provenance=Provenance(
                source=f"{org}/{repo}",
                as_of=str(merged_at),
                evidence=item.get("url"),
            ),
            facets={"repo": f"{org}/{repo}", "record": "merged-pr",
                    "day": str(merged_at)[:10]},
            detail={
                LABEL_DETAIL: f"{repo}#{number}",
                # Declared so a page table renders them (`index/pages.py`).
                "fields": {
                    "merged_at": {"value": str(merged_at), "render": "text"},
                    "repo": {"value": repo, "render": "text"},
                    "title": {"value": str(item.get("title") or ""), "render": "text"},
                    "author": {"value": str(item.get("author") or ""), "render": "text"},
                    "pr": {"value": item.get("url"), "render": "link"},
                },
            },
        )
    if tracker_state == "open":
        labels = {l.get("name", "") for l in item.get("labels", [])}
        return Entity(
            kind=Kind.DECISION,
            id=f"{repo}-PR{number}",
            state="open",
            provenance=Provenance(
                source=f"{org}/{repo}",
                as_of=item.get("updatedAt"),
                evidence=item.get("url"),
            ),
            facets={"repo": f"{org}/{repo}"},
            detail={
                "title": item.get("title", ""),
                "tracker_state": tracker_state,
                "labels": sorted(labels),
                "is_pull_request": True,
            },
        )
    return None  # closed, unmerged — neither declared question names this row


#: Non-alphanumerics collapse to a single dash, exactly as the fleet's own
#: discoverer slugifies. This is the ONE place the two populations have to
#: agree: `nous-ergon-ops/scripts/authority_surface.py::_slugify` derives a
#: registry component's id from (repo, workflow file stem), and if this adapter
#: derived a different id the same workflow would render TWICE — once
#: UNREGISTERED from here and once UNREPORTED from the registry row — which is
#: the defect `alpha-engine-config-I6835` was filed for at the check layer.
_SLUG_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _workflow_slug(repo: str, path: str) -> str:
    stem = str(path).rsplit("/", 1)[-1]
    stem = re.sub(r"\.ya?ml$", "", stem)
    raw = f"{repo}--{stem}".lower()
    return _SLUG_NON_ALNUM.sub("-", raw).strip("-")


#: A workflow run's `conclusion` in the host's vocabulary → §8.3's thirteen.
#: `success` is the only value that may render HEALTHY; everything else is a
#: named non-green rather than a fallback, because a conclusion this adapter
#: has never seen is a fact about the host, not a healthy workflow.
_CONCLUSION_TO_STATE = {
    "success": State.HEALTHY,
    "failure": State.FAILED,
    "timed_out": State.FAILED,
    "startup_failure": State.FAILED,
    "cancelled": State.DEGRADED,
    "action_required": State.DEGRADED,
    "neutral": State.DEGRADED,
    "skipped": State.DEGRADED,
    "stale": State.DEGRADED,
}


def _workflow_to_entity(repo: str, wf: dict[str, Any]) -> Entity | None:
    """One Component per workflow — `alpha-engine-config-I6835`.

    A scheduled workflow is a component by `observability-policy.md` §2.1's own
    test: it runs unattended and can fail with no human present. 55 of the
    fleet's registered components are `github-actions` and none of them emitted
    anything the console could see, because the tracker half of this adapter
    reads issues and PRs and never looked at what the repo RUNS.

    Four states, deliberately distinct (§5.5):

    - never run           → ``NEVER_RAN``. The workflow exists and nothing has
                            ever executed it. For a SCHEDULED workflow that is
                            the most serious finding available here, and it is
                            invisible in any runs-only listing — which is why
                            the lister enumerates workflows first and joins runs
                            onto them, rather than the other way round.
    - disabled at the host → ``DISABLED``, a declared lifecycle that renders as
                            itself rather than as a failure.
    - concluded            → mapped from the conclusion above.

    **A run currently in flight keeps the LAST CONCLUDED state**, with
    ``detail.in_flight`` set. §8.3's thirteen have no in-progress member — a
    known gap, `alpha-engine-config-I6358` — and the two alternatives are both
    worse than this: inventing a thirteenth state breaks the closed vocabulary
    every consumer switches on, and rendering ``UNREPORTED`` discards a real
    last-known result the moment a new run starts, so a healthy nightly job
    would blink to "nothing reported" every night while it ran. The in-flight
    fact is not lost, it is carried where a reader can see it.
    """
    path = wf.get("path")
    if not path:
        return None
    slug = _workflow_slug(repo, str(path))
    if not slug:
        return None
    run = wf.get("last_run") or {}

    in_flight = str(run.get("status")) in ("in_progress", "queued", "requested", "waiting")
    if str(wf.get("state", "")).lower().startswith("disabled"):
        state: State = State.DISABLED
    elif not run:
        state = State.NEVER_RAN
    else:
        conclusion = str(run.get("conclusion") or "").lower()
        # An in-flight run has no conclusion yet, so this resolves to the last
        # CONCLUDED one where the host still reports it, and to DEGRADED where
        # it does not — never to green on an empty string.
        state = _CONCLUSION_TO_STATE.get(conclusion, State.DEGRADED)

    return Entity(
        kind=Kind.COMPONENT,
        id=slug,
        state=state,
        provenance=Provenance(
            source=f"git-host:{repo}:{path}",
            # None when nothing has ever run — a declared absence, never a
            # timestamp invented so the row looks complete (§5.1).
            as_of=run.get("updatedAt"),
            evidence=run.get("url"),
        ),
        detail={
            "workflow": wf.get("name"),
            "path": path,
            "last_conclusion": run.get("conclusion"),
            "last_branch": run.get("headBranch"),
            "in_flight": in_flight,
        },
    )
