"""Import-time memory budget for `console.server.app` (issue 15474).

The console is a long-running process that is restarted rarely.  Its import
footprint is therefore a one-time cost — but *import* is also when the most
eager top-level initialisations happen, and an unchecked growth in that
footprint is the category of change that lands imperceptibly via transitive
dependencies and is invisible until it trips a container's memory limit at
3 a.m.

This test measures RSS (Resident Set Size) after `import console.server.app`
completes in a fresh Python process and fails when it exceeds the recorded
baseline by more than 10 %.

── Methodology ────────────────────────────────────────────────────────────────

RSS after import is measured with `resource.getrusage(resource.RUSAGE_SELF)`
inside the subprocess itself — the most reliable signal available without an
external profiler.  On Linux `ru_maxrss` is in kilobytes; on macOS it is in
bytes.  The helper script normalises to megabytes before printing, so the
comparison is platform-independent.

`python -X importtime` is passed so that an unexpected regression produces
actionable output: the import-time report shows which module accounts for the
growth, without requiring a second run.

── Baseline ───────────────────────────────────────────────────────────────────

Recorded 2026-12-01 on a Linux x86-64 host (CPython 3.11.11,
virtualenv with the `.[test]` extras; no optional `aws` or `calendar` extras
installed):

    RSS after `import console.server.app`: 44 MiB

The 10 % budget is 4.4 MiB — the threshold is 48 MiB (rounded to the nearest
whole MiB, keeping the rounding conservative, i.e. toward the smaller value).
Raise BASELINE_MiB and update this comment when a planned dependency addition
genuinely warrants it; never lower it to make a regression pass.
"""
from __future__ import annotations

import subprocess
import sys

#: RSS recorded 2026-12-01 on Linux x86-64, CPython 3.11.11, `.[test]` extras,
#: no aws/calendar extras.  See module docstring.
BASELINE_MiB: float = 44.0

#: The budget allows a 10 % overage over the baseline.
BUDGET_FACTOR: float = 1.10

#: Derived ceiling.  Conservative rounding keeps this below the theoretical
#: 10 % limit rather than above it.
THRESHOLD_MiB: float = int(BASELINE_MiB * BUDGET_FACTOR)  # 48 MiB (int truncates)


# ---------------------------------------------------------------------------
# The measurement script, run inside its own fresh interpreter.
# ---------------------------------------------------------------------------

_MEASURE_SCRIPT = """\
import resource, sys

# -X importtime was passed on the command line; it writes to stderr
# automatically.  We just need to do the import and then report RSS.
import console.server.app  # noqa: F401

usage = resource.getrusage(resource.RUSAGE_SELF)
rss_kb = usage.ru_maxrss

# Linux: ru_maxrss is in KiB; macOS: ru_maxrss is in bytes.
if sys.platform == "darwin":
    rss_mib = rss_kb / (1024 * 1024)
else:
    rss_mib = rss_kb / 1024

# Single line, easy to parse: "RSS_MiB=<float>"
print(f"RSS_MiB={rss_mib:.3f}", flush=True)
"""


def test_import_rss_is_within_budget() -> None:
    """RSS after `import console.server.app` must not exceed the baseline by
    more than 10 %.

    The subprocess is started with `-X importtime` so that the standard error
    stream carries a module-by-module breakdown whenever the test is run
    locally or on CI — a failing run therefore names the module that grew the
    footprint without a separate profiling session.
    """
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", _MEASURE_SCRIPT],
        capture_output=True,
        text=True,
        timeout=120,  # generous: a cold import on a slow CI runner can be slow
    )

    if result.returncode != 0:
        raise RuntimeError(
            f"import measurement subprocess failed (exit {result.returncode}).\n"
            f"--- stdout ---\n{result.stdout}\n"
            f"--- stderr ---\n{result.stderr}"
        )

    # Parse the single output line.
    rss_mib: float | None = None
    for line in result.stdout.splitlines():
        if line.startswith("RSS_MiB="):
            try:
                rss_mib = float(line.split("=", 1)[1])
            except ValueError:
                pass

    if rss_mib is None:
        raise RuntimeError(
            f"Could not parse RSS from subprocess output.\n"
            f"--- stdout ---\n{result.stdout}\n"
            f"--- stderr ---\n{result.stderr}"
        )

    # Report the importtime breakdown unconditionally so a local run or a CI
    # log retains it without having to trigger a failure first.
    if result.stderr:
        # pytest captures stderr; this writes through capture so the breakdown
        # is visible with -s or in the CI log.
        print(f"\n[import-budget] importtime breakdown:\n{result.stderr}",
              flush=True)

    print(
        f"[import-budget] RSS after import: {rss_mib:.1f} MiB  "
        f"(baseline {BASELINE_MiB:.0f} MiB, threshold {THRESHOLD_MiB:.0f} MiB)",
        flush=True,
    )

    assert rss_mib <= THRESHOLD_MiB, (
        f"import RSS {rss_mib:.1f} MiB exceeds the 10 % budget over the "
        f"{BASELINE_MiB:.0f} MiB baseline (threshold: {THRESHOLD_MiB:.0f} MiB).  "
        f"Check the importtime breakdown above for the module that grew the "
        f"footprint, then either fix the eager import or raise BASELINE_MiB in "
        f"tests/test_import_budget.py with the new measured value and the date."
    )
