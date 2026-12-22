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

import math
import os
import traceback
from dataclasses import dataclass
from typing import TypeVar

E = TypeVar("E", bound=Exception)

_NO_VALUE = object()


def refused(error: type[E], path: str, reason: str, value: object = _NO_VALUE) -> E:
    """`error("<path>: <reason>")`, with ` (got <type>)` when `value` is given.

    `path` names the declaration (`pages.p1 section #2`, `console.port`);
    `reason` is fixed text, or interpolates only module constants."""
    got = "" if value is _NO_VALUE else f" (got {type(value).__name__})"
    return error(f"{path}: {reason}{got}")


def finite_number(error: type[E], path: str, value: object) -> float:
    """`value` as a float when it is a finite int or float, else a refusal.

    The one validator of a numeric setting: YAML reads `.nan` and `.inf` as
    floats, and every comparison with NaN is false, so a range check alone
    lets them through (`refresh_seconds: .nan` rebuilt in a tight loop, and a
    NaN `staleness_factor` read a missed cadence as healthy). Callers check
    their own range on the result."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise refused(error, path, "must be a finite number", value)
    return float(value)


def whole_number(error: type[E], path: str, value: object) -> int:
    """`value` when it is an int (not a bool), else a refusal: a whole-number
    setting never silently truncates `3.7` or meets `.nan`/`.inf`."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise refused(error, path, "must be a whole number", value)
    return value


@dataclass(frozen=True)
class Number:
    """A numeric setting's declared range: finite (`finite_number`), whole
    when `whole` (`whole_number`), above `least` (or at least it, when not
    `exclusive`), and at most `most` when set. Adapters declare one per
    numeric setting they read (`NUMBERS`), and `config` checks each when it
    constructs the source."""

    whole: bool = False
    least: float = 0.0
    exclusive: bool = True
    most: float | None = None

    def check(self, error: type[E], path: str, value: object) -> float:
        number = (whole_number if self.whole else finite_number)(error, path, value)
        if number < self.least or (self.exclusive and number == self.least) or (
                self.most is not None and number > self.most):
            raise refused(error, path, "is outside the range its adapter declares (NUMBERS)", value)
        return number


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
