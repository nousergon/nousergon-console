"""`nousergon-console units`: the systemd units `nousergon_lib.host_deploy` installs for the console.

The host configuration's `deploy:` section is read with the lib's own loader, so this module
holds no second schema. Each unit runs the release `<root>/current` names. The worker and the
deploy timer are the ones the section declares (`workers`, `enable`); the deploy service is the
timer's own unit (systemd.timer(5)) and the handoff is only linked, never enabled.

The handoff keeps the legacy `nousergon-console.service` off while the worker is installed. It is
not a worker, because a worker is restarted on every activation and a restart would stop the
handoff and so bring the legacy unit back; nor is it in `enable`, which takes only timers, paths
and sockets. The worker pulls it in with `Requires=` and `After=`:

- its `ExecStart=` disables the legacy unit, with no `-`, so a failed disable fails the handoff
  and, through `Requires=`, the worker, which turns the deploy run red;
- its `ExecStopPost=` lines re-enable and start the legacy unit. They run when the handoff is
  stopped (a rollback, or `staged: true`, which stops the worker first) and also when its start
  failed (systemd.service(5));
- `DefaultDependencies=no` keeps it from being stopped at shutdown, so a reboot runs neither;
- `ConditionPathExists=` makes it a no-op once the legacy unit file is deleted.

The handoff and the worker's `Conflicts=`/`After=`/`Requires=` on it leave in a release made after
the legacy unit file is deleted and systemd reloaded (row C-4), with its own injected-failure test.
"""

from __future__ import annotations

from pathlib import Path
from typing import cast

from nousergon_lib import host_deploy, host_release
from nousergon_lib.yaml_strict import safe_load_unique

#: The unit the console ran under before host_deploy; `infrastructure/deploy-on-merge.sh` installs it.
LEGACY = "nousergon-console.service"
HANDOFF = "nousergon-console-handoff.service"
#: The console's own configuration, beside the host configuration in every release.
CONFIG_DIR = "config.d"
UNIT_DIR = "/etc/systemd/system"
#: Time a deploy run may need beyond waiting for the lock and the two health windows: the fetch,
#: a venv built from the lock, the render and the qualification.
BUILD_SECONDS = 1800


def _aws_region(config: Path) -> str:
    """`serve.aws_region`, the region the worker's AWS clients use; the console's own section."""
    document = safe_load_unique(config.read_text(encoding="utf-8"))
    serve = cast("dict[str, object]", document).get("serve") if isinstance(document, dict) else None
    region = cast("dict[str, object]", serve).get("aws_region") if isinstance(serve, dict) else None
    if not isinstance(region, str) or not region:
        raise ValueError(f"{config.name}: serve.aws_region must be a non-empty string")
    return region


def _one(declared: tuple[str, ...], key: str, suffix: str) -> str:
    if len(declared) != 1 or not declared[0].endswith(suffix):
        raise ValueError(f"deploy.{key} must name exactly one {suffix} unit")
    return declared[0]


def units(config: Path) -> dict[str, str]:
    """The four unit files, by name, for the host configuration at `config`."""
    block = host_deploy.load(config)
    worker = _one(block.workers, "workers", ".service")
    timer = _one(block.enable, "enable", ".timer")
    deploy = timer.removesuffix(".timer") + ".service"
    current = f"{block.root}/current"
    name = block.source.config.name
    timeout = int(host_release.LOCK_WAIT_SECONDS + 2 * block.health.seconds + BUILD_SECONDS)
    return {
        worker: (
            "[Unit]\nDescription=nousergon-console (read-only fleet index)\n"
            "Documentation=https://github.com/nousergon/nousergon-console\n"
            "Wants=network-online.target\n"
            # Both bind the console's port: starting the worker stops the legacy unit first.
            f"After=network-online.target {LEGACY} {HANDOFF}\n"
            f"Requires={HANDOFF}\nConflicts={LEGACY}\n\n"
            f"[Service]\nType=simple\nUser={block.user}\nGroup={block.group}\n"
            f"WorkingDirectory={current}/config\n"
            f"Environment=AWS_REGION={_aws_region(config)}\n"
            # Two malloc arenas, not glibc's 8 per core: the build's fetch threads each grew their
            # own arena and freed pages stayed in them (alpha-engine-config-I15010).
            "Environment=MALLOC_ARENA_MAX=2\n"
            f"ExecStart={current}/venv/bin/python -m console serve --config {current}/config/{CONFIG_DIR}\n"
            "Restart=always\nRestartSec=5\n"
            # shared-application-host-policy.md T0-6 / T1-1 / T1-2
            "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=full\nProtectHome=read-only\n"
            # $CACHE_DIRECTORY, the legacy unit's too: the last-good index and finished Step
            # Functions answers survive the switch (console/index/warm_start.py). Memory limits
            # stay in the box budget's drop-in.
            "CacheDirectory=nousergon-console\n\n"
            "[Install]\nWantedBy=multi-user.target\n"
        ),
        HANDOFF: (
            "[Unit]\nDescription=nousergon-console: the legacy unit stays off while the worker is installed\n"
            "DefaultDependencies=no\nAfter=local-fs.target\n"
            f"ConditionPathExists={UNIT_DIR}/{LEGACY}\n\n"
            "[Service]\nType=oneshot\nRemainAfterExit=yes\n"
            # With the reload: on systemd 255 (not 252) an unreloaded unit-file change marks every unit
            # NeedDaemonReload=yes, which host_release.observe reads as the release's file not loaded.
            f"ExecStart=/usr/bin/systemctl disable {LEGACY}\n"
            f"ExecStopPost=-/usr/bin/systemctl enable --no-reload {LEGACY}\n"
            f"ExecStopPost=-/usr/bin/systemctl start --no-block {LEGACY}\n"
        ),
        deploy: (
            "[Unit]\nDescription=Reconcile nousergon-console with its configuration repository\n"
            "Wants=network-online.target\nAfter=network-online.target\n\n"
            "[Service]\nType=oneshot\n"
            f"ExecStart={current}/venv/bin/python -I -m nousergon_lib.host_deploy"
            f" --config {current}/config/{name} deploy\n"
            # Longer than a run that waits out the host lock and then proves a release.
            f"TimeoutStartSec={timeout}\n"
            f"CacheDirectory={block.product}-deploy\nEnvironment=HOME=/var/cache/{block.product}-deploy\n"
            "NoNewPrivileges=yes\nPrivateTmp=yes\nProtectSystem=strict\nProtectHome=read-only\n"
            f"ReadWritePaths={block.root} {UNIT_DIR}\n"
        ),
        timer: (
            "[Unit]\nDescription=Reconcile nousergon-console on a schedule\n\n"
            # OnUnitInactiveSec counts from the last run's end, so runs never stack.
            "[Timer]\nOnBootSec=2min\nOnUnitInactiveSec=5min\nRandomizedDelaySec=30\n\n"
            "[Install]\nWantedBy=timers.target\n"
        ),
    }


def render(config: Path, out: Path) -> None:
    """`nousergon-console units --config FILE --out DIR`: host_deploy's `render` command."""
    host_release.write_units(out, units(config))
