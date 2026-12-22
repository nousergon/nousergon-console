"""`nousergon-console probe`: whether the console serves a finished index built from one release.

`nousergon_lib.host_deploy` runs it as the section's `health.report` after each health window of
an activation and on every timer pass. It reads the served index once and prints
`{"pid": <the process that built it>, "release": <the release's host configuration>}`; the lib
compares the pid with the worker's main PID and the release with the one `current` names.

Ready means all of: `bootstrap` is false (a real build finished in this process; a warm-start or
not-yet-built index says true), `pid` is an int, the served `config` is this release's
`config.d/`, and the index has not been failing to rebuild for longer than twice its
`refresh_seconds` (`stale_since`). `last_error` alone is not read: it is set by one failed
rebuild while the previous good index is still served.

Anything else exits 1 with nothing on stdout and only the exception's class name on stderr, never
a value from the response. The read has a hard deadline, because the lib waits on its command
without one.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import urllib.request
from datetime import datetime, timezone
from types import FrameType
from typing import cast

from .config import load_config, serve_settings
from .render.json import dumps

#: The whole probe, connect to verdict.
DEADLINE_SECONDS = 30
#: One socket operation.
READ_TIMEOUT_SECONDS = 10.0
#: How long a failing rebuild may go on before the console is not ready.
STALE_REFRESHES = 2
_LOOPBACK = {"0.0.0.0": "127.0.0.1", "::": "::1", "": "127.0.0.1"}


class NotReady(Exception):
    """The served index is not a finished one from this release."""


def _expired(_signum: int, _frame: FrameType | None) -> None:
    raise TimeoutError


def _served(url: str) -> dict[str, object]:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=READ_TIMEOUT_SECONDS) as response:  # noqa: S310 -- loopback http
        body = cast(object, json.loads(cast(bytes, response.read())))
    index = cast("dict[str, object]", body).get("index") if isinstance(body, dict) else None
    if not isinstance(index, dict):
        raise NotReady
    return cast("dict[str, object]", index)


def ready_pid(index: dict[str, object], config_dir: str, now: datetime) -> int:
    """The pid that built `index`, when it is ready by the rule above; else `NotReady`."""
    pid = index.get("pid")
    if index.get("bootstrap") is not False or not isinstance(pid, int) or isinstance(pid, bool):
        raise NotReady
    if index.get("config") != os.path.realpath(config_dir):
        raise NotReady
    stale_since, refresh = index.get("stale_since"), index.get("refresh_seconds")
    if stale_since is not None:
        if not isinstance(stale_since, str) or isinstance(refresh, bool) or not isinstance(refresh, (int, float)):
            raise NotReady
        since = datetime.fromisoformat(stale_since.replace("Z", "+00:00"))
        if since.tzinfo is None or (now - since).total_seconds() > STALE_REFRESHES * refresh:
            raise NotReady
    return pid


def main(config_dir: str, release_config: str) -> int:
    previous = signal.signal(signal.SIGALRM, _expired)
    _ = signal.alarm(DEADLINE_SECONDS)
    logging.disable(logging.CRITICAL)  # the config loader's warnings would name config keys on stderr
    try:
        settings = serve_settings(load_config(config_dir))
        host = _LOOPBACK.get(settings.bind, settings.bind)
        url = f"http://{f'[{host}]' if ':' in host else host}:{settings.port}/"
        pid = ready_pid(_served(url), config_dir, datetime.now(timezone.utc))
    except Exception as failure:  # noqa: BLE001 -- every failure is "not ready", named by class only
        print(type(failure).__name__, file=sys.stderr)
        return 1
    finally:
        logging.disable(logging.NOTSET)
        _ = signal.alarm(0)
        _ = signal.signal(signal.SIGALRM, previous)
    print(dumps({"pid": pid, "release": release_config}))
    return 0
