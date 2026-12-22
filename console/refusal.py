"""One way to refuse a declaration: say where and why, never what.

Every declared-block parser (`milestones:`, `planner:`, `pages:`, ...) and the
loader refuse a bad config by raising their own error built by `refused`. The
message is the KEY PATH of the refused declaration and a fixed reason, plus,
where it helps, the rejected value's TYPE. It never carries the value itself:
`config check` prints these messages, a serving build renders some as a
FAILED source on every page, and a rejected value can be a secret, a private
host or bucket typed into the wrong key (rubric 1e). An operator who needs
the value opens the file the path names.

`tests/test_refusals.py` holds the rule: a config error built from an
f-string anywhere but `refused`'s `path`, or a `reason` that interpolates a
runtime value, fails it; and a sentinel fed into each refusal kind must never
reach `config check`'s or `serve`'s output.
"""
from __future__ import annotations

import os
import traceback
from typing import TypeVar

E = TypeVar("E", bound=Exception)

_NO_VALUE = object()


def refused(error: type[E], path: str, reason: str, value: object = _NO_VALUE) -> E:
    """`error("<path>: <reason>")`, with ` (got <type>)` when `value` is given.

    `path` names the declaration (`pages.p1 section #2`, `console.port`);
    `reason` is fixed text, or interpolates only module constants."""
    got = "" if value is _NO_VALUE else f" (got {type(value).__name__})"
    return error(f"{path}: {reason}{got}")


def is_refusal_name(name: str) -> bool:
    """Whether a class named `name` is a refusal: every declared-block
    parser's `*ConfigError` and the loader's `FragmentError`. Their messages
    are built only by `refused` (the test enforces it), so they are safe to
    print whole."""
    return name.endswith("ConfigError") or name == "FragmentError"


def describe(exc: BaseException) -> str:
    """`exc` as `config check` may print it: a refusal's own message, or, for
    any other exception (whose text can quote input), its type and the code
    location it was raised at only."""
    if any(is_refusal_name(cls.__name__) for cls in type(exc).__mro__):
        return str(exc)
    frames = traceback.extract_tb(exc.__traceback__)
    where = f" at {os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else ""
    return f"{type(exc).__name__}{where}"
