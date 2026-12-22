"""The console's units on real systemd: one injected-failure test per named failure of the handoff
from the legacy `nousergon-console.service` to the host_deploy worker.

These run only as root on a host whose PID 1 is systemd, with `NOUSERGON_CONSOLE_SYSTEMD_TESTS=1`
(.github/workflows/systemd-units.yml on ubuntu-24.04). They install units into
/etc/systemd/system and a release under /opt/nousergon-console, so never run them on a box.

Stand-ins: the legacy unit runs `python3 -m http.server` on the console's port; the release's
`venv/bin/python` serves build-info JSON on the same port for `-m console serve` and records a run
for `-m nousergon_lib.host_deploy`; its `venv/bin/nousergon-console` is this checkout's real CLI.
The units are the real output of `nousergon-console units`. Converging calls
`host_release.Deployer(spec).converge` and `observe` with the real `run_command`; nothing is
fetched.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from nousergon_lib import host_deploy
from nousergon_lib import host_release
from nousergon_lib.host_release import Activation, Deployer, Displaced, Proof, Unproven, point

from tests.test_host_units import host_config

pytestmark = pytest.mark.skipif(
    os.environ.get("NOUSERGON_CONSOLE_SYSTEMD_TESTS") != "1" or os.geteuid() != 0
    or not Path("/run/systemd/system").is_dir(),
    reason="needs root, systemd as PID 1 and NOUSERGON_CONSOLE_SYSTEMD_TESTS=1",
)

ROOT = Path("/opt/nousergon-console")
UNITS = Path("/etc/systemd/system")
LEGACY = "nousergon-console.service"
SERVE = "nousergon-console-serve.service"
HANDOFF = "nousergon-console-handoff.service"
TIMER = "nousergon-console-deploy.timer"
DEPLOY = "nousergon-console-deploy.service"
PORT = 18080
STANDIN = Path("/opt/nousergon-console-standins/serve.py")
SERVE_STANDIN = """\
import json, os, sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
port, config = int(sys.argv[1]), os.path.realpath(sys.argv[sys.argv.index("--config") + 1])
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"index": {"bootstrap": False, "pid": os.getpid(), "config": config,
                                     "built_at": datetime.now(timezone.utc).isoformat(),
                                     "stale_since": None, "refresh_seconds": 180}}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(body)
HTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""
LEGACY_UNIT = f"""\
[Unit]
Description=legacy console stand-in
[Service]
User=nobody
ExecStart=/usr/bin/python3 -m http.server {PORT} --bind 127.0.0.1
[Install]
WantedBy=multi-user.target
"""


def sh(*argv: str, check: bool = True) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    if check and done.returncode:
        raise AssertionError(f"{argv} exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout.strip()


def state(unit: str, machine: tuple[str, ...] = ()) -> tuple[str, str]:
    """(is-active, is-enabled) as systemctl reports them."""
    return (sh("systemctl", *machine, "is-active", unit, check=False),
            sh("systemctl", *machine, "is-enabled", unit, check=False))


def eventually(condition: Callable[[], bool], seconds: float = 20) -> bool:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.25)
    return True


def stub(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(text)
    path.chmod(0o755)


def build_release(base: Path, port: int) -> Path:
    """A release as host_deploy builds it, under `base`/releases, with stand-in binaries."""
    release = base / "releases" / "r1"
    config = host_config(release / "config" / "config.yaml")
    text = config.read_text().replace("user: svc", "user: nobody").replace("group: svc", "group: nogroup")
    text = text.replace("staged: true", "staged: false").replace(
        "health: {seconds: 420, report: [\"{release}/venv/bin/nousergon-console\", probe]}",
        'health: {seconds: 1, report: ["{release}/venv/bin/nousergon-console", probe, --config-dir,'
        ' "{release}/config/config.d", --release-config, "{release}/config/config.yaml"]}')
    _ = config.write_text(text.replace("/opt/nousergon-console", str(base)))
    tree = release / "config" / "config.d"
    tree.mkdir()
    _ = (tree / "_base.yaml").write_text(f"console: {{bind: 127.0.0.1, port: {port}}}\n")
    _ = (tree / "source.yaml").write_text("{name: source, kind: object-store, enabled: false}\n")
    stub(release / "venv" / "bin" / "python", (
        "#!/bin/sh\n"
        f'case "$*" in *"-m console serve "*) exec /usr/bin/python3 {STANDIN} {port} "$@";; esac\n'
        f'case "$*" in *"-m nousergon_lib.host_deploy "*) echo run >> {base}/deploy-runs; exit 0;; esac\n'
        "exit 2\n"))
    stub(release / "venv" / "bin" / "nousergon-console", f'#!/bin/sh\nexec {sys.executable} -m console "$@"\n')
    stub(STANDIN, SERVE_STANDIN)
    # The real `nousergon-console units`, as host_deploy's `render` runs it.
    _ = sh(sys.executable, "-m", "console", "units", "--config", str(config), "--out", str(release / "systemd"))
    (base / "current").symlink_to(release)
    return release


def reset() -> None:
    for unit in (SERVE, HANDOFF, TIMER, DEPLOY, LEGACY):
        _ = sh("systemctl", "stop", unit, check=False)
    for path in [*UNITS.glob("*.wants/nousergon-console*"), *UNITS.glob("nousergon-console*"),
                 *UNITS.glob("console-test*")]:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    shutil.rmtree(ROOT, ignore_errors=True)
    _ = sh("systemctl", "daemon-reload")
    _ = sh("systemctl", "reset-failed", check=False)


@pytest.fixture
def host() -> Iterator[tuple[Deployer, Path]]:
    """The box before the first activation: legacy enabled and serving, a release built."""
    reset()
    _ = (UNITS / LEGACY).write_text(LEGACY_UNIT)
    _ = sh("systemctl", "daemon-reload")
    _ = sh("systemctl", "enable", "--now", LEGACY)
    release = build_release(ROOT, PORT)
    spec = host_deploy.spec(host_deploy.load(release / "config" / "config.yaml"))
    try:
        yield Deployer(spec), release
    finally:
        reset()


def test_the_rendered_units_pass_systemd_analyze_verify(host: tuple[Deployer, Path]) -> None:
    """F11's second half: a unit systemd cannot load would fail the activation on the box."""
    _, release = host
    _ = sh("systemd-analyze", "verify", *(str(p) for p in sorted((release / "systemd").iterdir())))


def test_with_both_enabled_the_boot_transaction_starts_serve_not_legacy(host: tuple[Deployer, Path]) -> None:
    """F1: a run that died after `enable` (S7) and a reboot leave both units enabled."""
    deployer, release = host
    deployer.converge(release, Displaced())
    _ = sh("systemctl", "stop", HANDOFF)  # serve first, then ExecStopPost enables and starts legacy
    assert eventually(lambda: state(LEGACY) == ("active", "enabled"))
    _ = sh("systemctl", "stop", LEGACY)
    assert state(SERVE) == ("inactive", "enabled")
    # One transaction that wants both, as multi-user.target does at boot through WantedBy=.
    _ = (UNITS / "console-test-boot.target").write_text(f"[Unit]\nWants={LEGACY} {SERVE}\n")
    _ = sh("systemctl", "daemon-reload")
    _ = sh("systemctl", "start", "console-test-boot.target")
    assert eventually(lambda: state(SERVE)[0] == "active")
    assert state(LEGACY) == ("inactive", "disabled")
    assert state(HANDOFF)[0] == "active"


def test_converging_to_nothing_brings_the_legacy_unit_back_enabled_and_serving(
    host: tuple[Deployer, Path],
) -> None:
    """F2: a first-install rollback, or `staged: true` on an installed host."""
    deployer, release = host
    deployer.converge(release, Displaced())
    assert eventually(lambda: state(SERVE)[0] == "active")
    assert state(LEGACY) == ("inactive", "disabled")
    deployer.converge(None, Displaced())
    (ROOT / "current").unlink()  # host_release.restore's order after a first install
    assert eventually(lambda: state(LEGACY) == ("active", "enabled"))
    assert not [p for p in UNITS.rglob("nousergon-console-*") if p.is_symlink()]
    assert state(SERVE)[0] == "inactive"


def test_restarting_serve_twice_never_starts_legacy(host: tuple[Deployer, Path]) -> None:
    """F4: host_deploy restarts the worker on every activation; the handoff must not re-run."""
    deployer, release = host
    deployer.converge(release, Displaced())
    first = sh("systemctl", "show", HANDOFF, "--property=InvocationID", "--value")
    for _ in range(2):
        _ = sh("systemctl", "restart", SERVE)
        time.sleep(1)
        assert state(LEGACY) == ("inactive", "disabled")
    assert sh("systemctl", "show", HANDOFF, "--property=InvocationID", "--value") == first
    assert state(SERVE)[0] == "active"


#: nousergon-lib PR 657 at 902fcae: `Deployer.observe` asks systemd for every enabled unit's
#: MainPID, which a timer does not have, so it raises for any release whose `enable` names a
#: timer, as this one must. Strict: these turn red the day the lib proves a timer.
LIB_CANNOT_PROVE_A_TIMER = pytest.mark.xfail(
    raises=Unproven, strict=True,
    reason="nousergon-lib#657 observe: 'nousergon-console-deploy.timer: systemd reports no MainPID'")


@LIB_CANNOT_PROVE_A_TIMER
def test_host_deploy_proves_a_converged_release_that_enables_the_deploy_timer(
    host: tuple[Deployer, Path],
) -> None:
    """Every activation and every timer pass ends in `observe`; a release it cannot prove is
    rolled back, so the console could never be activated."""
    deployer, release = host
    deployer.converge(release, Displaced())
    assert eventually(lambda: state(SERVE)[0] == "active")
    _ = deployer.observe(release)


def test_starting_legacy_under_serve_turns_the_run_red(host: tuple[Deployer, Path]) -> None:
    """F5: the legacy deployer (deploy-on-merge.sh) restarts legacy after the cutover. `observe`
    checks the worker before the timer, so this holds despite LIB_CANNOT_PROVE_A_TIMER."""
    deployer, release = host
    deployer.converge(release, Displaced())
    assert eventually(lambda: state(SERVE)[0] == "active")
    _ = sh("systemctl", "start", LEGACY)
    assert eventually(lambda: state(SERVE)[0] != "active")
    with pytest.raises(Unproven) as raised:
        _ = deployer.observe(release)
    assert raised.value.program == SERVE


def test_a_failing_handoff_keeps_serve_down_and_the_run_red(host: tuple[Deployer, Path]) -> None:
    """F6: the handoff cannot disable legacy. A second enablement link in an immutable directory
    makes `systemctl disable` fail, as a read-only or damaged unit directory would."""
    deployer, release = host
    wants = UNITS / "console-test-pin.target.wants"
    wants.mkdir()
    (wants / LEGACY).symlink_to(UNITS / LEGACY)
    _ = sh("chattr", "+i", str(wants))
    try:
        with pytest.raises(Exception):  # noqa: B017 -- `systemctl restart` of the worker fails
            deployer.converge(release, Displaced())
        assert state(HANDOFF)[0] == "failed"
        assert eventually(lambda: state(LEGACY) == ("active", "enabled"))
        assert state(SERVE)[0] != "active"
    finally:
        _ = sh("chattr", "-i", str(wants))


STEPS = ("record written", "current swapped", "units converged", "worker restarted twice")


@pytest.mark.xfail(raises=AssertionError, strict=True,
                   reason="settle ends in observe; see LIB_CANNOT_PROVE_A_TIMER")
@pytest.mark.parametrize("died_after", STEPS)
def test_an_activation_that_died_after_any_step_converges_on_the_rerun(
    host: tuple[Deployer, Path], died_after: str,
) -> None:
    """1c: host_deploy reruns an open activation record from the top (`settle`). Whatever step a
    first install died after, the rerun must end with the worker proven, legacy off and the record
    closed, and a second rerun must change nothing."""
    deployer, release = host
    (ROOT / "current").unlink()  # the host before the activation: no current link
    record = Activation(release, None, None, "2026-12-22T00:00:00Z")
    record.write(ROOT)
    if STEPS.index(died_after) >= 1:
        point(ROOT / "current", release)
    if STEPS.index(died_after) >= 2:
        deployer.converge(release, Displaced())
    if STEPS.index(died_after) >= 3:
        _ = sh("systemctl", "restart", SERVE)
        _ = sh("systemctl", "restart", SERVE)
    assert Activation.read(ROOT) is not None
    assert deployer.settle(Activation.read(ROOT) or record)
    assert Activation.read(ROOT) is None
    proven = Proof.read(ROOT)
    assert proven is not None and proven.release == release.name
    assert state(LEGACY) == ("inactive", "disabled")
    assert deployer.tend(release) == ""  # the next timer pass: nothing drifted, nothing to report


def test_a_deploy_that_cannot_complete_publishes_an_error_never_ok(
    host: tuple[Deployer, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1d: a run that fails publishes `error`, so the deploy-ok metric is 0 (host_release.publisher
    writes int(status == "ok")), and the run exits non-zero. The source here cannot be fetched."""
    deployer, _release = host
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    published: list[tuple[str, str]] = []
    code = host_release.main(deployer.spec, publish=lambda status, summary: published.append((status, summary)),
                             deployer=deployer, lock_wait=5)
    assert code == 1
    assert published == [("error", "deploy failed: CommandFailed")]


MACHINE = "nousergon-console-test"


def _nspawn_boot(rootfs: Path) -> subprocess.Popen[bytes]:
    booted = subprocess.Popen(
        ["systemd-nspawn", "--quiet", "--boot", "--console=passive", f"--machine={MACHINE}", "-D", str(rootfs)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    machine = ("-M", MACHINE)
    assert eventually(
        lambda: sh("systemctl", *machine, "is-system-running", check=False) in ("running", "degraded"), 120), \
        "the container did not boot"
    return booted


def _nspawn_poweroff(booted: subprocess.Popen[bytes]) -> None:
    _ = sh("machinectl", "poweroff", MACHINE)
    assert booted.wait(timeout=120) == 0


def test_a_reboot_with_the_handoff_active_keeps_legacy_disabled(tmp_path: Path) -> None:
    """F3: a real shutdown and boot under systemd-nspawn. Were the handoff stopped at shutdown, its
    ExecStopPost would re-enable legacy on disk. The deploy timer must also fire after the boot."""
    rootfs = Path(os.environ.get("NOUSERGON_CONSOLE_ROOTFS", "/var/lib/machines/nousergon-console-test"))
    if not (rootfs / "usr/lib/systemd/systemd").exists():
        pytest.fail(f"no bootable rootfs at {rootfs}: the workflow builds it with debootstrap")
    base = rootfs / ROOT.relative_to("/")
    shutil.rmtree(base, ignore_errors=True)
    # Inside the container the release is at ROOT; on the host it is under the rootfs.
    release = build_release(base, PORT + 1)
    stub(rootfs / STANDIN.relative_to("/"), SERVE_STANDIN)
    (base / "current").unlink()
    (base / "current").symlink_to(ROOT / "releases" / release.name)
    for path in release.rglob("*"):
        if path.is_file() and not path.is_symlink():
            _ = path.write_text(path.read_text().replace(str(base), str(ROOT)))
    # The container has no console package: its CLI stub cannot run, and the probe is not needed.
    etc = rootfs / "etc/systemd/system"
    _ = (etc / LEGACY).write_text(LEGACY_UNIT.replace(str(PORT), str(PORT + 1)))
    for name in (SERVE, HANDOFF, TIMER, DEPLOY):  # what converge links (S7)
        (etc / name).unlink(missing_ok=True)
        (etc / name).symlink_to(ROOT / "current" / "systemd" / name)
    _ = sh("systemctl", f"--root={rootfs}", "enable", LEGACY)
    # What `systemctl enable` makes for a linked unit: a link to the release it resolved.
    for target, name in (("multi-user.target", SERVE), ("timers.target", TIMER)):
        wants = etc / f"{target}.wants"
        wants.mkdir(exist_ok=True)
        (wants / name).unlink(missing_ok=True)
        (wants / name).symlink_to(ROOT / "releases" / release.name / "systemd" / name)

    machine = ("-M", MACHINE)
    booted = _nspawn_boot(rootfs)
    try:
        assert eventually(lambda: state(SERVE, machine)[0] == "active", 60)
        assert state(LEGACY, machine) == ("inactive", "disabled")
        assert state(HANDOFF, machine)[0] == "active"
    finally:
        _nspawn_poweroff(booted)
    assert sh("systemctl", f"--root={rootfs}", "is-enabled", LEGACY, check=False) == "disabled"

    runs = base / "deploy-runs"
    runs.unlink(missing_ok=True)
    booted = _nspawn_boot(rootfs)
    try:
        assert eventually(lambda: state(SERVE, machine)[0] == "active", 60)
        assert state(LEGACY, machine) == ("inactive", "disabled")
        assert state(TIMER, machine)[0] == "active"
        assert sh("systemctl", *machine, "show", TIMER, "--property=NextElapseUSecMonotonic",
                  "--value") not in ("", "infinity", "0")
        # OnBootSec=2min plus RandomizedDelaySec=30.
        assert eventually(runs.exists, 200), "the deploy timer did not run after the reboot"
    finally:
        _nspawn_poweroff(booted)
