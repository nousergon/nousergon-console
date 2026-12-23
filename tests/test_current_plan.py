"""The current plan on /planner (`planner.current_plan`): the links under one
heading of a plans repository's index, followed and read over REST."""
from __future__ import annotations

import base64
import json
import subprocess
import urllib.error

import pytest

from console.adapters import git_host
from console.index import current_plan
from console.index.graph import Index
from console.model.envelope import AdapterStatus
from console.render import json as render_json
from console.server.router import resolve

README = """# plans

## Current plan

[Seven-day plan](plans/week.md)

[A move](plans/move/README.md#pieces) and [the tracker](https://example.invalid/t)

```
[not a link](plans/in-code.md)
```

### Detail under the plan

[Deeper](plans/deeper.md)

## Decisions

[Records](decisions/README.md)
"""


class _Resp:
    def __init__(self, body: object) -> None:
        self._body = body

    def read(self) -> bytes:
        return json.dumps(self._body).encode()

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *a: object) -> bool:
        return False


def _host(files: dict[str, str], status: int = 404, calls: list[str] | None = None):
    """A fake contents API: `files` by path; anything else answers `status`."""
    def urlopen(req, timeout=None):
        path = req.full_url.split("/contents/", 1)[1].split("?", 1)[0]
        if calls is not None:
            calls.append(req.full_url)
        if path not in files:
            raise urllib.error.HTTPError(req.full_url, status, "Nope", {}, None)  # pyright: ignore[reportArgumentType]
        return _Resp({"type": "file", "encoding": "base64",
                      "content": base64.b64encode(files[path].encode()).decode(),
                      "html_url": f"https://host.invalid/{path}"})
    return urlopen


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setattr(git_host, "_REST_CACHE", {})
    monkeypatch.setattr(git_host.subprocess, "run", lambda argv, **k: subprocess.CompletedProcess(
        argv, 0, stdout="tok\n", stderr=""))


def _decl(**extra):
    return current_plan.parse({"org": "o", "current_plan": {
        "repo": "plans", "token_command": ["helper", "{repo}"], **extra}})


def _render(plan):
    from console.server.app import _html

    index = Index()
    current_plan.attach(index, plan)
    return _html(index, resolve("/planner")), render_json.payload(index, resolve("/planner"))


def test_follows_only_the_links_under_the_heading_and_reads_each_document():
    calls: list[str] = []
    reader = git_host.rest_file_reader(_decl(ref="main").reader, "plans",
                                       urlopen=_host({"README.md": README,
                                                      "plans/week.md": "# Week\n\n| a | b |\n|---|---|\n| 1 | 2 |\n",
                                                      "plans/move/README.md": "# Move",
                                                      "plans/deeper.md": "deeper"}, calls=calls))
    plan, [result] = current_plan.read(_decl(ref="main"), "now", reader)
    assert plan is not None and result.status is AdapterStatus.OK and not plan.reasons
    assert [(d.title, d.path, d.url) for d in plan.docs] == [
        ("Seven-day plan", "plans/week.md", "https://host.invalid/plans/week.md"),
        ("A move", "plans/move/README.md", "https://host.invalid/plans/move/README.md"),
        ("the tracker", None, "https://example.invalid/t"),
        ("Deeper", "plans/deeper.md", "https://host.invalid/plans/deeper.md"),
    ]  # a subsection counts; the code block and the next section do not
    assert calls[0] == "https://api.github.com/repos/o/plans/contents/README.md?ref=main"
    html, doc = _render(plan)
    assert "<table>" in html and "plan unknown" not in html
    assert doc["current_plan"]["status"] == "ok" and len(doc["current_plan"]["docs"]) == 4


@pytest.mark.parametrize("files, status, needle", [
    ({}, 403, "cannot read o/plans/README.md § Current plan: RuntimeError: HTTP 403"),
    ({"README.md": "# plans\n\nno plan section\n"}, 404, "lists no links"),
    ({"README.md": README, "plans/move/README.md": "# Move", "plans/deeper.md": "d"}, 404,
     "cannot read plans/week.md: RuntimeError: HTTP 404"),
    ({"README.md": "## Current plan\n\n[up](../x.md)\n"}, 404, "../x.md is neither a file of plans"),
])
def test_an_unreadable_plan_is_unknown_with_its_reason_never_empty(files, status, needle):
    decl = _decl()
    plan, [result] = current_plan.read(
        decl, "now", git_host.rest_file_reader(decl.reader, "plans", urlopen=_host(files, status)))
    assert result.status is AdapterStatus.FAILED
    assert any(needle in r for r in result.unavailable)
    html, doc = _render(plan)
    assert "plan unknown" in html and needle in html
    assert doc["current_plan"]["status"] == "unknown"
    assert any(needle in r for r in doc["current_plan"]["reasons"])


def test_a_block_without_a_repo_or_credential_fails_the_build_by_name():
    with pytest.raises(current_plan.CurrentPlanConfigError, match="token_command"):
        current_plan.parse({"org": "o", "current_plan": {"repo": "plans"}})
    with pytest.raises(current_plan.CurrentPlanConfigError, match="unknown key"):
        current_plan.parse({"org": "o", "current_plan": {"repo": "plans", "token_command": "x", "path": "p"}})
