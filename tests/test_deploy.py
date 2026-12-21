"""`nousergon-console deploy` (console/deploy.py): only what the shared puller's own tests
(nousergon-lib tests/test_host_release.py) cannot see, namely the console's units and probe."""
from __future__ import annotations

import os
import socket
import threading
import tomllib
from pathlib import Path

from nousergon_lib.host_release import Deployer, installable

from console import deploy
from console.config import load_config, supervised_index
from console.server.app import serve

ROOT = Path(__file__).resolve().parents[1]


def _host_config(path: Path, *, health_seconds: float = 180) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(
        "deploy:\n  user: svc\n  group: svc\n  home: /home/svc\n  root: /opt/console\n"
        "  python: python3.12\n  region: us-east-1\n  metric_namespace: Test/Infra\n"
        f"  health_seconds: {health_seconds}\n"
        '  release: {"version": "0.1.0", "lock_sha256": "' + "0" * 64 + '"}\n'
        "  source: {repository: example/ops, checkout: /opt/ops, config: console/config.yaml}\n"
    )
    return path


def test_first_install_rollback_brings_the_legacy_unit_back(tmp_path: Path) -> None:
    """The worker and the legacy unit bind one port. Activation must stop the legacy unit before
    the worker starts, and a failed first install, which disables exactly the units the release
    enables, must stop the handoff so its ExecStop restarts the legacy unit."""
    release = tmp_path / "release"
    config = _host_config(release / "config" / "config.yaml")
    host = deploy.load(config)
    host_release_units = deploy.units(host)
    (release / "systemd").mkdir()
    for name, text in host_release_units.items():
        _ = (release / "systemd" / name).write_text(text)

    assert set(installable(release / "systemd")) == {deploy.WORKER, deploy.HANDOFF, deploy.TIMER}
    plan = Deployer(deploy.spec(host)).plan(release)
    assert plan.worker == deploy.WORKER and deploy.HANDOFF in plan.start and deploy.HANDOFF in plan.stop
    worker = host_release_units[deploy.WORKER]
    assert f"Conflicts={deploy.LEGACY}" in worker and deploy.LEGACY in worker.split("After=")[1].split("\n")[0]
    assert f"ExecStop=-/usr/bin/systemctl start --no-block {deploy.LEGACY}" in host_release_units[deploy.HANDOFF]


def test_probe_waits_for_the_first_real_index_and_names_its_release(tmp_path: Path) -> None:
    """The console binds before its first build. A probe that took any answer as ready would let
    an activation pass on a release that never built an index, and one that did not resolve the
    served config could not tell which release the process runs."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    release = tmp_path / "releases" / "abc"
    tree = release / "config" / deploy.CONFIG_DIR
    tree.mkdir(parents=True)
    _ = (tree / "_base.yaml").write_text(f"console: {{bind: 127.0.0.1, port: {port}, refresh_seconds: 3600}}\n")
    host = deploy.load(_host_config(release / "config" / "config.yaml", health_seconds=30))
    current = tmp_path / "current"
    current.symlink_to(release)

    supervisor = supervised_index(load_config(str(tree)), os.path.realpath(current / "config" / deploy.CONFIG_DIR))
    server = serve(supervisor, port=port)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        waits: list[float] = []

        def wait(seconds: float) -> None:  # the first build starts only after one bootstrap answer
            if not waits:
                supervisor.start()
            waits.append(seconds)

        observation = deploy.probe(host, current, sleep=wait)
    finally:
        supervisor.stop()
        server.shutdown()
        server.server_close()
    assert waits, "the probe accepted the bootstrap index"
    assert observation.pid == str(os.getpid())
    assert observation.config == str(release.resolve() / "config" / "config.yaml")


def test_the_lock_asset_is_the_one_the_release_channel_publishes() -> None:
    """A renamed asset in pyproject.toml would make every host deploy fetch a missing file."""
    channel = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["nousergon-release"]
    assert deploy.HOST_LOCK == channel["host-lock"]
    assert "deploy" in channel["extras"]
