"""No test reaches the real AWS.

The console's CI installs no boto3. On a machine that has it, and keys, tests
that forgot a fake reader asked real buckets and passed all the same, because
the adapters catch the error. boto3 is hidden here, so every machine runs the
suite CI runs. A test that needs a client puts its own fake in `sys.modules`.
"""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _no_real_aws(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    # tests/systemd runs against the installed host on purpose.
    if "systemd" not in request.path.parts:
        monkeypatch.setitem(sys.modules, "boto3", None)
