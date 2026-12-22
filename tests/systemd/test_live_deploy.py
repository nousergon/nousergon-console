"""The real `python -m nousergon_lib.host_deploy deploy` on an empty host, on real systemd, installing
this checkout from a hash lock of local wheels with real pip and running the real console.

The rehearsal for rubric lines 1c, 1d and 2b: the first run is the ordinary `deploy` from a copy
of the file; a deployer SIGKILLed before each host command it runs is completed by the next run;
a release that cannot serve is rolled back and published as an error, with the deploy-ok metric 0.
The envelope and metric go to moto, not AWS. Git reads a local repository in place of the GitHub
one the section names (`url.<local>.insteadOf`), exactly as the lib's own live tests do.

Not covered: the GitHub fetch with the box App, a published release asset (the lock is read from
the checkout, `lock_path`), real CloudWatch and S3, systemd 252, and the box. The timer-started
`nousergon-console-deploy.service` runs `/usr/bin/true` through a runtime drop-in here, because its
real run would fetch from GitHub and publish to AWS; F3 shows the timer fires after a boot.

Runs only with `NOUSERGON_CONSOLE_SYSTEMD_TESTS=1` and `NOUSERGON_CONSOLE_WHEELS` (a directory of
this checkout's wheel and every dependency's), as root on a throwaway machine.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest
import yaml
from nousergon_lib import fleet_check_result, host_deploy, host_release

from console import host_units
from tests.systemd.test_handoff import (
    DEPLOY, DROP_INS, HANDOFF, LEGACY, LEGACY_UNIT, NOBODY_GROUP, PORT, ROOT, SERVE, TIMER, UNITS, eventually, reset,
    sh, state,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("NOUSERGON_CONSOLE_SYSTEMD_TESTS") != "1" or os.geteuid() != 0
    or not Path("/run/systemd/system").is_dir() or not os.environ.get("NOUSERGON_CONSOLE_WHEELS"),
    reason="needs root, systemd as PID 1, NOUSERGON_CONSOLE_SYSTEMD_TESTS=1 and NOUSERGON_CONSOLE_WHEELS",
)

REGION = "us-east-1"
NAMESPACE = "Example/Infra"
CONSOLE = "{release}/venv/bin/nousergon-console"


@pytest.fixture(scope="session")
def lock() -> str:
    """This checkout and its dependencies as a hash lock of local wheels."""
    wheels = sorted(Path(os.environ["NOUSERGON_CONSOLE_WHEELS"]).glob("*.whl"))
    assert any(w.name.startswith("nousergon_console-") for w in wheels)
    return "".join(
        f"{w.name.split('-')[0]} @ {w.as_uri()} --hash=sha256:{sh('sha256sum', str(w)).split()[0]}\n" for w in wheels)


class Host:
    """A configuration repository with the console's folder, and the box's legacy unit serving."""

    def __init__(self, tmp_path: Path, lock: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.source, self.lock, self.version, self.bind = tmp_path / "source", lock, 0, "127.0.0.1"
        _ = sh("git", "init", "--quiet", "--initial-branch=main", str(self.source))
        for name, value in {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.{self.source}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/example/ops.git",
            "FLEET_CHECK_RESULT_ALLOW_TEST_WRITES": "1",
            "AWS_ACCESS_KEY_ID": "example",
            "AWS_SECRET_ACCESS_KEY": "example",
            "AWS_DEFAULT_REGION": REGION,
        }.items():
            monkeypatch.setenv(name, value)

    @property
    def config(self) -> Path:
        return self.source / "console" / "config.yaml"

    def commit(self) -> Path:
        """Commit the console's folder; the release it will become."""
        self.version += 1
        folder = self.source / "console"
        (folder / "config.d").mkdir(parents=True, exist_ok=True)
        _ = (folder / "config.d" / "_base.yaml").write_text(f"console: {{bind: {self.bind}, port: {PORT}}}\n")
        _ = (folder / "config.d" / "source.yaml").write_text("{name: source, kind: object-store, enabled: false}\n")
        _ = (folder / "host.lock").write_text(self.lock)
        section = {
            "product": "nousergon-console", "user": "nobody", "group": NOBODY_GROUP, "home": "/tmp",
            "root": str(ROOT), "python": sys.executable,
            "release": {"version": f"0.0.{self.version}", "lock_sha256": sh("sha256sum", str(folder / "host.lock"))[:64]},
            "source": {"repository": "example/ops", "config": "console/config.yaml"},
            "lock_path": "console/host.lock",
            "metric": {"namespace": NAMESPACE, "region": REGION},
            "health": {"seconds": 10, "report": [CONSOLE, "probe", "--config-dir", "{release}/config/config.d",
                                                 "--release-config", "{release}/config/config.yaml"]},
            "workers": [SERVE], "enable": [TIMER],
            "render": [CONSOLE, "units", "--config", "{release}/config/config.yaml", "--out", "{units}"],
            "qualify": [[CONSOLE, "qualify", "--release", "{release}"]],
        }
        _ = self.config.write_text(yaml.safe_dump({"deploy": section, "serve": {"aws_region": REGION}}))
        git = ("git", "-C", str(self.source), "-c", "user.name=example", "-c", "user.email=example@example.invalid")
        _ = sh(*git, "add", "--all")
        _ = sh(*git, "commit", "--quiet", "--no-gpg-sign", "--message", str(self.version))
        return ROOT / "releases" / sh(*git, "rev-parse", "HEAD:console")

    def deploy(self) -> tuple[str, float]:
        """One run of the real command and publisher: the envelope status and the deploy-ok value."""
        from moto import mock_aws

        with mock_aws():
            import boto3

            s3 = boto3.client("s3")
            _ = s3.create_bucket(Bucket=fleet_check_result.RESEARCH_BUCKET)
            code = host_deploy.main(["--config", str(self.config), "deploy"])
            key = fleet_check_result.key_for("nousergon-console_deploy")
            status = json.loads(s3.get_object(Bucket=fleet_check_result.RESEARCH_BUCKET, Key=key)["Body"].read())["status"]
            metric = boto3.client("cloudwatch", region_name=REGION).get_metric_data(
                MetricDataQueries=[{"Id": "ok", "MetricStat": {"Metric": {
                    "Namespace": NAMESPACE, "MetricName": "nousergon-console_deploy_ok"}, "Period": 60, "Stat": "Sum"}}],
                StartTime=0, EndTime=2**31)["MetricDataResults"][0]["Values"]
        assert code == (0 if status == "ok" else 1)
        assert len(metric) == 1
        return status, metric[0]

    def killed_before(self, command: str) -> None:
        """One run that SIGKILL ends just before it runs a command containing `command`."""

        def run(argv: Sequence[str]) -> str:
            if command in " ".join(argv):
                os.kill(os.getpid(), signal.SIGKILL)
            return host_release.run_command(argv)

        spec = host_deploy.spec(host_deploy.load(self.config))
        arguments = {"publish": lambda *_: None, "deployer": host_release.Deployer(spec, run=run)}
        child = multiprocessing.get_context("fork").Process(target=host_release.main, args=(spec,), kwargs=arguments)
        child.start()
        child.join()
        assert child.exitcode == -signal.SIGKILL, f"the run never reached {command!r}"

    def assert_serves(self, release: Path) -> None:
        """The worker runs `release`'s console, from its own unit file; legacy is off; nothing is open."""
        assert state(SERVE)[0] == "active" and state(LEGACY) == ("inactive", "disabled")
        fragment = sh("systemctl", "show", SERVE, "--property=FragmentPath", "--value")
        assert Path(fragment).resolve() == release / "systemd" / SERVE
        assert (ROOT / "current").resolve() == release
        assert not host_release.Activation.path(ROOT).exists()
        report = json.loads(sh(str(release / "venv/bin/nousergon-console"), "probe", "--config-dir",
                               str(release / "config/config.d"), "--release-config", str(release / "config/config.yaml")))
        assert report["pid"] == int(sh("systemctl", "show", SERVE, "--property=MainPID", "--value"))
        # What the dashboard box's admission reads: each unit's loaded caps are its own file's, finite
        # and reloaded, so the box admits it with no budget drop-in.
        for unit, key in ((SERVE, "serve"), (HANDOFF, "handoff"), (DEPLOY, "deploy")):
            shown = dict(line.split("=", 1) for line in sh(
                "systemctl", "show", unit, "--property=MemoryHigh,MemoryMax,NeedDaemonReload").splitlines())
            high, maximum = (int(size[:-1]) * 1024**2 for size in host_units.CAPS[key])
            assert shown == {"MemoryHigh": str(high), "MemoryMax": str(maximum), "NeedDaemonReload": "no"}, unit


@pytest.fixture
def live(tmp_path: Path, lock: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Host]:
    """An empty host: no deploy root and no console units, the legacy unit enabled and serving."""
    reset()
    shutil.rmtree(ROOT, ignore_errors=True)  # reset keeps the venvs; an empty host has none
    _ = (UNITS / LEGACY).write_text(LEGACY_UNIT)
    DROP_INS.mkdir(parents=True)
    _ = (DROP_INS / "no-fetch.conf").write_text("[Service]\nExecStart=\nExecStart=/usr/bin/true\n")
    _ = sh("systemctl", "daemon-reload")
    _ = sh("systemctl", "enable", "--now", LEGACY)
    try:
        yield Host(tmp_path, lock, monkeypatch)
    finally:
        reset()


def test_the_first_deploy_on_an_empty_host_is_the_ordinary_deploy_and_a_rerun_changes_nothing(live: Host) -> None:
    """2b/1c: no separate bootstrap. The same `deploy`, from a copy of the file, creates the root,
    the checkout, the venv and the release, cuts over from legacy and publishes ok; a second run
    restarts nothing."""
    assert not (ROOT / "current").exists()
    release = live.commit()
    assert live.deploy() == ("ok", 1.0)
    live.assert_serves(release)
    before = sh("systemctl", "show", SERVE, "--property=InvocationID", "--value")
    assert live.deploy() == ("ok", 1.0)
    assert sh("systemctl", "show", SERVE, "--property=InvocationID", "--value") == before


#: The host commands of one run, in order: before the activation record (fetch, venv, qualify)
#: and inside it (links, enable, worker restart, health probe).
COMMANDS = ("git -C", " -m venv ", "setpriv", "systemctl daemon-reload", "systemctl enable",
            "systemctl restart", " probe ")


@pytest.mark.parametrize("command", COMMANDS)
def test_a_first_deploy_killed_before_any_step_is_completed_by_the_next_run(live: Host, command: str) -> None:
    """1c: a deployer that dies at any step of a first install leaves a host the next run finishes."""
    release = live.commit()
    live.killed_before(command)
    assert live.deploy() == ("ok", 1.0)
    live.assert_serves(release)


@pytest.mark.parametrize("command", ("systemctl restart", " probe "))
def test_an_upgrade_killed_mid_activation_is_completed_by_the_next_run(live: Host, command: str) -> None:
    """1c: the same on an upgrade, where the record's origin is the running release."""
    _ = live.commit()
    assert live.deploy()[0] == "ok"
    release = live.commit()
    live.killed_before(command)
    assert live.deploy() == ("ok", 1.0)
    live.assert_serves(release)


def test_a_release_that_cannot_serve_is_rolled_back_and_published_as_an_error(live: Host) -> None:
    """1a/1d: a release whose console cannot bind passes qualification; the activation fails, the
    running release is restored, and every run publishes error with deploy-ok 0, never ok."""
    running = live.commit()
    assert live.deploy() == ("ok", 1.0)
    live.bind = "192.0.2.1"  # TEST-NET-1: never a local address, so serve cannot bind
    held = live.commit()
    for _ in range(2):
        assert live.deploy() == ("error", 0.0)
        assert eventually(lambda: state(SERVE)[0] == "active")
        live.assert_serves(running)
    assert (held / ".held").exists()
    assert subprocess.run(["systemctl", "is-enabled", LEGACY], capture_output=True, text=True).stdout.strip() == "disabled"
