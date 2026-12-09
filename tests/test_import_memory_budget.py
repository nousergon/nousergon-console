"""Importing the server app stays inside a recorded memory budget."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Resident set size (kB, VmRSS) of a fresh interpreter right after
# `import console.server.app`. Record it by running this file's measurement
# (`python tests/test_import_memory_budget.py`) on the deploy host class and
# set BASELINE_KB and BASELINE_DATE together. None means not yet recorded.
BASELINE_KB: int | None = None
BASELINE_DATE: str | None = None  # YYYY-MM-DD the baseline was measured
TOLERANCE = 0.10

_PROGRAM = (
    "import console.server.app, re;"
    "print(re.search(r'VmRSS:\\s+(\\d+)', open('/proc/self/status').read()).group(1))"
)


def measure_rss_kb() -> int:
    done = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", _PROGRAM],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    return int(done.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="needs /proc")
def test_import_rss_within_budget():
    if BASELINE_KB is None or BASELINE_DATE is None:
        pytest.skip("baseline not recorded yet; see BASELINE_KB in this file")
    rss = measure_rss_kb()
    limit = BASELINE_KB * (1 + TOLERANCE)
    assert rss <= limit, (
        f"import console.server.app RSS {rss} kB exceeds baseline "
        f"{BASELINE_KB} kB (measured {BASELINE_DATE}) by more than "
        f"{TOLERANCE:.0%}"
    )


if __name__ == "__main__":
    print(measure_rss_kb())
