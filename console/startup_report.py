"""Measure console import time and post-import RSS in a fresh interpreter.

Run with ``python -m console.startup_report``.

The measurement boundary is the same for this command and the deploy readout:
a fresh ``python -X importtime -c "import console.__main__"`` process, timed
from spawn until the child's output is captured. Interpreter bootstrap and the
console startup imports are inside the boundary; no console command runs. RSS
is the child's ``VmRSS`` sampled immediately after ``import console.__main__``
returns.
"""

from __future__ import annotations

import platform
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import metadata

__all__ = [
    "BOUNDARY",
    "Measurement",
    "ModuleTiming",
    "extras_for_requirements",
    "installed_extras",
    "main",
    "measure",
    "parse_importtime",
    "report",
]

BOUNDARY = " ".join(
    (
        'fresh `python -X importtime -c "import console.__main__"` process,',
        "timed from spawn until the child's output is captured: interpreter",
        "bootstrap and the console startup imports are inside the boundary and",
        "no console command runs; RSS is the child's VmRSS sampled immediately",
        "after `import console.__main__` returns",
    )
)

_DISTRIBUTION = "nousergon-console"
_CHILD_CODE = """\
import sys
import console.__main__
rss = ""
try:
    with open("/proc/self/status", encoding="utf-8") as status:
        for line in status:
            if line.startswith("VmRSS:"):
                rss = line.split()[1]
                break
except OSError:
    pass
sys.stdout.write("startup-report %s %s.%s.%s\\n" % (rss, *sys.version_info[:3]))
"""
_IMPORT_LINE = re.compile(r"^import time:\s*(\d+)\s*\|\s*(\d+)\s*\|(.*)$")
_EXTRA_MARKER = re.compile(r"""extra\s*==\s*["']([^"']+)["']""")
_REQUIREMENT_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")


@dataclass(frozen=True)
class ModuleTiming:
    """One top-level module imported during console startup."""

    module: str
    self_microseconds: int
    cumulative_microseconds: int


@dataclass(frozen=True)
class Measurement:
    """One run of the fresh-interpreter measurement."""

    python_version: str
    extras: tuple[str, ...]
    startup_seconds: float
    rss_kib: int | None
    modules: tuple[ModuleTiming, ...]


def parse_importtime(stderr: str) -> tuple[ModuleTiming, ...]:
    """Top-level modules from ``-X importtime`` output, in import order."""
    timings: list[ModuleTiming] = []
    for line in stderr.splitlines():
        match = _IMPORT_LINE.match(line)
        if match is None:
            continue
        raw_name = match.group(3)
        if len(raw_name) - len(raw_name.lstrip()) > 1:
            continue
        timings.append(
            ModuleTiming(
                module=raw_name.strip(),
                self_microseconds=int(match.group(1)),
                cumulative_microseconds=int(match.group(2)),
            )
        )
    return tuple(timings)


def extras_for_requirements(
    requirements: Sequence[str], is_installed: Callable[[str], bool]
) -> tuple[str, ...]:
    """Extras gated in ``requirements`` whose distributions are all present."""
    grouped: dict[str, list[str]] = {}
    for requirement in requirements:
        marker = _EXTRA_MARKER.search(requirement)
        name = _REQUIREMENT_NAME.match(requirement)
        if marker is None or name is None:
            continue
        grouped.setdefault(marker.group(1), []).append(name.group(1))
    return tuple(
        extra
        for extra, names in sorted(grouped.items())
        if all(is_installed(name) for name in names)
    )


def _is_installed(distribution: str) -> bool:
    try:
        return bool(metadata.version(distribution))
    except metadata.PackageNotFoundError:
        return False


def installed_extras() -> tuple[str, ...]:
    """Extras of this distribution whose requirements are all installed."""
    try:
        requirements = metadata.requires(_DISTRIBUTION) or []
    except metadata.PackageNotFoundError:
        return ()
    return extras_for_requirements(requirements, _is_installed)


def _child_result(stdout: str) -> tuple[int | None, str | None]:
    for line in stdout.splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[0] != "startup-report":
            continue
        rss_kib = int(parts[1]) if parts[1].isdigit() else None
        return rss_kib, parts[2]
    return None, None


def measure(python: str = sys.executable) -> Measurement:
    """Run one fresh-interpreter import-time and RSS measurement."""
    started = time.perf_counter()
    completed = subprocess.run(
        [python, "-X", "importtime", "-c", _CHILD_CODE],
        capture_output=True,
        text=True,
        check=True,
    )
    startup_seconds = time.perf_counter() - started
    rss_kib, python_version = _child_result(completed.stdout)
    return Measurement(
        python_version=python_version or platform.python_version(),
        extras=installed_extras(),
        startup_seconds=startup_seconds,
        rss_kib=rss_kib,
        modules=parse_importtime(completed.stderr),
    )


def _rss_text(rss_kib: int | None) -> str:
    if rss_kib is None:
        return "unavailable"
    return f"{rss_kib} KiB ({rss_kib / 1024:.1f} MiB)"


def report(measurement: Measurement) -> list[str]:
    """The report lines for one measurement."""
    lines = [
        f"python: {measurement.python_version}",
        f"extras: {', '.join(measurement.extras) or '-'}",
        f"boundary: {BOUNDARY}",
        f"startup: {measurement.startup_seconds * 1000:.1f} ms",
        f"rss: {_rss_text(measurement.rss_kib)}",
        "imports (top-level, -X importtime cumulative):",
    ]
    for timing in sorted(
        measurement.modules,
        key=lambda timing: timing.cumulative_microseconds,
        reverse=True,
    ):
        lines.append(
            f"  {timing.cumulative_microseconds / 1000:8.1f} ms  {timing.module}"
        )
    return lines


def main() -> int:
    """Print the measurement, returning nonzero if the child interpreter fails."""
    try:
        measurement = measure()
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"startup report failed: {error}", file=sys.stderr)
        return 1
    for line in report(measurement):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
