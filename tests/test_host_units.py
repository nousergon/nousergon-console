"""`nousergon-console units` (console/host_units.py): the unit text host_deploy installs.

What systemd does with these units is tested on real systemd in tests/systemd/.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from nousergon_lib import host_deploy
from nousergon_lib.host_release import Units

from console import host_units

ROOT = Path(__file__).resolve().parents[1]
LEGACY_FILE = ROOT / "infrastructure" / "nousergon-console.service"
WORKER = "nousergon-console-serve.service"
#: Legacy [Service] directives the worker does not carry, and why.
NOT_CARRIED = {
    "ExecStart": "runs the release in current, with its config.d",
    "WorkingDirectory": "the release's config folder, not the old checkout",
    "ReadWritePaths": "only the old checkout, which the worker does not use",
    "MemoryHigh": "the box budget's drop-in owns memory limits",
    "MemoryMax": "the box budget's drop-in owns memory limits",
    "OOMPolicy": "the box budget's drop-in owns memory limits",
}


def host_config(path: Path, *, serve: str = "serve: {aws_region: us-east-1}\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(
        "deploy:\n  product: nousergon-console\n  user: svc\n  group: svc\n  home: /home/svc\n"
        "  root: /opt/nousergon-console\n  python: /usr/bin/python3.12\n  package: nousergon-console\n"
        "  lock_asset: nousergon-console-host.lock\n"
        '  release_url_template: "https://example.invalid/{package}/v{version}/{asset}"\n'
        '  release: {version: "0.0.0", lock_sha256: "' + "0" * 64 + '", staged: true}\n'
        "  source: {repository: example/ops, config: console/config.yaml}\n"
        "  metric: {namespace: Test/Infra, region: us-east-1}\n"
        "  health: {seconds: 420, report: [\"{release}/venv/bin/nousergon-console\", probe]}\n"
        "  workers: [nousergon-console-serve.service]\n  enable: [nousergon-console-deploy.timer]\n"
        '  render: ["{release}/venv/bin/nousergon-console", units, --config, "{release}/config/config.yaml",'
        ' --out, "{units}"]\n'
        + serve
    )
    return path


def _directives(text: str, section: str) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    current = ""
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("["):
            current = line.strip("[]")
        elif current == section:
            key, _, value = line.partition("=")
            pairs.add((key.strip(), value.strip()))
    return pairs


def test_rendered_serve_keeps_every_legacy_hardening_directive(tmp_path: Path) -> None:
    """The worker replaces the legacy unit on the box. A directive it drops (a sandbox setting,
    the user, the malloc arena cap, the cache directory) would silently loosen or change the
    running console at cutover."""
    units = host_units.units(host_config(tmp_path / "config.yaml"))
    legacy = LEGACY_FILE.read_text()
    serve = units[WORKER]
    legacy_service = {(k, v) for k, v in _directives(legacy, "Service") if k not in NOT_CARRIED}
    legacy_service = {(k, "svc" if k in ("User", "Group") else v) for k, v in legacy_service}
    assert legacy_service <= _directives(serve, "Service")
    assert _directives(legacy, "Install") == _directives(serve, "Install")


def test_the_handoff_is_never_enabled_or_restarted_by_host_deploy(tmp_path: Path) -> None:
    """A handoff that host_deploy restarted, or enabled into a target, would run its ExecStopPost
    on every activation and bring the legacy unit back under the worker. Only the worker and the
    timer are declared; every other shipped unit must pass the lib's own check, which refuses one
    with an [Install] section that is not declared."""
    config = host_config(tmp_path / "config.yaml")
    host_units.render(config, tmp_path / "units")
    block = host_deploy.load(config)
    Units(block.workers, block.enable).check(tmp_path / "units")
    assert sorted(p.name for p in (tmp_path / "units").iterdir()) == sorted(
        [WORKER, host_units.HANDOFF, "nousergon-console-deploy.service", "nousergon-console-deploy.timer"])


def test_a_host_config_without_the_console_region_is_refused(tmp_path: Path) -> None:
    """Rendered without AWS_REGION, the worker's AWS clients would fail every source at runtime."""
    with pytest.raises(ValueError, match="serve.aws_region"):
        _ = host_units.units(host_config(tmp_path / "config.yaml", serve=""))
