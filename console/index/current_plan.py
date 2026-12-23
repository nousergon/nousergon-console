"""The current plan on /planner: the documents a plans repository lists under
one heading of its index file, read from the host on every build.

**Which plan is current has one home: the plans repository.** The config
(`planner.current_plan`) names only the repository, its index file and the
heading (e.g. ``README.md`` and ``## Current plan``). The console follows each
link under that heading and reads the document it names, so switching to next
week's plan is an edit to that one section, never a console or settings change.

**Unread is never an empty plan (§5.5).** An index that cannot be read, a
heading with no links, or a linked document that cannot be read makes the
``planner-current-plan`` source FAILED with the reason, and the page and its
JSON say "plan unknown" with the same reason. The source row is the red
signal: it sits with every other failing source on the console's surfaces.

Read through the git-host adapter's contents reader (`git_host.rest_file_reader`):
the same minted, repository-scoped token and response cache as the planner's
issue reads, and no second HTTP client.
"""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import Mapping, cast
from urllib.parse import unquote

from ..adapters import git_host
from ..model.envelope import AdapterResult, AdapterStatus, ClaimClass
from ..refusal import refused

SOURCE_NAME = "planner-current-plan"
_ATTR = "_console_current_plan"
_KEYS = frozenset({"repo", "index", "heading", "ref", "cache", "token_command", "api_url"})
_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*:", re.IGNORECASE)


class CurrentPlanConfigError(ValueError):
    """A `planner.current_plan` block this build cannot read honestly."""


@dataclass(frozen=True)
class Declaration:
    repo: str
    index: str
    heading: str
    #: What `git_host.rest_file_reader` takes: org, token_command, ref, cache, api_url.
    reader: Mapping[str, object]

    @property
    def source(self) -> str:
        return f"{self.reader.get('org')}/{self.repo}/{self.index} § {self.heading}"


@dataclass(frozen=True)
class Doc:
    title: str
    #: The repository path read, or None for an outside http(s) link.
    path: str | None
    url: str | None
    text: str | None = None
    #: Why this document could not be read; None when it was read or is an outside link.
    unread: str | None = None


@dataclass(frozen=True)
class CurrentPlan:
    source: str
    url: str | None
    docs: tuple[Doc, ...]
    #: Why the plan as a whole is unknown; None when the index was read and listed links.
    unread: str | None = None

    @property
    def reasons(self) -> tuple[str, ...]:
        return ((self.unread,) if self.unread else ()) + tuple(
            d.unread for d in self.docs if d.unread)


def parse(planner_raw: object) -> Declaration | None:
    """`planner.current_plan` as a Declaration, or None when it is not set."""
    if not isinstance(planner_raw, Mapping):
        return None
    planner = cast(Mapping[str, object], planner_raw)
    raw = planner.get("current_plan")
    if raw is None:
        return None
    where = "planner.current_plan"
    if not isinstance(raw, Mapping):
        raise refused(CurrentPlanConfigError, where, "must be a mapping with `repo` and `token_command`", raw)
    spec = cast(Mapping[str, object], raw)
    unknown = sorted(set(map(str, spec)) - _KEYS)
    if unknown:
        raise refused(CurrentPlanConfigError, f"{where}.{{{', '.join(unknown)}}}", "unknown key(s)")
    if not planner.get("org"):
        raise refused(CurrentPlanConfigError, where, "needs `planner.org`, the owner of `repo`")
    repo = str(spec.get("repo") or "").strip()
    if not repo:
        raise refused(CurrentPlanConfigError, f"{where}.repo", "is required")
    if not git_host._token_command(spec):  # pyright: ignore[reportPrivateUsage]
        raise refused(CurrentPlanConfigError, f"{where}.token_command",
                      "is required: the command that prints a read token for `repo`")
    reader: dict[str, object] = {k: spec[k] for k in ("ref", "cache", "token_command", "api_url")
                                 if spec.get(k) is not None}
    reader["org"] = str(planner["org"])
    return Declaration(repo=repo, index=str(spec.get("index") or "README.md").strip("/"),
                       heading=str(spec.get("heading") or "Current plan").strip(),
                       reader=reader)


def links(markdown: str, heading: str) -> list[tuple[str, str]]:
    """(text, href) of every link under the first heading whose text is
    `heading` (case ignored), up to the next heading of the same or a higher
    level. Parsed as CommonMark, so a link in a code block is not a link."""
    from markdown_it import MarkdownIt

    found: list[tuple[str, str]] = []
    level: int | None = None
    tokens = MarkdownIt("commonmark").parse(markdown)
    for i, tok in enumerate(tokens):
        if tok.type == "heading_open":
            here = int(tok.tag[1:])
            if level is not None and here <= level:
                break
            if level is None and tokens[i + 1].content.strip().lower() == heading.lower():
                level = here
            continue
        if level is None or tok.type != "inline":
            continue
        href, text = None, ""
        for child in tok.children or []:
            if child.type == "link_open":
                href, text = str(child.attrGet("href") or ""), ""
            elif child.type == "link_close" and href is not None:
                found.append((text.strip() or href, href))
                href = None
            elif href is not None:
                text += child.content
    return found


def resolve(index: str, href: str) -> str | None:
    """The repository path a link in `index` names, or None when it names no
    file of the repository (an outside URL, an in-page anchor, or a path
    leaving the repository)."""
    if _SCHEME.match(href) or href.startswith(("#", "//")):
        return None
    path = unquote(href.split("#", 1)[0].split("?", 1)[0])
    if not path:
        return None
    joined = posixpath.normpath(path.lstrip("/") if path.startswith("/")
                                else posixpath.join(posixpath.dirname(index), path))
    return None if joined.startswith("..") or joined == "." else joined


def read(decl: Declaration | None, now: str,
         reader: git_host.FileReader | None = None) -> tuple[CurrentPlan | None, list[AdapterResult]]:
    """The current plan's documents and the source's envelope. Anything
    unread is named with its reason and turns the source FAILED."""
    if decl is None:
        return None, []
    read_file = reader or git_host.rest_file_reader(decl.reader, decl.repo)
    describe = git_host._describe  # pyright: ignore[reportPrivateUsage]
    try:
        text, url = read_file(decl.index)
    except Exception as exc:  # noqa: BLE001 - becomes the reason, never an empty plan
        plan = CurrentPlan(decl.source, None, (), f"cannot read {decl.source}: {describe(exc)}")
    else:
        docs: list[Doc] = []
        for title, href in links(text, decl.heading):
            path = resolve(decl.index, href)
            if path is None:
                if href.startswith(("https://", "http://")):
                    docs.append(Doc(title, None, href))
                else:
                    docs.append(Doc(title, None, None, None,
                                    f"{href} is neither a file of {decl.repo} nor an http(s) link"))
                continue
            try:
                body, doc_url = read_file(path)
                docs.append(Doc(title, path, doc_url, body))
            except Exception as exc:  # noqa: BLE001 - this document is unread, not empty
                docs.append(Doc(title, path, None, None, f"cannot read {path}: {describe(exc)}"))
        plan = CurrentPlan(decl.source, url, tuple(docs),
                           None if docs else f"{decl.source} lists no links")
    status = AdapterStatus.FAILED if plan.reasons else AdapterStatus.OK
    return plan, [AdapterResult(name=SOURCE_NAME, status=status, fetched_at=now,
                                claim_class=ClaimClass.OBSERVATION, unavailable=plan.reasons)]


def attach(index: object, plan: CurrentPlan | None) -> None:
    setattr(index, _ATTR, plan)


def declared(index: object) -> CurrentPlan | None:
    return cast("CurrentPlan | None", getattr(index, _ATTR, None))


def as_json(plan: CurrentPlan | None, *, text: bool = True) -> dict[str, object] | None:
    """`/planner.json`'s ``current_plan``: ``status`` is ``ok`` or ``unknown``
    with every reason; never an empty list standing in for an unread plan.

    ``text=False`` leaves out each document's body: the copy published off the
    console reaches every reader of its bucket, and the plan documents are only
    for readers of the plan's own repository."""
    if plan is None:
        return None
    return {"status": "unknown" if plan.reasons else "ok", "reasons": list(plan.reasons),
            "source": plan.source, "url": plan.url,
            "docs": [{"title": d.title, "path": d.path, "url": d.url,
                      **({"text": d.text} if text else {}), "unread": d.unread} for d in plan.docs]}
