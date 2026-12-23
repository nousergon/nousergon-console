"""Your actions — "what is waiting on me to do, and have I done it?"

An ACTION is an open issue carrying a declared label (`actions.labels`, for
example the tracker's operator-gate label) in one declared repository. The
page lists them with one checkbox each. Ticking the box writes the declared
``done_label`` and a one-line comment to the ISSUE, which is where the action
already lives; unticking removes the label. Somebody (in our fleet, Claude)
then checks the work and closes the issue with a note.

**Why this is the console's one write, and why it persists nothing.** The
console is a read-only index (README, `docs/stack-decision.md`): every figure
is a projection of a fact durable somewhere else. A tick is not a figure the
console holds — it is a fact about the issue, so it is written to the issue
and read back from it like every other fact. Nothing about it is kept on the
box: no file, no table, no cache that survives a rebuild. The only thing the
handler keeps is the list it already read, updated in memory so the page that
answers the POST shows the tick before the next rebuild re-reads it.

The write is deliberately narrow, and each bound is checked here rather than
trusted to the caller:

- only an issue that is IN the list just read can be ticked — a number the
  page never showed is refused, so the endpoint cannot label arbitrary issues;
- only the declared ``done_label`` is added or removed, never another;
- the token comes from ``write_token_command`` (a short-lived, one-repository
  credential minted per write), and the console stores none.

**The label is the record; the comment is its note.** A tick is confirmed
when the tracker accepts the label write, and only then. The comment that
says who ticked is posted AFTER it — on the server, off the request thread
(`in_background`), one at a time in the order the ticks were accepted, so a
tick and a quick untick never land their notes out of order. A comment that
still fails after one retry is logged and never un-confirms the label: the
label is already on the issue, and telling the reader "not saved" about a
write that happened is the wrong answer (it was, before 2026-11-05, when the
reader waited on both writes and a page reload for every tick).

**Red-line approvals: a second write, through a second credential.** The
fleet's batcher holds a red-line ``batch/<slug>`` branch until its exact head
SHA is approved, and files one ask per held head carrying the marker
:data:`REDLINE_ASK` reads (alpha-engine-config-I14713). The row shows the
diff link, the red line(s) and the full SHA, and an Approve button. Approving
writes ONE GitHub check run named :data:`APPROVAL_CHECK` on that SHA in that
repository, whose ``output.text`` is the approval record the batcher verifies
(:func:`render_record`). The batcher trusts the record only by the GitHub App
that wrote it, so the write uses ``approval_token_command`` — a credential no
agent holds — never ``write_token_command``. Without it the button is not
drawn and a POST is refused: approving is off until that identity exists. The
bounds are the tick's, plus: the form posts the SHA (and repository, branch
and red lines) the row showed, and anything else than the ask listed now is
refused, so a marker that moved under an open page is never approved by a
click on the old one; the head must still be the asked SHA (a moved
branch is refused, its new head gets its own ask); the repository must be in
the declared org, and the reader must be signed in, since the record names
who approved.

The rendering lives in `render/html.py::actions_page`; the route is
`/actions` (`server/router.py`), served in both representations (§3.8).
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from typing import Any, Callable, Mapping, cast

from ..refusal import refused
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass

_LOG = logging.getLogger(__name__)

SOURCE_NAME = "your-actions"
ACTIONS_QUESTION = "What is waiting on me to do, and which have I already done?"
_ATTR = "_console_actions"
_LABEL = re.compile(r"^[^\s,][^,]{0,49}$")
_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_TIMEOUT_SECONDS = 20
_TOKEN_TIMEOUT_SECONDS = 60
#: The summary shown under an action's title: its body's first paragraph.
SUMMARY_CHARS = 280
#: The host API's page size for one listing read.
MAX_ACTIONS = 100
#: The most pages one label's read follows. A read that still finds a full
#: page after this many says so (`Listing.truncated`) rather than dropping the
#: rest silently (I13239, codex e978e70a0e90aa2c).
MAX_PAGES = 10


class ActionsConfigError(ValueError):
    """An `actions:` block this build cannot honour, named by key."""


#: PR states that mean nothing is left to merge.
_SETTLED = ("merged", "closed")


@dataclass(frozen=True)
class Declaration:
    org: str
    repo: str
    labels: tuple[str, ...]
    done_label: str
    token_command: tuple[str, ...]
    write_token_command: tuple[str, ...] = ()
    #: Mints the token red-line approval records are written with
    #: (`approve`). Empty: approving is off, and the page says so.
    approval_token_command: tuple[str, ...] = ()
    #: Where the red-line row's Approve button posts its tap (Brian
    #: 2026-12-10, alpha-engine-config-I15892): a same-origin path the box's
    #: nginx proxies to the tap-receipt writer, which verifies the Cloudflare
    #: Access assertion itself and stores a receipt the approval writer
    #: sweeps in. The console only draws the button; it holds no credential
    #: and writes nothing. None: no button (a card tap is the approval).
    approval_post: str | None = None
    #: The label a reader adds to say "an agent must look at this again"
    #: (Brian 2026-11-14: ops#2324's CI was red, so not his to merge yet).
    #: None: the page offers no such box.
    agent_label: str | None = None
    title: str = "Your actions"
    done_text: str = "Done — waiting for a check that it deployed and looks good."
    api_url: str = "https://api.github.com"
    #: The repositories whose open pull requests labelled `ASK_LABEL` are listed for the operator.
    pr_repos: tuple[str, ...] = ()

    @property
    def writable(self) -> bool:
        return bool(self.write_token_command)

    @property
    def can_approve(self) -> bool:
        return bool(self.approval_token_command)


#: The label an agent puts on a red-line ask once it has posted Brian a
#: decision card for that exact head; without it (and without a console
#: Approve button) the row is the agents', not his.
CARDED_LABEL = "redline-carded"
#: The check-run name every approval record carries (the batcher's
#: ``redline_approval.APPROVAL_CHECK``; the two must match).
APPROVAL_CHECK = "redline-approval"
_SHA40 = re.compile(r"^[0-9a-f]{40}$")
#: The batcher's ask marker (``redline_asks.MARKER_RE``):
#: ``<!-- redline-approval-ask: <org>/<repo>:batch/<slug>@<sha40> lines=1,3 -->``.
REDLINE_ASK = re.compile(
    r"<!-- redline-approval-ask: (?P<repo>[\w.-]+/[\w.-]+):(?P<branch>batch/[\w./-]+)@(?P<sha>[0-9a-f]{40})"
    r" lines=(?P<lines>[1-5](?:,[1-5])*) -->")


@dataclass(frozen=True)
class RedlineAsk:
    """A red-line branch held by the batcher until this exact head is approved."""

    repo: str  # owner/name
    branch: str
    sha: str
    red_lines: tuple[int, ...]

    @property
    def diff_url(self) -> str:
        return f"https://github.com/{self.repo}/compare/main...{self.sha}"


def redline_ask(body: str | None) -> RedlineAsk | None:
    """The approval ask an issue body carries, or None."""
    m = REDLINE_ASK.search(body or "")
    if not m:
        return None
    return RedlineAsk(m.group("repo"), m.group("branch"), m.group("sha"),
                      tuple(sorted({int(n) for n in m.group("lines").split(",")})))


@dataclass(frozen=True)
class Action:
    number: int
    ref: str
    title: str
    url: str
    labels: tuple[str, ...]
    done: bool
    summary: str
    created_at: str | None
    updated_at: str | None
    #: When it is due (``YYYY-MM-DD``) and where that date came from, or None.
    due: str | None = None
    due_source: str | None = None
    #: Any bound on WHEN it may happen ("after the 16:30 ET close"), or None.
    when: str | None = None
    #: A start date declared on a When line (``YYYY-MM-DD``), or None.
    not_before: str | None = None
    #: The PR this action is about (merge it), when the issue names one.
    pr_url: str | None = None
    pr_ref: str | None = None
    #: The one command to run, when the issue carries one.
    command: str | None = None
    #: The linked PR's state as the tracker reports it: ``open``, ``merged``
    #: or ``closed``; None when there is no PR or it could not be read.
    pr_state: str | None = None
    #: The issue itself is closed (the archive), and when.
    closed: bool = False
    closed_at: str | None = None
    #: The ask IS merging its PR (a merge-ask issue), so the PR merging or
    #: closing ends it. Any other PR an issue names is context: its ask (a
    #: command, a decision) is still owed after that PR merges.
    merge_ask: bool = False
    #: Every PR the issue links, in order, as (url, "repo#N", state-or-None).
    prs: tuple[tuple[str, str, str | None], ...] = ()
    #: Every command the issue gives to run, in order (`commands`).
    commands: tuple[str, ...] = ()
    #: The prose line before each command (where and why it runs), parallel to `commands`.
    command_labels: tuple[str, ...] = ()
    #: The ruling asked for, when the issue offers lettered options instead of
    #: a command (`options`): ``(letter, text)`` in order, and the letter its
    #: filer recommends, or None.
    options: tuple[tuple[str, str], ...] = ()
    recommended: str | None = None
    #: Everything the reader needs to decide, in 2-4 sentences (`brief`), and
    #: whether the filer wrote it as a ``**Brief:**`` (else it is the Ask or
    #: the first paragraph, which may not be enough on its own).
    brief: str = ""
    brief_declared: bool = False
    #: Why the recommended option, from the Recommendation line.
    rec_reason: str = ""
    #: Where to read more, as (url, label): the ``**Links:**`` paragraph.
    links: tuple[tuple[str, str], ...] = ()
    #: The reader flagged it back to the agents (the declared agent label):
    #: off the to-do list until an agent fixes it and removes the label.
    agent: bool = False
    #: Why the ask's ``# Run:`` lines cannot be pasted as they stand (`sign_in_gap`):
    #: one starts an AWS command under a profile no earlier line signed in to.
    #: Empty when they can. A row with a gap is not the reader's step.
    sign_in_gap: str = ""
    #: The option the reader picked on the console, as (letter, text), read
    #: back from the ruling comment (Brian 2026-11-15: a decision he had
    #: already ruled on was reported to him as still waiting).
    ruling: tuple[str, str] | None = None

    #: The red-line head this ask wants approved (`redline_ask`), or None.
    approval: RedlineAsk | None = None

    what: str = ""
    #: The one question a decision asks, as the filer wrote it on its
    #: ``**Ask:**`` line (`ask`); empty when there is none.
    ask: str = ""

    @property
    def plain_faults(self) -> tuple[str, ...]:
        """Why a decision is not yet readable on the page (Brian 2026-11-30:
        "i can't read the decisions ... these should be rephrased more
        clearly"). Empty when it is: a short plain Ask, short plain options,
        and a recommendation. A decision with faults is shown apart, as
        agent work, until it is rewritten (`plain_faults_of`)."""
        return plain_faults_of(self.ask, self.options, self.recommended)

    @property
    def project(self) -> str:
        """The group heading: `area:back-office` reads "Back office"."""
        name = next((label[5:].replace("-", " ").strip() for label in self.labels
                     if label.startswith("area:") and label[5:].strip()), "")
        return name[:1].upper() + name[1:] if name else "Other"

    @property
    def has_step(self) -> bool:
        """The reader can act on it from the page: a PR to merge, a command to
        run, or options to pick (Brian 2026-11-11: a row with none of these
        gave him nothing to do)."""
        return bool(self.commands or self.options or self.prs_to_merge or self.approval
                    or (self.pr_url and self.pr_state not in _SETTLED)
                    # Brian 2026-12-01: every ask for him is on this page. A plain
                    # ``**Ask:**`` line on a gate:operator issue is the step only
                    # when it links what to act on (a PR, issue or page). Brian
                    # 2026-12-02: rows with no PR link or command were "useless
                    # to me!", so an Ask with no link waits with the agents.
                    or ("gate:operator" in self.labels and ask_links(self.ask)))

    @property
    def prs_to_merge(self) -> tuple[tuple[str, str, str | None], ...]:
        """The PRs this ask needs merged: a merge ask's own PR, and any other
        PR it names that is not known to have merged or closed. A merged PR
        named for context is not a step (Brian 2026-11-12: rows whose only
        PRs were merged showed as steps with nothing to do)."""
        return tuple(p for i, p in enumerate(self.prs)
                     if (self.merge_ask and i == 0) or p[2] not in _SETTLED)

    @property
    def actionable(self) -> bool:
        """Waiting on the reader: open, not ticked, and not about a PR that
        has already merged or closed (Brian 2026-11-05: "actionable only")."""
        return not (self.done or self.closed or self.agent
                    or (self.merge_ask and self.pr_state in ("merged", "closed")))

    def upcoming_on(self, today: str) -> bool:
        """Whether this open ask has a future start date in UTC."""
        return (self.actionable and not self.options
                and self.not_before is not None and self.not_before > today)


@dataclass
class Listing:
    """What the last build read. ``actions`` is replaced (never mutated in
    place) by `mark`, so a request rendering it sees one coherent list."""

    declaration: Declaration
    actions: tuple[Action, ...] = ()
    read_at: str | None = None
    #: When the tracker read behind this list began (`time.monotonic`): a
    #: tick accepted after it is not in the list yet (`listing`).
    read_started: float = 0.0
    error: str | None = None
    #: Recently closed actions, newest first: the done archive. A failed read
    #: of it says so (``archive_error``) and never fails the open list.
    archive: tuple[Action, ...] = ()
    archive_error: str | None = None
    #: True when some label had more open issues than `MAX_PAGES` pages hold.
    truncated: bool = False
    #: The open pull requests labelled `ASK_LABEL` in the declared repositories, ready ones
    #: first, each with what it still waits on (empty when ready). A failed read is
    #: ``waiting_error``, never an empty list.
    waiting: tuple[Mapping[str, object], ...] = ()
    waiting_errors: tuple[str, ...] = ()
    waiting_error: str | None = None

    @property
    def today(self) -> str:
        return datetime.now(timezone.utc).date().isoformat()

    @property
    def todo(self) -> tuple[Action, ...]:
        today = self.today
        return tuple(a for a in self.actions if a.actionable and not a.upcoming_on(today))

    @property
    def upcoming(self) -> tuple[Action, ...]:
        today = self.today
        return tuple(sorted((a for a in self.actions if a.upcoming_on(today)),
                            key=lambda a: a.not_before or ""))

    @property
    def decisions(self) -> tuple[Action, ...]:
        """To do and asking for a ruling: pick one of its lettered options
        (Brian 2026-11-11: decision cards first, then commands and PRs)."""
        return tuple(a for a in self.todo if a.options and not a.plain_faults)

    @property
    def decision_groups(self) -> tuple[tuple[str, tuple[Action, ...]], ...]:
        """First-occurrence project order, retaining row priority; Other last."""
        groups: dict[str, list[Action]] = {}
        for action in self.decisions:
            groups.setdefault(action.project, []).append(action)
        names = [name for name in groups if name != "Other"]
        if "Other" in groups:
            names.append("Other")
        return tuple((name, tuple(groups[name])) for name in names)

    def _his(self, a: Action) -> bool:
        """The reader can act on it here. A red-line approval is his only when
        it has a working way to approve: this console's Approve button
        (``approval_token_command`` or ``approval_post``), or a decision card
        an agent posted for that exact head, which the agent marks with
        :data:`CARDED_LABEL` (Brian 2026-12-11 02:05Z: rows he could not act
        on were "still ... not actionable"). Until then it waits with the
        agents, who owe the card."""
        if not a.has_step or a.sign_in_gap:
            return False
        approval_only = a.approval is not None and not (
            a.commands or a.options or a.prs_to_merge or (a.pr_url and a.pr_state not in _SETTLED))
        if approval_only:
            decl = self.declaration
            return decl.can_approve or bool(decl.approval_post) or CARDED_LABEL in a.labels
        return True

    @property
    def steps(self) -> tuple[Action, ...]:
        """To do with a command to run or a PR to merge, and no ruling."""
        fixing = {a.number for a in self.needs_fixing}
        return tuple(a for a in self.todo
                     if self._his(a) and not a.options and a.number not in fixing)

    @property
    def needs_fixing(self) -> tuple[Action, ...]:
        """Unresolved decision gates with no choices, visible for repair."""
        return tuple(a for a in self.todo
                     if ("gate:decision" in a.labels or a.options)
                     and (not a.options or a.plain_faults)
                     and "needs-agent" not in a.labels and "operator-done" not in a.labels)

    @property
    def not_ready(self) -> tuple[Action, ...]:
        """Open but giving the reader nothing to do: no command, PR or
        options. Off the to-do list (Brian 2026-11-11), listed apart so it
        never falls off the map while agents work it to a concrete step."""
        fixing = {a.number for a in self.needs_fixing}
        return (tuple(a for a in self.todo if not self._his(a) and a.number not in fixing)
                + self.flagged)

    @property
    def flagged(self) -> tuple[Action, ...]:
        """Open, not done, and sent back to the agents by the reader."""
        return tuple(a for a in self.actions if a.agent and not a.done and not a.closed)

    @property
    def done(self) -> tuple[Action, ...]:
        """Everything not actionable: ticked or PR merged/closed (still open
        issues, waiting for a check), then the closed archive."""
        flagged = {a.number for a in self.flagged}
        return (tuple(a for a in self.actions
                      if not a.actionable and a.number not in flagged) + self.archive)


# ------------------------------------------------------------------ parse ---

def _command(raw: Any, key: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = raw.split()
    if not isinstance(raw, list) or not all(isinstance(a, (str, int)) for a in raw):
        raise refused(ActionsConfigError, f"actions.{key}", "must be a list of strings")
    argv = tuple(str(a) for a in raw)
    if not argv or not all(a.strip() for a in argv):
        # Declared but blank: refused here, never read as "no command", so a
        # deployment cannot turn the writer off by an empty value.
        raise refused(ActionsConfigError, f"actions.{key}", "is declared but names no command")
    return argv


def parse(raw: Any) -> Declaration | None:
    """The `actions:` block, or None when there is none. Raises
    `ActionsConfigError` naming the key for anything it cannot honour."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ActionsConfigError("actions: must be a mapping")
    known = {"org", "repo", "labels", "done_label", "agent_label", "token_command",
             "write_token_command", "approval_token_command", "approval_post", "title", "done_text",
             "api_url", "pr_repos"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise refused(ActionsConfigError, f"actions.{{{', '.join(cast('list[str]', unknown))}}}", "unknown key(s)")
    org, repo = raw.get("org"), raw.get("repo")
    for key, value in (("org", org), ("repo", repo)):
        if not isinstance(value, str) or not _NAME.match(value):
            raise refused(ActionsConfigError, f"actions.{key}", "must be a plain name")
    labels = raw.get("labels")
    if isinstance(labels, str):
        labels = [labels]
    if (not isinstance(labels, list) or not labels
            or not all(isinstance(lab, str) and _LABEL.match(lab) for lab in labels)):
        raise ActionsConfigError("actions.labels must be a non-empty list of label names")
    done_label = raw.get("done_label")
    if not isinstance(done_label, str) or not _LABEL.match(done_label):
        raise ActionsConfigError("actions.done_label must be a label name")
    if done_label in labels:
        raise ActionsConfigError("actions.done_label must differ from every listed label")
    agent_label = cast("Mapping[str, object]", raw).get("agent_label")
    if agent_label is not None:
        if not isinstance(agent_label, str) or not _LABEL.match(agent_label):
            raise ActionsConfigError("actions.agent_label must be a label name")
        if agent_label in labels or agent_label == done_label:
            raise ActionsConfigError(
                "actions.agent_label must differ from done_label and every listed label")
    token_command = _command(raw.get("token_command"), "token_command")
    if not token_command:
        raise ActionsConfigError("actions.token_command is required")
    out = Declaration(
        org=org, repo=repo, labels=tuple(labels), done_label=done_label,
        agent_label=agent_label, token_command=token_command,
        write_token_command=_command(raw.get("write_token_command"), "write_token_command"),
        approval_token_command=_command(cast("Mapping[str, object]", raw).get("approval_token_command"),
                                        "approval_token_command"),
    )
    if "approval_post" in raw:
        from .pages import PagesConfigError, write_path  # noqa: PLC0415 — one rule for a same-origin writer path

        try:
            out = replace(out, approval_post=write_path(
                cast("Mapping[str, object]", raw).get("approval_post"), "actions.approval_post"))
        except PagesConfigError as exc:
            raise ActionsConfigError(str(exc).replace("`act.post`", "`approval_post`")) from None
    if out.approval_token_command and out.approval_token_command in (
            out.token_command, out.write_token_command):
        # The record is trusted by the identity that wrote it; the approval
        # credential must be one the tracker tokens are not.
        raise ActionsConfigError(
            "actions.approval_token_command must differ from token_command and write_token_command")
    pr_repos = cast("Mapping[str, object]", raw).get("pr_repos")
    if pr_repos is not None:
        if (not isinstance(pr_repos, list)
                or not all(isinstance(r, str) and _NAME.match(r) for r in cast("list[object]", pr_repos))):
            raise ActionsConfigError("actions.pr_repos must be a list of plain repository names")
        out = replace(out, pr_repos=tuple(cast("list[str]", pr_repos)))
    for key in ("title", "done_text", "api_url"):
        if key in raw:
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise refused(ActionsConfigError, f"actions.{key}", "must be text")
            out = replace(out, **{key: raw[key].strip()})
    return out


# ------------------------------------------------------------------- host ---

#: (method, url, token, body-or-None) -> parsed JSON. Injectable for tests.
Request = Callable[[str, str, str, Any], Any]


def _http(method: str, url: str, token: str, body: Any) -> Any:
    from ..render.json import dumps  # the one wire encoder (test_wire_encoder)

    data = None if body is None else dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "nousergon-console",
        **({"Content-Type": "application/json"} if data is not None else {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_SECONDS) as resp:
            text = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.reason}") from None
    return json.loads(text) if text.strip() else None


def _mint(command: tuple[str, ...], decl: Declaration, repo: str | None = None) -> str:
    """The first stdout line of the configured token command. Its stdout is a
    credential, so a failure is described from stderr and the exit code only."""
    argv = [a.replace("{org}", decl.org).replace("{repo}", repo or decl.repo) for a in command]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, check=True,
                             timeout=_TOKEN_TIMEOUT_SECONDS)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip().splitlines()[:1]
        raise RuntimeError(f"token command exit {exc.returncode}"
                           + (f": {detail[0][:200]}" if detail else "")) from None
    except Exception as exc:  # noqa: BLE001 - becomes the reason
        raise RuntimeError(f"token command failed: {type(exc).__name__}") from None
    token = next((ln.strip() for ln in out.stdout.splitlines() if ln.strip()), "")
    if not token:
        raise RuntimeError("token command printed no token")
    return token


_MD_NOISE = re.compile(r"[*_`>#]+")


def summary(body: str | None) -> str:
    """The body's first prose paragraph, plain, cut at a word boundary."""
    for para in re.split(r"\n\s*\n", str(body or "")):
        text = para.strip()
        if not text or text.startswith(("#", "|", "<!--", "```", "---")):
            continue
        text = " ".join(_MD_NOISE.sub("", text).split())
        if len(text) > SUMMARY_CHARS:
            text = text[:SUMMARY_CHARS].rsplit(" ", 1)[0] + "…"
        return text
    return ""


#: Match issue field syntax here; date.fromisoformat validates the calendar date.
_DATE_LINE = re.compile(
    r"^[ \t]*(?:[*_-][ \t]*)*(?P<kind>due|deadline|merge by|default|re-?exam)"
    r"[ \t]*[*_]*[ \t]*:[ \t]*(?P<value>[^\r\n]*)",
    re.IGNORECASE | re.MULTILINE,
)
_DEFAULT_AFTER = re.compile(r"\bafter[ \t]+", re.IGNORECASE)
_DATE_SOURCES = {
    "due": "due", "deadline": "due", "merge by": "due",
    "default": "default applies", "re-exam": "re-exam", "reexam": "re-exam",
}
_WHEN_LINE = re.compile(
    r"^[ \t]*(?:[*_-][ \t]*)*(?P<kind>when|window|merge window|timing)[ \t]*[*_]*[ \t]*:"
    r"[ \t]*[*_]*[ \t]*(?P<text>[^\r\n]+)",
    re.IGNORECASE | re.MULTILINE,
)
WHEN_CHARS = 120
#: Emphasis only. A timing bound is copied, not summarised: `>` and `#` are
#: its content ("> 16:30 ET", "after PR #12") (I13239, codex 942684eb6a5de678).
_WHEN_NOISE = re.compile(r"[*_`]+")


def declared_date(body: str, milestone: object = None) -> tuple[str | None, str | None]:
    """First valid date in body order, then the milestone date if present."""
    for match in _DATE_LINE.finditer(body):
        kind = match["kind"].lower()
        value = match["value"]
        candidates = _DEFAULT_AFTER.split(value)[1:] if kind == "default" else [value]
        for candidate in candidates:
            stamp = _iso_day(candidate.lstrip(" \t*_`"))
            if stamp is not None:
                return stamp, _DATE_SOURCES[kind]
    if isinstance(milestone, Mapping):
        stamp = _iso_day(str(cast(Mapping[str, object], milestone).get("due_on", "")))
        if stamp is not None:
            return stamp, "milestone"
    return None, None


def _iso_day(value: str) -> str | None:
    """Read a YYYY-MM-DD prefix, including on a tracker timestamp."""
    stamp = value[:10]
    try:
        parsed = date.fromisoformat(stamp)
    except ValueError:
        return None
    return stamp if parsed.isoformat() == stamp and not value[10:11].isdigit() else None


def timing(body: str | None, milestone: object = None) -> tuple[str | None, str | None, str | None, str | None]:
    """Return the deadline, its source, prose timing, and the not-before date."""
    text = body or ""
    due, source = declared_date(text, milestone)
    when = None
    not_before = None
    for match in _WHEN_LINE.finditer(text):
        if when is None:
            when = " ".join(_WHEN_NOISE.sub("", match["text"]).split()) or None
            if when and len(when) > WHEN_CHARS:
                # Cut visibly: a bound silently shortened reads as the whole bound.
                when = when[:WHEN_CHARS].rsplit(" ", 1)[0] + "…"
        if match["kind"].lower() == "when":
            not_before = _iso_day(match["text"].lstrip(" \t*_`"))
            if not_before is not None:
                break
    return due, source, when, not_before


def due_class(due: str | None, today: date) -> str | None:
    if due is None:
        return None
    days = (date.fromisoformat(due) - today).days
    return "overdue" if days < 0 else "today" if days == 0 else "soon" if days <= 3 else "later"


def option_card(letter: str, text: str) -> tuple[str, str]:
    """Presentation only: preserve the original option text for ruling writes."""
    plain = text.replace("**", "").replace("`", "")
    for tag in ("My pick", "Best-in-class", "System-optimized", "Other"):
        if plain.startswith(tag + ":"):
            return tag, plain[len(tag) + 1:].strip()
    return letter, plain


_PR_URL = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)")
# `\r?\n`: an issue body edited in a browser arrives with CRLF line endings
# (I13239, codex ee3c591006774d77).
_FENCE = re.compile(r"```[\w-]*\r?\n(.+?)\r?\n```", re.DOTALL)
_CODE_LINE = re.compile(r"^\s*`([^`\n]{4,})`\s*$", re.MULTILINE)


def pull_request(body: str | None) -> tuple[str | None, str | None]:
    """(url, "repo#N") of the first PR the body links, or (None, None).
    Brian 2026-11-04: the page shows PRs and commands, not the issues behind them."""
    m = _PR_URL.search(str(body or ""))
    if not m:
        return None, None
    return m.group(0), f"{m.group(2)}#{m.group(3)}"


#: Which sign-in a profile's browser prompt wants (Brian 2026-10-27: say which login).
LOGIN_LABELS = {"ne-admin": "PROD login (user cipher813)"}

_PROFILE = re.compile(r"--profile[ =]([\w.-]+)")
#: AWS run under a named profile from the environment: ``AWS_PROFILE=P cmd``
#: (or ``export AWS_PROFILE=P``) at the start of a command.
_PROFILE_ENV = re.compile(r"(?:^|[\s;&|({])(?:export\s+)?AWS_PROFILE=(?P<p>[\w.-]+)")


def _profiles(cmd: str) -> tuple[str, ...]:
    """Each AWS profile a command runs under, in order, once each."""
    found = sorted([(m.start(), m.group(1)) for m in _PROFILE.finditer(cmd)]
                   + [(m.start("p"), m.group("p")) for m in _PROFILE_ENV.finditer(cmd)])
    return tuple(dict.fromkeys(p for _, p in found))


def complete(cmd: str) -> str:
    """The command as Brian pastes it, from a fresh terminal (Brian 2026-11-06: "all
    commands … should include all commands, including the login commands and the
    directory navigation commands"). Each AWS profile it uses is signed in first,
    only when its session has expired; a command that never changes directory starts
    from home. A command that already does either is left as written."""
    cmd = cmd.strip()
    pre: list[str] = []
    if not re.search(r"(^|&&|;|\n)\s*cd\s", cmd) and not re.search(r"(^|&&|;|\n|\|)\s*git\s", cmd):
        pre.append("cd ~")
    for prof in _profiles(cmd):
        if not re.search(rf"aws\s+sso\s+login\b[^\n&;]*--profile[ =]{re.escape(prof)}\b", cmd):
            pre.append(f"(aws sts get-caller-identity --profile {prof} >/dev/null 2>&1 "
                       f"|| aws sso login --profile {prof})")
    if not pre:
        return cmd
    if "\n" in cmd:
        return "\n".join(pre) + "\n" + cmd
    return " && ".join([*pre, cmd])


def logins(cmd: str) -> tuple[str, ...]:
    """Which sign-ins a command may open in the browser, named for Brian."""
    return tuple(LOGIN_LABELS.get(p, f"AWS login for profile {p}")
                 for p in _profiles(cmd))


#: A ``# Run:`` line: one shell line of an ask, pasted in order (aec#15227).
_RUN_LINE = re.compile(r"^[ \t]*#+[ \t]*Run:[ \t]*(?P<cmd>\S[^\n]*?)[ \t]*\r?$", re.MULTILINE)
#: A sign-in to profile P: ``aws sso login --profile P``, or the kit run line's
#: form that signs in only when the session has expired
#: (``aws sts get-caller-identity --profile P ... || ... aws sso login --profile P``,
#: nous-ergon-ops ``scripts/operator/build_wrapper.py::run_line``, and `complete`).
_SSO_LOGIN = re.compile(r"\baws\s+sso\s+login\b[^\n;&|}]*?--profile[ =](?P<p>[\w.-]+)")
_KIT_LOGIN = re.compile(
    r"\baws\s+sts\s+get-caller-identity\b[^\n;&|]*?--profile[ =](?P<p>[\w.-]+)"
    r"[^\n]*?\|\|[^\n]*?\baws\s+sso\s+login\b[^\n;&|}]*?--profile[ =](?P=p)\b")


def run_lines(body: str | None) -> tuple[str, ...]:
    """Every ``# Run:`` line of the body, in order, as written (inline-code
    ticks around the whole command dropped)."""
    out: list[str] = []
    for m in _RUN_LINE.finditer(str(body or "")):
        cmd = m.group("cmd")
        if len(cmd) > 2 and cmd.startswith("`") and cmd.endswith("`"):
            cmd = cmd.strip("`").strip()
        out.append(cmd)
    return tuple(out)


def sign_in_gap(lines: tuple[str, ...]) -> str:
    """Why these ``# Run:`` lines, pasted in order, fail on an expired AWS
    session; empty when they do not. A line that runs AWS under a named
    profile (``--profile P`` or ``AWS_PROFILE=P``) needs an earlier sign-in to
    that profile, on an earlier line or earlier on its own line (Brian
    2026-12-02, aec#15227: the first AWS line failed "The SSO session
    associated with this profile has expired" — "the command should be
    exactly what I need to run!!!")."""
    signed: set[str] = set()
    for line in lines:
        events: list[tuple[int, bool, str]] = []
        text = line
        for rx in (_KIT_LOGIN, _SSO_LOGIN):
            events += [(m.start(), True, m.group("p")) for m in rx.finditer(text)]
            text = rx.sub(lambda m: " " * len(m.group(0)), text)
        events += [(m.start(), False, m.group(1)) for m in _PROFILE.finditer(text)]
        events += [(m.start("p"), False, m.group("p")) for m in _PROFILE_ENV.finditer(text)]
        for _, signs_in, prof in sorted(events):
            if signs_in:
                signed.add(prof)
            elif prof not in signed:
                return f"starts an AWS command without `aws sso login --profile {prof}` first"
    return ""


def command(body: str | None) -> str | None:
    """The first fenced block, else the first line that is wholly `inline code`."""
    text = str(body or "")
    m = _FENCE.search(text) or _CODE_LINE.search(text)
    return m.group(1).strip() if m else None


#: The most PRs one row lists.
MAX_PRS = 6

#: A line that starts a shell command. A fenced block is a command only when
#: every line of it is one (or continues one): an issue also fences evidence
#: (`LastModified ...`, JSON, logs), which must never be offered to paste.
_CMD_START = re.compile(
    r"^(?:[A-Z_][A-Z0-9_]*=\S*\s+)*(?:sudo\s+)?(?:env|aws|gcloud|gsutil|gh|git|bash|sh|zsh|cd|cp|mv|"
    r"open|launchctl|python3?|pip3?|curl|tofu|terraform|kubectl|docker|make|npm|npx|"
    r"ssh|scp|export|source|\.|chmod|mkdir|ls|cat|echo|jq|brew|uv|claude|codex)\b")


def _is_command_block(block: str) -> bool:
    lines = [ln.rstrip() for ln in block.strip().splitlines() if ln.strip()
             and not ln.lstrip().startswith("#")]
    if not lines:
        return False
    cont = False
    for ln in lines:
        if not cont and not _CMD_START.match(ln.strip()):
            return False
        cont = ln.endswith(("\\", "&&", "|", "||"))
    return True


def commands(body: str | None) -> tuple[str, ...]:
    """Every command block in the body, in order: fenced blocks that are wholly
    commands, and lines that are wholly `inline code` naming one."""
    return tuple(cmd for _, cmd in command_steps(body))


_LABEL_MAX = 240


def _label(gap: str) -> str:
    """The last line of prose before a command: where and why it runs (Brian
    2026-11-06: a box command must say it runs on the box)."""
    lines = [ln.strip() for ln in gap.splitlines() if ln.strip()]
    if not lines:
        return ""
    ln = re.sub(r"[*_`]", "", lines[-1]).strip()
    return ln if len(ln) <= _LABEL_MAX else ln[:_LABEL_MAX - 1].rstrip() + "…"


def command_steps(body: str | None) -> tuple[tuple[str, str], ...]:
    """``(label, command)`` for every command block, the label being the line of
    prose just before it (empty when the command follows another directly)."""
    text = str(body or "")
    found: list[tuple[int, str]] = []
    for m in _FENCE.finditer(text):
        if _is_command_block(m.group(1)):
            found.append((m.start(), m.group(1).strip()))
    fenced = [(m.start(), m.end()) for m in _FENCE.finditer(text)]
    for m in _CODE_LINE.finditer(text):
        inside = any(a <= m.start() < b for a, b in fenced)
        if not inside and _is_command_block(m.group(1)):
            found.append((m.start(), m.group(1).strip()))
    ends = {m.start(): m.end() for m in _FENCE.finditer(text)}
    ends.update({m.start(): m.end() for m in _CODE_LINE.finditer(text)})
    # A ``# Run:`` line is the filers' own command form (`run_lines`). A fence
    # of only such lines reads as comments to `_is_command_block`, so a body
    # carrying its commands this way showed none and its row offered nothing
    # to run. Each one that names a command is a step, unless the same command
    # is already shown from a fence or a code line.
    shown = {cmd for _, cmd in found}
    taken = [(m.start(), m.end()) for m in _FENCE.finditer(text) if _is_command_block(m.group(1))]
    for m in _RUN_LINE.finditer(text):
        if any(a <= m.start() < b for a, b in taken):
            continue  # already part of a fenced command shown whole
        cmd = m.group("cmd")
        if len(cmd) > 2 and cmd.startswith("`") and cmd.endswith("`"):
            cmd = cmd.strip("`").strip()
        if cmd not in shown and _is_command_block(cmd):
            found.append((m.start(), cmd))
            ends[m.start()] = m.end()
    out: list[tuple[str, str]] = []
    prev_end = 0
    for start, cmd in sorted(found):
        label = _label(text[prev_end:start])
        prev_end = ends.get(start, start)
        # Only an IMMEDIATE repeat is a duplicate quote. The same command again
        # after a different step is a step of its own, and dropping it changes
        # the procedure "Run, in order" presents (I13239, codex 88ec14d066fdbf57).
        if not out or out[-1][1] != cmd:
            out.append((label, cmd))
    return tuple(out)


def pull_requests(body: str | None) -> tuple[tuple[str, str], ...]:
    """Every distinct PR the body links, in order, as (url, "repo#N")."""
    out: list[tuple[str, str]] = []
    for m in _PR_URL.finditer(str(body or "")):
        pr = (m.group(0), f"{m.group(2)}#{m.group(3)}")
        if pr not in out:
            out.append(pr)
    return tuple(out[:MAX_PRS])


_OPTIONS_HEAD = re.compile(r"^\s*\*\*Options:?\*\*:?\s*(?P<rest>.*)$", re.MULTILINE)
#: A Markdown heading form (``## Options``) that filers also write, its options
#: as bullets such as ``- **A.** text`` (alpha-engine-config-I14536, -I14318
#: sat in "Decisions that need fixing" with no buttons until this was read).
_OPTIONS_HEADING = re.compile(r"^\s*#{1,6}\s*Options:?\s*$", re.MULTILINE)
#: The form the fleet's filers are told to write. Tried first and alone, so a
#: body that parsed before a looser form was accepted parses exactly as it did.
_OPTION_STRICT = re.compile(r"(?:^|\s)(?P<l>[A-H])\)\s+")
#: The forms people actually type: a) (A) (a) A. a.  Used only when the strict
#: form finds no A, B, C... run, because a stray "a." in prose matches it.
_OPTION = re.compile(r"(?:^|\s)(?P<paren>\()?(?P<l>[A-Ha-h])(?(paren)\)|[).])\s+")


def _option_marks(para: str) -> list[re.Match[str]]:
    """The option markers of a paragraph: A, B, C... in order, at least two,
    else none."""
    for pattern in (_OPTION_STRICT, _OPTION):
        marks = list(pattern.finditer(para))
        letters = [mk.group("l").upper() for mk in marks]
        if len(marks) >= 2 and letters == [chr(ord("A") + i) for i in range(len(marks))]:
            return marks
    return []
_RECOMMEND = re.compile(r"^\s*\*\*Recommendation:?\*\*:?\s*\(?(?P<l>[A-Ha-h])\b", re.MULTILINE)
_REC_TAIL = re.compile(r"\s*(?:[—–-]+\s*recommended\.?|\((?:recommended|default)\))\s*\.?$",
                       re.IGNORECASE)
#: An option's text as shown on a button.
OPTION_CHARS = 200


def _options_paragraph(body: str, m: re.Match[str]) -> str:
    """The Options header's own line plus every following line up to a blank
    line or the next bold heading (options may sit on one line or as bullets)."""
    if m.re is _OPTIONS_HEADING:
        # Heading form: blank lines may follow the heading; the block ends at
        # the first blank line after an option, or the next heading. Bold
        # markers are dropped so ``**A.**`` reads as an ``A.`` marker.
        para = ""
        for line in body[m.end():].splitlines():
            if not line.strip():
                if para:
                    break
                continue
            if line.lstrip().startswith("#"):
                break
            para += " " + line.strip().replace("**", "")
        return para.strip()
    para = m.group("rest")
    # splitlines()[0] is the rest of the header's own line, already in `para`.
    for line in body[m.end():].splitlines()[1:]:
        if not line.strip() or line.lstrip().startswith("**"):
            break
        para += " " + line.strip()
    return para


def _options_head(body: str) -> re.Match[str] | None:
    """The bold ``**Options:**`` label, else a ``## Options`` heading."""
    return _OPTIONS_HEAD.search(body) or _OPTIONS_HEADING.search(body)


def options(body: str | None) -> tuple[tuple[str, str], ...]:
    """The lettered choices of an issue that asks for a ruling: the
    ``**Options:** A) ... B) ...`` paragraph the fleet's filers write. Empty
    when there is none, or fewer than two, or the letters are not A, B, C...
    in order (a stray "A)" in prose is not a choice)."""
    m = _options_head(body or "")
    if not m:
        return ()
    para = _options_paragraph(body or "", m)
    marks = _option_marks(para)
    if not marks:
        return ()
    out: list[tuple[str, str]] = []
    for i, mk in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(para)
        text = " ".join(para[mk.end():end].split()).rstrip(" -")
        text = _REC_TAIL.sub("", text).rstrip(" .")
        if len(text) > OPTION_CHARS:
            text = text[:OPTION_CHARS - 1].rstrip() + "…"
        out.append((mk.group("l").upper(), text))
    return tuple(out)


def recommended(body: str | None) -> str | None:
    """The option letter the filer recommends: ``**Recommendation:** A``, else
    the one option marked "— recommended" or "(recommended)"."""
    m = _RECOMMEND.search(body or "")
    if m:
        return m.group("l").upper()
    m = _options_head(body or "")
    if not m:
        return None
    para = _options_paragraph(body or "", m)
    marks = _option_marks(para) or list(_OPTION_STRICT.finditer(para))
    hits = [mk.group("l").upper() for i, mk in enumerate(marks)
            if _REC_TAIL.search(" ".join(para[mk.end():(marks[i + 1].start() if i + 1 < len(marks)
                                                      else len(para))].split()).rstrip(" -"))]
    return hits[0] if len(hits) == 1 else None


#: The most a decision's Ask and each option may run and still read at a
#: glance on a card (Brian 2026-11-30). Longer text is context, which belongs
#: in the issue body, not on a button.
ASK_CHARS = 200
PLAIN_OPTION_CHARS = 160
#: Code on a card: a backtick, a snake_case name or a dotted call. A reader
#: deciding from the page should never need to know what one means.
_CODE_NAME = re.compile(r"`|\b[A-Za-z0-9]+_[A-Za-z0-9_]+\b|\b[a-z]+\.[a-z_]+\(")


def ask(body: str | None) -> str:
    """The ``**Ask:**`` line: the one question a decision asks, with link
    targets and bold dropped but code marks kept (`plain_faults_of` reads
    them)."""
    text = _field(str(body or ""), "Ask")
    if not text:
        return ""
    text = _MD_LINK.sub(lambda m: m.group("t"), text).replace("**", "")
    return " ".join(text.split())


def plain_faults_of(ask_text: str, opts: tuple[tuple[str, str], ...],
                    rec: str | None) -> tuple[str, ...]:
    """Each reason a decision card would not read plainly, in reading order."""
    if not opts:
        return ("no options to choose from",)
    out: list[str] = []
    if not ask_text:
        out.append("no Ask line saying, in plain words, what is being decided")
    elif len(ask_text) > ASK_CHARS:
        out.append(f"the Ask runs over {ASK_CHARS} characters")
    elif _CODE_NAME.search(ask_text):
        out.append("the Ask uses code names")
    for letter, text in opts:
        if len(text) > PLAIN_OPTION_CHARS or text.endswith("…"):
            out.append(f"option {letter} runs over {PLAIN_OPTION_CHARS} characters")
        elif _CODE_NAME.search(text):
            out.append(f"option {letter} uses code names")
    if rec is None or rec not in dict(opts):
        out.append("no recommended option")
    return tuple(out)


#: The most a brief shows: four sentences is about this long.
BRIEF_CHARS = 700
_FIELD = r"^\s*(?:\*\*{name}:?\*\*:?|#+\s*{name}\s*$)\s*(?P<rest>.*)$"
_URL = re.compile(r"https://[^\s)>\]]+")
_MD_LINK = re.compile(r"\[(?P<t>[^\]]+)\]\((?P<u>https://[^\s)]+)\)")


def _field(body: str, name: str) -> str | None:
    """One bold-labelled (``**Name:**``) or headed (``## Name``) paragraph:
    the label's own line plus what follows up to a blank line or the next
    bold label. None when the issue has no such field."""
    m = re.search(_FIELD.format(name=name), body, re.MULTILINE | re.IGNORECASE)
    if not m:
        return None
    text = m.group("rest")
    for line in body[m.end():].splitlines()[1:]:
        if not line.strip():
            if text.strip():
                break
            continue
        if line.lstrip().startswith(("**", "#")):
            break
        text += " " + line.strip()
    return " ".join(text.split()) or None


def _plain(text: str, limit: int) -> str:
    text = _MD_LINK.sub(lambda m: m.group("t"), text)
    text = " ".join(_MD_NOISE.sub("", text).split())
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def brief(body: str | None) -> tuple[str, bool]:
    """What the reader needs to decide (Brian 2026-11-11: "a 2-4 sentence
    description of everything I need to know"): the ``**Brief:**`` the filer
    wrote, else the ``**Ask:**``, else the first paragraph. The flag is True
    only for a declared brief."""
    b = str(body or "")
    declared = _field(b, "Brief")
    if declared:
        return _plain(declared, BRIEF_CHARS), True
    ask = _field(b, "Ask")
    return (_plain(ask, BRIEF_CHARS) if ask else summary(b)), False


def what_this_is(body: str | None) -> str:
    text = str(body or "")
    declared = _field(text, "What this is")
    if declared:
        return " ".join(_WHEN_NOISE.sub("", _MD_LINK.sub(lambda m: m.group("t"), declared)).split())
    for para in re.split(r"\n\s*\n", text):
        if para.strip() and not para.lstrip().startswith(("#", "|", "<!--", "```", "---")):
            return " ".join(_WHEN_NOISE.sub("", _MD_LINK.sub(lambda m: m.group("t"), para)).split())
    return ""


def rec_reason(body: str | None) -> str:
    """The Recommendation line after its letter: why that option."""
    text = _field(str(body or ""), "Recommendation") or ""
    text = re.sub(r"^\(?[A-H]\)?\b\s*[—–:.,-]*\s*", "", text)
    return _plain(text, 300)


#: Short repo names the fleet writes in asks ("ops#2663"), to their repos.
_REPO_ALIASES = {"ops": "nous-ergon-ops", "aec": "alpha-engine-config", "config": "alpha-engine-config",
                 "console": "nousergon-console", "data": "nousergon-data", "lib": "nousergon-lib"}
#: Something an ask names that the reader acts on: a full URL, a ``repo#N``
#: reference, or a console page path (Brian 2026-12-01: "the actions should
#: have links to the files i need to do something about").
_ASK_TARGET = re.compile(
    r"(?P<url>https://[^\s)>\]`]+)"
    r"|(?<![\w/.-])(?P<repo>[a-z][a-z0-9-]*)-?I?#(?P<n>\d+)\b"
    r"|(?<![\w.:/-])(?P<page>/(?:page|run|actions|exceptions|planner|reports|demo)/[\w./?=&-]*[\w/])")


def ask_links(text: str) -> bool:
    """Whether an Ask names something to act on: a URL, a known ``repo#N`` or
    a console page (`ask_segments`). The org does not change the answer."""
    return any(link for _, link in ask_segments(text, "_")) if text else False


def ask_segments(text: str, org: str) -> tuple[tuple[str, str | None], ...]:
    """An Ask split into (text, link) pieces: every URL, ``repo#N`` and console
    page it names becomes a link; the rest is plain text (link None)."""
    out: list[tuple[str, str | None]] = []
    at = 0
    for m in _ASK_TARGET.finditer(text):
        if m.group("url"):
            url = m.group("url").rstrip(".,;:")
            end = m.start() + len(url)
        elif m.group("repo"):
            name = m.group("repo")
            repo = _REPO_ALIASES.get(name, name if "-" in name else None)
            if repo is None:
                continue
            url, end = f"https://github.com/{org}/{repo}/issues/{m.group('n')}", m.end()
        else:
            url = m.group("page")
            end = m.end()
        if m.start() > at:
            out.append((text[at:m.start()], None))
        out.append((text[m.start():end], url))
        at = end
    if at < len(text):
        out.append((text[at:], None))
    return tuple(out)


def links(body: str | None) -> tuple[tuple[str, str], ...]:
    """Where to read more: every link in the ``**Links:**`` paragraph, named
    by its markdown text or else by its path."""
    text = _field(str(body or ""), "Links") or ""
    out: list[tuple[str, str]] = []
    for m in _MD_LINK.finditer(text):
        out.append((m.group("u"), m.group("t")))
    bare = _MD_LINK.sub("", text)
    for m in _URL.finditer(bare):
        u = m.group(0).rstrip(".,;")
        out.append((u, u.split("://", 1)[1].split("/", 1)[-1][:60]))
    return tuple(out[:8])


def _action(decl: Declaration, issue: Mapping[str, Any]) -> Action:
    labels = tuple(sorted(str(lab.get("name", "")) for lab in issue.get("labels", [])
                          if isinstance(lab, Mapping)))
    number = int(issue["number"])
    closed = str(issue.get("state") or "open") == "closed"
    due, due_source, when, not_before = timing(issue.get("body"), issue.get("milestone"))
    return Action(
        number=number, ref=f"{decl.repo}-I{number}",
        title=str(issue.get("title", "")), url=str(issue.get("html_url", "")),
        labels=labels, done=decl.done_label in labels,
        agent=decl.agent_label is not None and decl.agent_label in labels,
        summary=summary(issue.get("body")),
        what=what_this_is(issue.get("body")),
        ask=ask(issue.get("body")),
        created_at=issue.get("created_at"), updated_at=issue.get("updated_at"),
        due=due, due_source=due_source, when=when, not_before=not_before,
        **dict(zip(("pr_url", "pr_ref"), pull_request(issue.get("body")))),
        command=(lambda c: complete(c) if c else None)(command(issue.get("body"))),
        closed=closed, closed_at=issue.get("closed_at") if closed else None,
        merge_ask=_is_merge_ask(issue),
        prs=tuple((u, r, None) for u, r in pull_requests(issue.get("body"))),
        commands=tuple(complete(c) for _, c in command_steps(issue.get("body"))),
        command_labels=tuple(lab for lab, _ in command_steps(issue.get("body"))),
        options=options(issue.get("body")),
        recommended=recommended(issue.get("body")),
        brief=brief(issue.get("body"))[0],
        brief_declared=brief(issue.get("body"))[1],
        rec_reason=rec_reason(issue.get("body")),
        links=links(issue.get("body")),
        approval=redline_ask(issue.get("body")),
        sign_in_gap=sign_in_gap(run_lines(issue.get("body"))),
    )


_MERGE_ASK = re.compile(r"<!--\s*merge-ask:", re.IGNORECASE)


def _is_merge_ask(issue: Mapping[str, Any]) -> bool:
    """A merge ask: the hourly filer's marker, or a title that says so."""
    return bool(_MERGE_ASK.search(str(issue.get("body") or ""))
                or re.match(r"\s*merge\b", str(issue.get("title") or ""), re.IGNORECASE))


#: The most closed actions the archive shows.
ARCHIVE_SIZE = 30


def _pr_states(decl: Declaration, actions: list[Action], call: Request,
               token: str | None) -> dict[str, str]:
    """``{pr_url: open|merged|closed}`` for every linked PR in the declared
    org the tracker answers for. A PR is an issue to the tracker's API, so the
    issues-read token the page already mints (one per repository) is enough.
    A PR that cannot be read is simply absent: its action stays on the to-do
    list rather than being archived on a guess."""
    base = decl.api_url.rstrip("/")
    tokens: dict[str, str | None] = {}
    out: dict[str, str] = {}
    urls = [u for a in actions for u, _, _ in a.prs]
    for url in urls:
        if url in out:
            continue
        m = _PR_URL.match(url)
        if not m or m.group(1) != decl.org:
            continue
        repo, number = m.group(2), m.group(3)
        if repo not in tokens:
            try:
                tokens[repo] = (token if token and repo == decl.repo
                                else _mint(decl.token_command, decl, repo))
            except Exception:  # noqa: BLE001 - unreadable: stays to do
                tokens[repo] = None
        if not tokens[repo]:
            continue
        try:
            issue = call("GET", f"{base}/repos/{decl.org}/{repo}/issues/{number}",
                         tokens[repo], None)
        except Exception:  # noqa: BLE001 - unreadable: stays to do
            continue
        if not isinstance(issue, Mapping):
            continue
        merged = (issue.get("pull_request") or {}).get("merged_at")
        out[url] = ("merged" if merged else
                    "closed" if issue.get("state") == "closed" else "open")
    return out


#: Comment authors whose lettered options count: people with write access to
#: the tracker. A drive-by comment cannot put buttons on the page.
_TRUSTED_AUTHORS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _comment_options(decl: Declaration, actions: list[Action], call: Request,
                     tok: str, base: str) -> dict[int, Action]:
    """Options for open actions whose BODY gives no step, read from the newest
    trusted comment that offers them (a ruling restated as lettered options in
    a comment, aec 2026-11-11). One read per such action; an unreadable one
    keeps its "no step" warning rather than guessing."""
    out: dict[int, Action] = {}
    for a in actions:
        if a.has_step or not a.actionable:
            continue
        try:
            got: object = call("GET", f"{base}/repos/{decl.org}/{decl.repo}/issues/{a.number}"
                            f"/comments?per_page=100", tok, None)
        except Exception:  # noqa: BLE001 - unreadable: the row keeps its warning
            continue
        listed = cast("list[object]", got) if isinstance(got, list) else []
        rows = [cast("Mapping[str, object]", c) for c in listed if isinstance(c, Mapping)]
        for c in reversed(rows):
            if c.get("author_association") not in _TRUSTED_AUTHORS:
                continue
            body = str(c.get("body") or "")
            opts = options(body)
            if opts:
                text, declared = brief(body)
                out[a.number] = replace(
                    a, options=opts, recommended=recommended(body), rec_reason=rec_reason(body),
                    ask=ask(body) or a.ask,
                    brief=text if declared else a.brief,
                    brief_declared=declared or a.brief_declared,
                    links=links(body) or a.links)
                break
    return out


_RULING = re.compile(r"^Ruling on the console by [^:\n]+: option (?P<l>[A-Za-z0-9]{1,3})\) (?P<t>[^\n]+)")


def ruling(body: str | None) -> tuple[str, str] | None:
    """The (letter, text) a console ruling comment records, or None."""
    m = _RULING.match(str(body or ""))
    return (m.group("l"), m.group("t").strip()) if m else None


def _rulings(decl: Declaration, actions: list[Action], call: Request,
             tok: str, base: str) -> dict[int, Action]:
    """The picked option for every OPEN decision already ticked: what the
    reader chose, read from the newest ruling comment. One read per such row
    (few: a ruled decision closes once carried out). Unreadable: no ruling
    shown, the row still reads as done."""
    out: dict[int, Action] = {}
    for a in actions:
        if not (a.done and a.options and not a.closed):
            continue
        try:
            got: object = call("GET", f"{base}/repos/{decl.org}/{decl.repo}/issues/{a.number}"
                            f"/comments?per_page=100", tok, None)
        except Exception:  # noqa: BLE001 - unreadable: no ruling shown
            continue
        listed = cast("list[object]", got) if isinstance(got, list) else []
        for c in reversed(listed):
            if not isinstance(c, Mapping):
                continue
            picked = ruling(str(cast("Mapping[str, object]", c).get("body") or ""))
            if picked is not None:
                out[a.number] = replace(a, ruling=picked)
                break
    return out


def read(decl: Declaration, now: str, request: Request | None = None,
         token: str | None = None) -> tuple[Listing, AdapterResult]:
    """List every open issue carrying any declared label. A failed read is a
    FAILED source with its reason — never an empty list that reads as
    "nothing to do"."""
    call = request or _http
    base = decl.api_url.rstrip("/")
    started = time.monotonic()
    try:
        tok = token or _mint(decl.token_command, decl)
        seen: dict[int, Action] = {}
        truncated = False
        for label in decl.labels:
            for page in range(1, MAX_PAGES + 1):
                q = urllib.parse.urlencode({"state": "open", "labels": label,
                                            "per_page": MAX_ACTIONS, "page": page})
                rows = call("GET", f"{base}/repos/{decl.org}/{decl.repo}/issues?{q}",
                            tok, None) or []
                for issue in rows:
                    if "pull_request" in issue:
                        continue
                    act = _action(decl, issue)
                    seen.setdefault(act.number, act)
                if len(rows) < MAX_ACTIONS:
                    break
            else:
                truncated = True
    except Exception as exc:  # noqa: BLE001 - the reason is the source's
        reason = str(exc)[:240] or type(exc).__name__
        return (Listing(declaration=decl, read_at=now, error=reason),
                AdapterResult(name=SOURCE_NAME, status=AdapterStatus.FAILED,
                              claim_class=ClaimClass.OBSERVATION, fetched_at=now,
                              unavailable=(reason,)))
    states = _pr_states(decl, list(seen.values()), call, tok)
    seen = {n: replace(a, pr_state=states.get(a.pr_url or ""),
                       prs=tuple((u, r, states.get(u)) for u, r, _ in a.prs))
            for n, a in seen.items()}
    ruled = _comment_options(decl, list(seen.values()), call, tok, base)
    seen = {n: ruled.get(n, a)
            for n, a in seen.items()}
    picked = _rulings(decl, list(seen.values()), call, tok, base)
    seen = {n: picked.get(n, a) for n, a in seen.items()}
    # Actionable first; within that, the soonest due date first, undated
    # after, oldest first among equals.
    actions = tuple(sorted(seen.values(), key=lambda a: (
        not a.actionable, a.due is None, a.due or "", a.created_at or "", a.number)))
    archive, archive_error = _archive(decl, call, tok, base)
    waiting, waiting_errors, waiting_error = _waiting(decl, call, base, now)
    return (Listing(declaration=decl, actions=actions, read_at=now, read_started=started,
                    archive=archive, archive_error=archive_error, truncated=truncated,
                    waiting=waiting, waiting_errors=waiting_errors, waiting_error=waiting_error),
            AdapterResult(name=SOURCE_NAME, status=AdapterStatus.OK,
                          claim_class=ClaimClass.OBSERVATION, fetched_at=now))


#: The label that puts a pull request on the operator's list. The merge bot sets it when it refuses
#: a merge as one only a person may make; anyone may set it by hand. The PR is the ask: merging or
#: closing it takes it off, whoever does that.
ASK_LABEL = "gate:operator"
#: Every field a pull-request row carries.
WAITING_FIELDS = ("repo", "number", "url", "title", "age_days", "red_line", "ci", "mergeable", "reason")
#: Check-run conclusions that do not hold a merge.
_PASSING = frozenset({"success", "skipped", "neutral"})
#: Mergeable states in which nothing but the operator's own merge (or review) is left. GitHub works
#: mergeability out lazily, so anything else, `unknown` and a missing state included, is not ready.
_READY_STATES = frozenset({"clean", "blocked", "has_hooks"})


def _ci(runs: object, status: object) -> str:
    """green, pending, failing, none or unread, from a commit's check runs (one page) and its
    combined commit status. A page that does not hold every run is unread, never green."""
    listed: object = cast("Mapping[str, object]", runs).get("check_runs") if isinstance(runs, Mapping) else None
    if not isinstance(listed, list) or not isinstance(status, Mapping):
        return "unread"
    checks = [cast("Mapping[str, object]", r) for r in cast("list[object]", listed) if isinstance(r, Mapping)]
    total = cast("Mapping[str, object]", runs).get("total_count")
    if total != len(checks):
        return "unread"
    combined = cast("Mapping[str, object]", status)
    contexts = combined.get("statuses")
    if not checks and not contexts:
        return "none"
    state = combined.get("state")
    if any(r.get("status") != "completed" for r in checks) or (contexts and state == "pending"):
        return "pending"
    if all(r.get("conclusion") in _PASSING for r in checks) and (not contexts or state == "success"):
        return "green"
    return "failing"


def _pr_row(decl: Declaration, repo: str, pull: Mapping[str, object], ci: str, now: datetime) -> dict[str, object]:
    created = str(pull.get("created_at") or "")
    try:
        age = (now - datetime.fromisoformat(created.replace("Z", "+00:00"))).days
    except ValueError:
        age = ""
    mergeable = str(pull.get("mergeable_state") or "unknown")
    reason = ("draft" if pull.get("draft") else
              "a merge conflict" if mergeable == "dirty" else
              "behind its base branch" if mergeable == "behind" else
              f"checks {ci}" if ci != "green" else
              f"mergeability {mergeable}" if mergeable not in _READY_STATES else "")
    return {"repo": f"{decl.org}/{repo}", "number": pull.get("number"), "url": str(pull.get("html_url") or ""),
            "title": str(pull.get("title") or ""), "age_days": age,
            "red_line": "needs you", "ci": ci, "mergeable": mergeable, "reason": reason}


def _waiting(decl: Declaration, call: Request, base: str,
             now: str) -> tuple[tuple[Mapping[str, object], ...], tuple[str, ...], str | None]:
    """(rows, per-repository read errors, error) of the open pull requests labelled `ASK_LABEL` in
    every repository of ``pr_repos``, ready ones first. A repository that cannot be read is a
    named error, never a silent gap; when none can be read the list is the error."""
    if not decl.pr_repos:
        return (), (), "no repositories are declared (actions.pr_repos)"
    at = datetime.fromisoformat(now.replace("Z", "+00:00"))
    rows: list[dict[str, object]] = []
    errors: list[str] = []
    for repo in decl.pr_repos:
        try:
            tok = _mint(decl.token_command, decl, repo)
            q = urllib.parse.urlencode({"state": "open", "labels": ASK_LABEL, "per_page": MAX_ACTIONS})
            found = cast("list[Mapping[str, object]]",
                         call("GET", f"{base}/repos/{decl.org}/{repo}/issues?{q}", tok, None) or [])
            if len(found) >= MAX_ACTIONS:
                raise RuntimeError(f"{MAX_ACTIONS} or more labelled items; the list would be cut")
            for item in found:
                if "pull_request" not in item:
                    continue
                pull = cast("Mapping[str, object]", call(
                    "GET", f"{base}/repos/{decl.org}/{repo}/pulls/{item['number']}", tok, None) or {})
                sha = str(cast("Mapping[str, object]", pull.get("head") or {}).get("sha") or "")
                commit = f"{base}/repos/{decl.org}/{repo}/commits/{sha}"
                known = re.fullmatch(r"[0-9a-f]{40}", sha) is not None
                runs = call("GET", f"{commit}/check-runs?per_page=100", tok, None) if known else None
                status = call("GET", f"{commit}/status?per_page=100", tok, None) if known else None
                rows.append(_pr_row(decl, repo, pull, _ci(runs, status), at))
        except Exception as exc:  # noqa: BLE001 - named per repository, never dropped
            errors.append(f"{decl.org}/{repo}: {str(exc)[:200] or type(exc).__name__}")
    if len(errors) == len(decl.pr_repos):
        return (), tuple(errors), "no repository could be read"
    rows.sort(key=lambda r: (bool(r["reason"]), str(r["repo"]), int(cast("int", r["number"]) or 0)))
    return tuple(rows), tuple(errors), None


def _archive(decl: Declaration, call: Request, tok: str,
             base: str) -> tuple[tuple[Action, ...], str | None]:
    """The most recently closed actions, newest first."""
    seen: dict[int, Action] = {}
    try:
        for label in decl.labels:
            # The API cannot sort by closure, so read by update time (never
            # earlier than closure) until no unread issue can have closed
            # after the newest ARCHIVE_SIZE already held. The first
            # ARCHIVE_SIZE by update time were not the last ARCHIVE_SIZE
            # closed (I13239, codex eb6b5e9f7f84f623).
            for page in range(1, MAX_PAGES + 1):
                q = urllib.parse.urlencode({"state": "closed", "labels": label,
                                            "sort": "updated", "direction": "desc",
                                            "per_page": MAX_ACTIONS, "page": page})
                rows = call("GET", f"{base}/repos/{decl.org}/{decl.repo}/issues?{q}",
                            tok, None) or []
                for issue in rows:
                    if "pull_request" in issue:
                        continue
                    act = _action(decl, issue)
                    if act.closed:
                        seen.setdefault(act.number, act)
                if len(rows) < MAX_ACTIONS:
                    break
                closed = sorted((a.closed_at or "" for a in seen.values()), reverse=True)
                if (len(closed) >= ARCHIVE_SIZE
                        and str(rows[-1].get("updated_at") or "") < closed[ARCHIVE_SIZE - 1]):
                    break
    except Exception as exc:  # noqa: BLE001 - the archive's own reason
        return (), str(exc)[:240] or type(exc).__name__
    ordered = sorted(seen.values(), key=lambda a: a.closed_at or "", reverse=True)
    return tuple(ordered[:ARCHIVE_SIZE]), None


def attach(index: Any, listing: Listing | None) -> None:
    setattr(index, _ATTR, listing)


#: Ticks the tracker accepted, as {issue number: (done, monotonic time)}. A
#: rebuild reads the tracker for seconds before its index replaces the live
#: one, so a tick made in that window is missing from the new list and the
#: ruled row came back (Brian 2026-11-11: "decisions I've already decided on
#: have reappeared"). `listing` re-applies every tick newer than the read
#: behind the list it returns; entries older than an hour are dropped.
#: Keyed by (issue number, flag), flag being "done" or "agent".
_ACCEPTED: dict[tuple[int, str], tuple[bool, float]] = {}
_ACCEPTED_TTL = 3600.0

#: The two boxes a row carries: the field on `Action` each one sets.
FLAGS = ("done", "agent")


def _flag_label(decl: Declaration, flag: str) -> str | None:
    return decl.done_label if flag == "done" else decl.agent_label


def _set_flag(decl: Declaration, a: Action, flag: str, value: bool) -> Action:
    label = _flag_label(decl, flag)
    assert label is not None
    labels = set(a.labels) - {label} | ({label} if value else set[str]())
    return replace(a, labels=tuple(sorted(labels)), **{flag: value})


def _remember(number: int, value: bool, flag: str = "done") -> None:
    now = time.monotonic()
    with _MARK_LOCK:
        for k in [k for k, (_, t) in _ACCEPTED.items() if now - t > _ACCEPTED_TTL]:
            del _ACCEPTED[k]
        _ACCEPTED[(number, flag)] = (value, now)


def listing(index: Any) -> Listing | None:
    found: Listing | None = getattr(index, _ATTR, None)
    if found is None or not _ACCEPTED:
        return found
    with _MARK_LOCK:
        later = {k: v for k, (v, t) in _ACCEPTED.items() if t >= found.read_started}
        decl = found.declaration
        stale = [(n, f, v) for (n, f), v in later.items()
                 if _flag_label(decl, f) is not None]
        if stale:
            out: list[Action] = []
            for a in found.actions:
                for n, f, v in stale:
                    if a.number == n and getattr(a, f) != v:
                        a = _set_flag(decl, a, f, v)
                out.append(a)
            found.actions = tuple(out)
    return found


#: How old the list may be when the page is opened before it is re-read from
#: the tracker (Brian 2026-12-01: a decision filed at 19:53Z was not on the
#: page at 19:55Z; the whole index rebuilds only every few minutes).
LIVE_READ_SECONDS = 60.0
_LIVE_LOCK = threading.Lock()


def refresh_if_old(index: object, request: Request | None = None,
                   max_age: float = LIVE_READ_SECONDS, wait: bool = False) -> None:
    """Re-read the tracker for the actions list alone when the one in `index`
    is older than `max_age` seconds, so a new ask shows within a minute. One
    reader at a time; a failed read keeps the list it had (the page already
    says how old it is).

    The read runs on its own thread and the page is served from the list it
    has (Brian 2026-12-03: "console/actions keeps timing out!!!"): a full
    tracker read is many GitHub calls, and doing it inside the request held
    the page past the edge timeout. `wait` blocks until it ends (tests)."""
    found: Listing | None = getattr(index, _ATTR, None)
    if found is None or time.monotonic() - found.read_started < max_age:
        return
    if not _LIVE_LOCK.acquire(blocking=False):
        return  # another re-read is running; this view shows what is there

    def reread() -> None:
        try:
            now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            fresh, result = read(found.declaration, now, request=request)
            if result.status == AdapterStatus.OK and not fresh.error:
                attach(index, fresh)
        except Exception:  # noqa: BLE001 - the cached list stays; the next view retries
            _LOG.warning("live actions read failed", exc_info=True)
        finally:
            _LIVE_LOCK.release()

    worker = threading.Thread(target=reread, name="actions-live-read", daemon=True)
    worker.start()
    if wait:
        worker.join()


# ------------------------------------------------------------------ write ---

class TickRefused(Exception):
    """A tick the handler will not send, with the reason shown to the reader.
    ``status`` is the HTTP status the refusal is answered with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def comment_text(decl: Declaration, done: bool, actor: str | None,
                 choice: tuple[str, str] | None = None, flag: str = "done") -> str:
    who = actor or "the console's reader"
    if flag == "agent":
        if done:
            return (f"Sent back to the agents on the console by {who}: this is not ready "
                    "for them yet and needs an agent to re-review it.\n\n"
                    f"Next: an agent finds what is wrong (red CI, a conflict, a missing step), "
                    f"fixes it, then removes the `{decl.agent_label}` label so it returns to "
                    "the list with a note on what changed.")
        return f"Taken back from the agents on the console by {who}."
    if done and choice is not None:
        return (f"Ruling on the console by {who}: option {choice[0]}) {choice[1]}\n\n"
                "Next: carry out that option, check it landed, then close this with a note.")
    if done:
        return (f"Marked done on the console by {who}. "
                f"Next: check it deployed and looks good, then close this with a note.")
    return f"Unticked on the console by {who}: not done yet."


#: Runs a tick's follow-up (its comment) later; returns nothing useful.
Defer = Callable[[Callable[[], None]], Any]

#: One worker, so comments land in the order their labels were accepted.
_COMMENTS: ThreadPoolExecutor | None = None
_COMMENTS_LOCK = threading.Lock()
#: `mark` replaces a listing's tuple; two ticks at once must not lose one.
_MARK_LOCK = threading.Lock()


def in_background(work: Callable[[], None]) -> "Future[None]":
    """Queue ``work`` on the process's one comment worker."""
    global _COMMENTS
    with _COMMENTS_LOCK:
        if _COMMENTS is None:
            _COMMENTS = ThreadPoolExecutor(max_workers=1, thread_name_prefix="action-comment")
        return _COMMENTS.submit(work)


def wait_for_comments(timeout: float = 10.0) -> None:
    """Block until every comment queued so far has been tried (tests, shutdown)."""
    in_background(lambda: None).result(timeout=timeout)


def _say(call: Request, url: str, tok: str, body: str, number: int) -> None:
    """Post the tick's comment, retrying once. A failure is logged: the label
    it describes is already on the issue and stays the record."""
    for attempt in (1, 2):
        try:
            call("POST", url, tok, {"body": body})
            return
        except Exception as exc:  # noqa: BLE001 - logged, never raised
            if attempt == 2:
                _LOG.warning("tick on #%s: label written, comment not posted: %s",
                             number, str(exc)[:200])


def tick(index: Any, number: int, done: bool, actor: str | None,
         request: Request | None = None, token: str | None = None,
         defer: Defer | None = None, choice: str | None = None,
         flag: str = "done") -> Action:
    """Add (``done``) or remove the done label on one LISTED action, and say
    so on the issue. Returns the action as it now stands.

    Returns once the LABEL write is accepted. The comment is posted through
    ``defer`` when one is given (the server passes `in_background`), else
    before returning; either way its failure never fails the tick."""
    found = listing(index)
    if found is None:
        raise TickRefused("no actions are declared on this console", 404)
    decl = found.declaration
    if not decl.writable:
        raise TickRefused("this console has no write_token_command; tick on the issue instead", 403)
    current = next((a for a in found.actions if a.number == number), None)
    if current is None:
        raise TickRefused(f"#{number} is not on the actions list", 404)
    if flag not in FLAGS:
        raise TickRefused(f"unknown box {flag[:20]!r}", 400)
    label = _flag_label(decl, flag)
    if label is None:
        raise TickRefused("this console declares no agent_label", 400)
    picked: tuple[str, str] | None = None
    if choice is not None and flag != "done":
        raise TickRefused("a choice goes with the done box only", 400)
    if choice is not None:
        picked = next((o for o in current.options if o[0] == choice), None)
        if picked is None or not done:
            raise TickRefused(f"#{number} offers no option {choice[:3]!r}", 400)
    call = request or _http
    base = f"{decl.api_url.rstrip('/')}/repos/{decl.org}/{decl.repo}/issues/{number}"
    try:
        tok = token or _mint(decl.write_token_command, decl)
        if done:
            call("POST", f"{base}/labels", tok, {"labels": [label]})
        else:
            try:
                call("DELETE", f"{base}/labels/{urllib.parse.quote(label, safe='')}",
                     tok, None)
            except RuntimeError as exc:
                if not str(exc).startswith("HTTP 404"):  # already absent is the goal
                    raise
    except TickRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - shown to the reader, nothing changed here
        raise TickRefused(f"the tracker refused the write: {str(exc)[:200]}", 502) from None
    act = mark(index, number, done, flag)
    if flag == "done":
        with _MARK_LOCK:
            act = replace(act, ruling=picked if done else None)
            found.actions = tuple(act if a.number == number else a for a in found.actions)
    text = comment_text(decl, done, actor, picked, flag)
    say = lambda: _say(call, f"{base}/comments", tok, text, number)  # noqa: E731
    if defer is None:
        say()
    else:
        defer(say)
    return act


def render_record(ask: RedlineAsk, approver: str, approved_at: str) -> str:
    """The approval record (``output.text`` of the check run), in the shape the
    batcher's ``redline_approval.parse_record`` reads: version 1, the full
    repository, branch, SHA, red lines, who approved and when."""
    from ..render.json import dumps  # the one wire encoder (test_wire_encoder)

    return dumps({"v": 1, "repo": ask.repo, "branch": ask.branch, "sha": ask.sha,
                  "red_lines": list(ask.red_lines), "approver": approver,
                  "approved_at": approved_at})


def _field_of(doc: object, key: str) -> object:
    """``doc[key]`` when ``doc`` is a JSON object, else None."""
    return cast("Mapping[str, object]", doc).get(key) if isinstance(doc, Mapping) else None


def approval_comment(ask: RedlineAsk, actor: str, check_url: str | None) -> str:
    return (f"Approved on the console by {actor}: `{ask.branch}` at `{ask.sha}` "
            f"(red line {', '.join(map(str, ask.red_lines))}).\n\n"
            + (f"Record: {check_url}\n\n" if check_url else "")
            + "Next: the batcher admits this exact head at its next slot; any later push "
              "voids the approval and files a new ask.")


def _displayed_ask(ask: RedlineAsk, displayed: Mapping[str, str] | None) -> RedlineAsk:
    """The ask the reader had on screen, checked against the one listed now.

    The form carries the identity the row showed (repository, branch, SHA,
    red lines). Without it, a marker that moved from SHA A to SHA B between
    the page load and the click would have the record written for B on a
    click that approved A. Missing or malformed is refused; any difference
    from the current listing is refused; only on equality is the displayed
    ask the one written."""
    shown = displayed or {}
    sha = (shown.get("sha") or "").strip()
    if not _SHA40.match(sha):
        raise TickRefused(
            "the approval did not say which SHA it approves (a full 40-character head "
            "SHA): reload the page and approve what it shows", 400)
    repo = (shown.get("repo") or "").strip()
    branch = (shown.get("branch") or "").strip()
    raw_lines = (shown.get("lines") or "").strip()
    if not repo or not branch or not re.fullmatch(r"[1-5](?:,[1-5])*", raw_lines):
        raise TickRefused(
            "the approval did not say which repository, branch and red lines it approves: "
            "reload the page and approve what it shows", 400)
    lines = tuple(sorted({int(n) for n in raw_lines.split(",")}))
    if (repo, branch, sha, lines) != (ask.repo, ask.branch, ask.sha, ask.red_lines):
        raise TickRefused(
            f"the ask changed since the page was read: it now asks for {ask.repo[:80]} "
            f"`{ask.branch[:80]}` at {ask.sha[:12]}, not {repo[:80]} `{branch[:80]}` at "
            f"{sha[:12]}. Nothing was approved; reload the page and approve what it shows", 409)
    return RedlineAsk(repo, branch, sha, lines)


def approve(index: object, number: int, actor: str | None, now: str,
            request: Request | None = None, token: str | None = None,
            defer: Defer | None = None,
            displayed: Mapping[str, str] | None = None) -> Action:
    """Write the approval record for one LISTED red-line ask, then tick it.

    ``displayed`` is the identity the reader's row showed (``repo``,
    ``branch``, ``sha``, ``lines``, posted by the form): the record is written
    for that SHA, and only when it is still the one the listing asks about
    (`_displayed_ask`) and the branch still points at it.

    The record is the check run, written with ``approval_token_command`` and
    nothing else; it is confirmed when GitHub accepts it, and only then. The
    done label and the comment that follow use ``write_token_command`` and
    never un-confirm the record."""
    found = listing(index)
    if found is None:
        raise TickRefused("no actions are declared on this console", 404)
    decl = found.declaration
    current = next((a for a in found.actions if a.number == number), None)
    if current is None:
        raise TickRefused(f"#{number} is not on the actions list", 404)
    listed = current.approval
    if listed is None:
        raise TickRefused(f"#{number} asks for no red-line approval", 400)
    if not decl.can_approve:
        raise TickRefused(
            "approving is off on this console: no approval_token_command, because the "
            "approval identity (a credential no agent holds) is not granted yet", 403)
    if not actor:
        raise TickRefused("an approval names who approved; sign in through the edge proxy", 403)
    owner, _, name = listed.repo.partition("/")
    if owner != decl.org or not _NAME.match(name) or not _SHA40.match(listed.sha):
        raise TickRefused(f"{listed.repo[:80]} is not a repository in {decl.org}", 400)
    # Before any read or write: the record is for what the reader saw.
    ask = _displayed_ask(listed, displayed)
    call = request or _http
    repo_api = f"{decl.api_url.rstrip('/')}/repos/{owner}/{name}"
    try:
        tok = token or _mint(decl.approval_token_command, decl, repo=name)
        branch = call("GET", f"{repo_api}/branches/{urllib.parse.quote(ask.branch, safe='')}",
                      tok, None)
        head = _field_of(_field_of(branch, "commit"), "sha")
        if head != ask.sha:
            raise TickRefused(
                f"`{ask.branch}` is now at {str(head)[:12]}, not {ask.sha[:12]}: approve the "
                "new head's ask instead", 409)
        run = call("POST", f"{repo_api}/check-runs", tok, {
            "name": APPROVAL_CHECK, "head_sha": ask.sha, "status": "completed",
            "conclusion": "success", "completed_at": now,
            "output": {"title": f"Red line {', '.join(map(str, ask.red_lines))} approved by {actor}",
                       "summary": f"`{ask.branch}` at `{ask.sha}` may ride the next batch.",
                       "text": render_record(ask, actor, now)}})
    except TickRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - shown to the reader, nothing changed here
        raise TickRefused(f"GitHub refused the approval: {str(exc)[:200]}", 502) from None
    act = mark(index, number, True)
    if decl.writable:
        check_url = _field_of(run, "html_url")
        text = approval_comment(ask, actor, check_url if isinstance(check_url, str) else None)
        base = f"{decl.api_url.rstrip('/')}/repos/{decl.org}/{decl.repo}/issues/{number}"

        def follow() -> None:
            try:
                wtok = _mint(decl.write_token_command, decl)
                call("POST", f"{base}/labels", wtok, {"labels": [decl.done_label]})
            except Exception as exc:  # noqa: BLE001 - logged; the record stands
                _LOG.warning("approval on #%s: record written, label not: %s", number, str(exc)[:200])
                return
            _say(call, f"{base}/comments", wtok, text, number)

        if defer is None:
            follow()
        else:
            defer(follow)
    return act


def mark(index: Any, number: int, done: bool, flag: str = "done") -> Action:
    """Reflect a tick the tracker accepted in the list already read, so the
    page answering the POST shows it. The next rebuild re-reads the tracker
    and replaces this list whole; nothing here outlives that."""
    _remember(number, done, flag)
    found = listing(index)
    assert found is not None
    decl = found.declaration
    with _MARK_LOCK:
        updated: list[Action] = []
        result: Action | None = None
        for a in found.actions:
            if a.number == number:
                a = _set_flag(decl, a, flag, done)
                result = a
            updated.append(a)
        found.actions = tuple(updated)
    assert result is not None
    return result


def as_json(found: Listing | None) -> dict[str, Any]:
    if found is None:
        return {"declared": False, "actions": []}
    decl = found.declaration
    today = found.today
    return {
        "declared": True, "title": decl.title, "repo": f"{decl.org}/{decl.repo}",
        "labels": list(decl.labels), "done_label": decl.done_label,
        "agent_label": decl.agent_label,
        "writable": decl.writable, "can_approve": decl.can_approve,
        "approval_post": decl.approval_post, "read_at": found.read_at, "error": found.error,
        "open": len(found.todo),
        "upcoming": len(found.upcoming),
        "decisions": len(found.decisions),
        "needs_fixing": len(found.needs_fixing),
        "with_agents": len(found.not_ready),
        "done": len(found.done),
        "actions": [_action_json(a, today) for a in found.actions],
        "archive": [_action_json(a, today) for a in found.archive],
        "archive_error": found.archive_error,
        "truncated": found.truncated,
    }


def _action_json(a: Action, today: str) -> dict[str, object]:
    return {"ref": a.ref, "number": a.number, "title": a.title, "url": a.url,
            "done": a.done, "agent": a.agent, "actionable": a.actionable and not a.upcoming_on(today),
            "ruling": list(a.ruling) if a.ruling else None,
            "summary": a.summary,
            "labels": list(a.labels), "due": a.due, "due_source": a.due_source,
            "when": a.when, "not_before": a.not_before, "pr_url": a.pr_url, "pr_ref": a.pr_ref,
            "pr_state": a.pr_state, "merge_ask": a.merge_ask,
            "command": a.command, "commands": list(a.commands), "command_labels": list(a.command_labels),
            "prs": [{"url": u, "ref": r, "state": st} for u, r, st in a.prs],
            "sign_in_gap": a.sign_in_gap or None,
            "approval": ({"repo": a.approval.repo, "branch": a.approval.branch,
                          "sha": a.approval.sha, "red_lines": list(a.approval.red_lines),
                          "diff_url": a.approval.diff_url} if a.approval else None),
            "closed": a.closed,
            "closed_at": a.closed_at, "created_at": a.created_at,
            "updated_at": a.updated_at}
