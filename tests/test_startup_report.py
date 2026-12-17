"""Tests for the console import-time and startup-memory report."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from console import startup_report

_LINUX = pytest.mark.skipif(
    not Path("/proc/self/status").exists(),
    reason="RSS sampling reads /proc/self/status",
)


def _measurement(rss_kib: int | None = 40 * 1024) -> startup_report.Measurement:
    return startup_report.Measurement(
        python_version="3.12.3",
        extras=("aws", "test"),
        startup_seconds=0.042,
        rss_kib=rss_kib,
        modules=(startup_report.ModuleTiming("console", 900, 1200),),
    )


def test_parse_importtime_keeps_only_top_level_modules() -> None:
    stderr = "\n".join(
        [
            "import time:       100 |        100 | _io",
            "import time:        50 |         50 |   console.adapters",
            "import time:       900 |       1200 | console",
            "not an import line",
        ]
    )

    timings = startup_report.parse_importtime(stderr)

    assert [
        (timing.module, timing.self_microseconds, timing.cumulative_microseconds)
        for timing in timings
    ] == [("_io", 100, 100), ("console", 900, 1200)]


def test_report_identifies_environment_boundary_and_imports() -> None:
    lines = startup_report.report(_measurement())

    assert lines[0] == "python: 3.12.3"
    assert lines[1] == "extras: aws, test"
    assert "import console.__main__" in lines[2]
    assert "immediately after" in lines[2]
    assert lines[3] == "startup: 42.0 ms"
    assert lines[4] == "rss: 40960 KiB (40.0 MiB)"
    assert "1.2 ms" in lines[6]
    assert "console" in lines[6]


def test_report_marks_missing_rss_unavailable() -> None:
    assert "rss: unavailable" in startup_report.report(_measurement(rss_kib=None))


def test_extras_for_requirements_keeps_only_installed_extras() -> None:
    requirements = [
        "boto3>=1.34",
        'pytest>=8.0; extra == "test"',
        'pandas-market-calendars>=4.0; extra == "calendar"',
    ]

    extras = startup_report.extras_for_requirements(
        requirements, lambda name: name == "pytest"
    )

    assert extras == ("test",)


@_LINUX
def test_measure_runs_a_fresh_interpreter() -> None:
    measurement = startup_report.measure()

    assert measurement.startup_seconds > 0
    assert measurement.rss_kib is not None
    assert measurement.rss_kib > 0
    assert measurement.python_version == sys.version.split()[0]
    assert any(timing.module == "console" for timing in measurement.modules)


def test_main_prints_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(startup_report, "measure", _measurement)

    assert startup_report.main() == 0

    captured = capsys.readouterr()
    assert "python: 3.12.3" in captured.out
    assert "rss: 40960 KiB (40.0 MiB)" in captured.out
    assert captured.err == ""


def test_main_reports_measurement_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail() -> startup_report.Measurement:
        raise subprocess.CalledProcessError(1, "python")

    monkeypatch.setattr(startup_report, "measure", fail)

    assert startup_report.main() == 1
    assert "startup report failed" in capsys.readouterr().err
