"""`nousergon-console qualify --release DIR`: what a staged release must pass before activation.

`nousergon_lib.host_deploy` runs it as the service user after its own `check` of the deploy
section. It runs the same two commands CI runs on the example config, in-process, so the list of
checks has one home: `config check` (everything `serve` would refuse) and then `check-namespace`.
"""

from __future__ import annotations

from pathlib import Path

from .host_units import CONFIG_DIR


def main(release: Path) -> int:
    from .__main__ import main as console

    tree = str(release / "config" / CONFIG_DIR)
    return console(["config", "check", tree]) or console(["--config", tree, "check-namespace"])
