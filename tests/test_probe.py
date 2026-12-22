"""`nousergon-console probe` (console/probe.py) against a real loopback HTTP server.

host_deploy proves a release with this probe: a probe that accepted an unready or foreign answer
would close an activation, or keep a run green, on a console that serves nothing it built.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from console import probe
from tests.test_host_units import host_config

SECRET = "response-text-that-must-not-leak"


class _Answer:
    body: bytes = b""
    delay: float = 0.0


def _handler(answer: type[_Answer]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 -- http.server's name
            time.sleep(answer.delay)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            _ = self.wfile.write(answer.body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            pass

    return Handler


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[type[_Answer], Path, int]]:
    class Answer(_Answer):
        pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(Answer))
    port = server.server_address[1]
    tree = tmp_path / "release" / "config" / "config.d"
    tree.mkdir(parents=True)
    _ = (tree / "_base.yaml").write_text(f"console: {{bind: 127.0.0.1, port: {port}, refresh_seconds: 180}}\n")
    _ = (tree / "source.yaml").write_text("{name: source, kind: object-store, enabled: false}\n")
    _ = host_config(tree.parent / "config.yaml")  # health.seconds 420
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield Answer, tree, port
    finally:
        server.shutdown()
        server.server_close()


def _index(tree: Path, **changes: object) -> bytes:
    index: dict[str, object] = {
        "bootstrap": False, "pid": 4242, "config": os.path.realpath(tree), "built_at": _ago(10),
        "stale_since": None, "last_error": None, "refresh_seconds": 180, "note": SECRET,
    }
    index.update(changes)
    return json.dumps({"view": "landing", "index": index}).encode()


def _ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _run(tree: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = probe.main(str(tree), str(tree.parent / "config.yaml"))
    out, err = capsys.readouterr()
    return code, out, err


def test_probe_refuses_every_unready_answer(
    served: tuple[type[_Answer], Path, int], tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer, tree, _port = served
    other = tmp_path / "other" / "config" / "config.d"
    other.mkdir(parents=True)
    cases = {
        "non-JSON": b"<html>" + SECRET.encode() + b"</html>",
        "no index": json.dumps({"view": "landing", "note": SECRET}).encode(),
        "bootstrap": _index(tree, bootstrap=True),
        "bootstrap missing": _index(tree, bootstrap=None),
        "built_at missing": _index(tree, built_at=None),
        "built_at unparseable": _index(tree, built_at=SECRET),
        "built_at without a zone": _index(tree, built_at=datetime.now().isoformat()),
        "pid as a string": _index(tree, pid="4242"),
        "pid as a bool": _index(tree, pid=True),
        "config missing": _index(tree, config=None),
        "another release": _index(tree, config=os.path.realpath(other)),
    }
    for name, body in cases.items():
        answer.body = body
        code, out, err = _run(tree, capsys)
        assert (code, out) == (1, ""), name
        assert re.fullmatch(r"[A-Za-z]+\n", err) and SECRET not in err, (name, err)

    monkeypatch.setattr(probe, "DEADLINE_SECONDS", 1)
    answer.body, answer.delay = _index(tree), 3.0
    started = time.monotonic()
    code, out, err = _run(tree, capsys)
    assert (code, out, err) == (1, "", "TimeoutError\n")
    assert time.monotonic() - started < 2.5, "the hard deadline did not stop a slow answer"


def test_probe_refuses_a_console_that_is_not_listening(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    tree = tmp_path / "config.d"
    tree.mkdir()
    _ = (tree / "_base.yaml").write_text(f"console: {{bind: 127.0.0.1, port: {port}}}\n")
    code, out, err = _run(tree, capsys)
    assert (code, out) == (1, "") and re.fullmatch(r"[A-Za-z]+\n", err)


def test_one_failed_rebuild_while_the_previous_index_serves_is_still_ready(
    served: tuple[type[_Answer], Path, int], capsys: pytest.CaptureFixture[str],
) -> None:
    """`last_error` is set by one failed rebuild while the good index is still served; reading it
    as unready would turn the deploy run red on every transient source failure."""
    answer, tree, _port = served
    # Built one cadence plus one cold build ago, and the rebuild after it failed a minute ago.
    for body in (_index(tree), _index(tree, built_at=_ago(180 + 240), stale_since=_ago(60), last_error=SECRET)):
        answer.body = body
        code, out, err = _run(tree, capsys)
        assert (code, err) == (0, "")
        assert json.loads(out) == {"pid": 4242, "release": str(tree.parent / "config.yaml")}


def test_continuous_rebuild_failures_turn_readiness_red(
    served: tuple[type[_Answer], Path, int], capsys: pytest.CaptureFixture[str],
) -> None:
    """A console whose rebuilds keep failing serves an ever older index while saying it is up; the
    deploy must go red once the last good build is older than 2 x refresh_seconds (180) plus
    health.seconds (420), or the stale surface would read healthy forever."""
    answer, tree, _port = served
    answer.body = _index(tree, built_at=_ago(2 * 180 + 420 + 30), stale_since=_ago(5), last_error=SECRET)
    code, out, err = _run(tree, capsys)
    assert (code, out, err) == (1, "", "NotReady\n")
