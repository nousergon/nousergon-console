"""`nousergon-console deploy`: reconcile this host with the operator's configuration repository.

A thin caller of the shared release puller (`nousergon_lib.host_release`), as Praxis's
`praxis deploy` is: the puller fetches the configuration commit, installs the hash-locked release
it pins, qualifies it as the service user, swaps `current` under a write-ahead activation record,
proves the release live and publishes `nousergon-console_deploy_ok`. This module supplies only the
console's facts: its unit text, its qualification commands and its readiness probe.

The host configuration is one YAML file whose `deploy:` mapping holds every host fact (who runs
the console, where releases live, the release pin). The console's own configuration is the
`config.d/` directory beside it; both are copied into each release.

The worker is `nousergon-console-serve.service`, not the legacy `nousergon-console.service`
that `infrastructure/deploy-on-merge.sh` installs, so the first activation overwrites no unit
file. `nousergon-console-handoff.service` carries the handover with plain systemd semantics:
the worker conflicts with the legacy unit (both bind the same port), the handoff disables the
legacy unit when it starts and re-enables and starts it when it stops. A first-install rollback
disables every unit the release installed (`ReleaseSpec`, `[Install]`-driven), which stops the
handoff and so brings the legacy unit back. The handoff and the conflict go once row C-4 removes
the legacy unit.
"""

from __future__ import annotations

import json
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml
from nousergon_lib import host_release
from nousergon_lib.host_release import HealthObservation, ReleasePin, ReleaseSpec, Run

PRODUCT = "nousergon-console"
#: The release asset holding the host lock. Its home is `[tool.nousergon-release] host-lock` in
#: pyproject.toml, which the installed package cannot read; tests/test_deploy.py holds them equal.
HOST_LOCK = "nousergon-console-host.lock"
# TODO(nousergon-lib#656): use host_release.GITHUB_RELEASE_URL_TEMPLATE once #656 and #657 merge.
RELEASE_URL = "https://github.com/nousergon/{package}/releases/download/v{version}/{asset}"
#: The console's own configuration, beside the host configuration in every release.
CONFIG_DIR = "config.d"

WORKER = "nousergon-console-serve.service"
DEPLOY = "nousergon-console-deploy.service"
TIMER = "nousergon-console-deploy.timer"
HANDOFF = "nousergon-console-handoff.service"
LEGACY = "nousergon-console.service"

#: How often the probe re-reads the served build info while the first index builds.
PROBE_INTERVAL_SECONDS = 5.0
_LOOPBACK = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}


@dataclass(frozen=True)
class Deploy:
    """The host facts in the configuration's `deploy:` mapping."""

    user: str
    group: str
    home: str
    root: str
    python: str
    region: str
    metric_namespace: str
    health_seconds: float
    repository: str
    checkout: str
    config: str
    credential_helper: str | None


def _mapping(value: object, key: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{key}: must be a mapping")
    return cast("dict[str, object]", value)


def _deploy_section(path: Path) -> dict[str, object]:
    raw = cast(object, yaml.safe_load(path.read_text()))
    return _mapping(_mapping(raw, str(path)).get("deploy"), "deploy")


def _text(section: Mapping[str, object], key: str, where: str = "deploy") -> str:
    value = section.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}.{key}: must be a non-empty string")
    return value


def load(path: Path) -> Deploy:
    """The `deploy:` mapping of the host configuration at `path`. A missing or mistyped key raises
    `ValueError` naming the key, never its value."""
    section = _deploy_section(path)
    source = _mapping(section.get("source"), "deploy.source")
    health = section.get("health_seconds")
    if isinstance(health, bool) or not isinstance(health, (int, float)) or health <= 0:
        raise ValueError("deploy.health_seconds: must be a positive number")
    helper = section.get("credential_helper")
    if helper is not None and not (isinstance(helper, str) and helper.startswith("/")):
        raise ValueError("deploy.credential_helper: must be an absolute path")
    config = _text(source, "config", "deploy.source")
    if Path(config).is_absolute() or ".." in Path(config).parts:
        raise ValueError("deploy.source.config: must be relative to the checkout")
    return Deploy(
        user=_text(section, "user"),
        group=_text(section, "group"),
        home=_text(section, "home"),
        root=_text(section, "root"),
        python=_text(section, "python"),
        region=_text(section, "region"),
        metric_namespace=_text(section, "metric_namespace"),
        health_seconds=float(health),
        repository=_text(source, "repository", "deploy.source"),
        checkout=_text(source, "checkout", "deploy.source"),
        config=config,
        credential_helper=helper,
    )


def load_pin(path: Path) -> ReleasePin:
    """`deploy.release` (`{version, lock_sha256}`) and `deploy.staged` of the configuration at
    `path`; the puller reads it from the fetched commit and from each release's own copy."""
    section = _deploy_section(path)
    release = _mapping(section.get("release"), "deploy.release")
    staged = section.get("staged", False)
    if not isinstance(staged, bool):
        raise ValueError("deploy.staged: must be true or false")
    return ReleasePin(
        _text(release, "version", "deploy.release"), _text(release, "lock_sha256", "deploy.release"), staged
    )


def units(deploy: Deploy) -> dict[str, str]:
    """Pure. The worker, the handoff from the legacy unit, and the deploy service and timer, each
    running the configuration in `current`. Memory limits stay in the box budget's drop-in."""
    root, name = deploy.root, Path(deploy.config).name
    current = f"{root}/current"
    console = f"{current}/venv/bin/nousergon-console deploy --config {current}/config/{name}"
    return {
        WORKER: (
            "[Unit]\nDescription=nousergon-console (read-only fleet index)\n"
            "Documentation=https://github.com/nousergon/nousergon-console\n"
            "Wants=network-online.target\n"
            # Both bind the console's port: starting the worker stops the legacy unit first.
            f"After=network-online.target {LEGACY}\nConflicts={LEGACY}\n\n"
            f"[Service]\nType=simple\nUser={deploy.user}\nGroup={deploy.group}\n"
            f"WorkingDirectory={current}/config\n"
            f"Environment=AWS_REGION={deploy.region}\n"
            # Two malloc arenas, not glibc's 8 per core: the build's fetch threads each grew their
            # own arena and freed pages stayed in them (alpha-engine-config-I15010).
            "Environment=MALLOC_ARENA_MAX=2\n"
            f"ExecStart={current}/venv/bin/python -m console serve --config {current}/config/{CONFIG_DIR}\n"
            "Restart=always\nRestartSec=5\n"
            # shared-application-host-policy.md T0-6 / T1-1 / T1-2
            "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=full\nProtectHome=read-only\n"
            # $CACHE_DIRECTORY: the last-good index and finished Step Functions answers survive a
            # restart (console/sf_execution_cache.py, console/index/warm_start.py).
            "CacheDirectory=nousergon-console\n\n"
            "[Install]\nWantedBy=multi-user.target\n"
        ),
        HANDOFF: (
            "[Unit]\nDescription=nousergon-console: the legacy unit stays off while this release is installed\n"
            # Not stopped at shutdown (no implicit Conflicts=shutdown.target), so a reboot never
            # re-enables the legacy unit; only a deliberate stop, such as a rollback, does.
            "DefaultDependencies=no\nAfter=local-fs.target\n\n"
            "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
            f"ExecStart=-/usr/bin/systemctl disable --no-reload {LEGACY}\n"
            f"ExecStop=-/usr/bin/systemctl enable --no-reload {LEGACY}\n"
            f"ExecStop=-/usr/bin/systemctl start --no-block {LEGACY}\n\n"
            "[Install]\nWantedBy=multi-user.target\n"
        ),
        DEPLOY: (
            "[Unit]\nDescription=Reconcile nousergon-console with the operator's configuration repository\n"
            "After=network-online.target\nWants=network-online.target\n\n"
            # The health proof alone waits twice `health_seconds`.
            f"[Service]\nType=oneshot\nExecStart={console}\nTimeoutStartSec=1h\n"
            "CacheDirectory=nousergon-console-deploy\nEnvironment=HOME=/var/cache/nousergon-console-deploy\n"
            "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\nProtectHome=read-only\n"
            f"ReadWritePaths={root} {deploy.checkout} /etc/systemd/system\n"
        ),
        TIMER: (
            "[Unit]\nDescription=Reconcile nousergon-console every five minutes\n\n"
            "[Timer]\nOnBootSec=2min\nOnUnitInactiveSec=5min\nRandomizedDelaySec=30\n\n"
            "[Install]\nWantedBy=timers.target\n"
        ),
    }


class NotReady(RuntimeError):
    """The console did not serve a finished index from a resolvable release in time."""


def _served(url: str) -> dict[str, object]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 -- loopback http
        body = cast(object, json.loads(cast(bytes, response.read())))
    return _mapping(_mapping(body, "response").get("index"), "index")


def probe(
    deploy: Deploy,
    current: Path,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> HealthObservation:
    """Wait, at most `health_seconds`, until the console in `current` serves an index its first
    real build produced (`bootstrap` false, no `last_error`), then report the PID that built it
    and the release's host configuration beside the `config.d/` it was built from. The console
    binds before its first build, so an answered request alone proves nothing."""
    from .config import load_config, serve_settings

    settings = serve_settings(load_config(str(current / "config" / CONFIG_DIR)))
    host = _LOOPBACK.get(settings.bind, settings.bind)
    url = f"http://{f'[{host}]' if ':' in host else host}:{settings.port}/"
    deadline = clock() + deploy.health_seconds
    while True:
        try:
            info = _served(url)
        except (OSError, ValueError):  # not listening yet, or not JSON yet
            info = {}
        if info.get("bootstrap") is False and info.get("last_error") is None and "pid" in info:
            break
        if clock() >= deadline:
            raise NotReady(f"no finished index within {deploy.health_seconds:g}s")
        sleep(PROBE_INTERVAL_SECONDS)
    pid, served = info.get("pid"), info.get("config")
    if not isinstance(pid, int) or not isinstance(served, str) or Path(served).name != CONFIG_DIR:
        raise NotReady("the served index does not name its process and config.d/")
    return HealthObservation(str(pid), str(Path(served).with_name(Path(deploy.config).name)))


def spec(deploy: Deploy) -> ReleaseSpec:
    """The shared puller's spec for this host."""

    def render(release: Path, directory: Path, run: Run) -> None:
        # The staged release renders its own units.
        config = release / "config" / Path(deploy.config).name
        _ = run([str(release / "venv/bin/nousergon-console"), "deploy", "--config", str(config),
                 "--render", str(directory)])

    def qualify(release: Path) -> Sequence[Sequence[str]]:
        python, tree = str(release / "venv/bin/python"), str(release / "config" / CONFIG_DIR)
        return [[python, "-m", "console", "config", "check", tree],
                [python, "-m", "console", "check-namespace", "--config", tree]]

    helper = deploy.credential_helper
    return ReleaseSpec(
        product=PRODUCT,
        user=deploy.user,
        group=deploy.group,
        home=Path(deploy.home),
        root=Path(deploy.root),
        python=deploy.python,
        source_repo=f"https://github.com/{deploy.repository}",
        checkout=Path(deploy.checkout),
        config_path=Path(deploy.config),
        load_pin=load_pin,
        render_units=render,
        qualify_argv=qualify,
        health_probe=lambda current, _run: probe(deploy, current),
        metric_namespace=deploy.metric_namespace,
        metric_region=deploy.region,
        package=PRODUCT,
        lock_asset=HOST_LOCK,
        release_url_template=RELEASE_URL,
        worker_unit=WORKER,
        health_seconds=deploy.health_seconds,
        credential_helper=None if helper is None else (lambda _bin: helper),
    )


def run(config: Path, *, contract: bool = False, alarm: Path | None = None, render: Path | None = None) -> int:
    """`nousergon-console deploy`: reconcile once; `--contract` and `--render` only read."""
    deploy = load(config)
    if contract or alarm is not None:
        return host_release.describe(PRODUCT, deploy.metric_namespace, alarm)
    if render is not None:
        host_release.write_units(render, units(deploy))
        return 0
    return host_release.main(spec(deploy))
