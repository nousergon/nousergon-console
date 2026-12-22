"""On a failure, attach what systemd had loaded, so a red run on CI can be read without a rerun."""

import subprocess
from collections.abc import Generator

import pytest

UNITS = (
    "nousergon-console-serve.service",
    "nousergon-console-handoff.service",
    "nousergon-console-deploy.service",
    "nousergon-console-deploy.timer",
    "nousergon-console.service",
)
PROPERTIES = "ActiveState,LoadState,FragmentPath,SourcePath,DropInPaths,NeedDaemonReload,UnitFileState"


def _systemd_state() -> str:
    def run(*argv: str) -> str:
        done = subprocess.run(argv, capture_output=True, text=True, check=False)
        return f"$ {' '.join(argv)}\n{done.stdout}{done.stderr}"

    return "\n".join(
        [run("systemctl", "--version")]
        + [run("systemctl", "show", unit, f"--property={PROPERTIES}") for unit in UNITS]
        + [run("sh", "-c", "ls -l /etc/systemd/system/nousergon-console* /etc/systemd/system/*.wants/nousergon-console*")]
        + [run("sh", "-c", "ls -l /opt/nousergon-console /opt/nousergon-console/current/systemd")]
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, pytest.TestReport]:
    outcome = yield
    report = outcome.get_result()
    if report.when == "call" and report.failed:
        report.sections.append(("systemd state at failure", _systemd_state()))
