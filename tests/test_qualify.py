"""`nousergon-console qualify` (console/qualify.py): the release check host_deploy runs."""
from __future__ import annotations

from pathlib import Path

from console import qualify


def _release(tmp_path: Path, base: str) -> Path:
    tree = tmp_path / "release" / "config" / "config.d"
    tree.mkdir(parents=True)
    _ = (tree / "_base.yaml").write_text(base)
    _ = (tree / "source.yaml").write_text("{name: source, kind: object-store, enabled: false}\n")
    return tmp_path / "release"


def test_a_release_whose_config_serve_would_refuse_is_not_qualified(tmp_path: Path) -> None:
    """Activated, it would restart the worker into a config it cannot serve."""
    assert qualify.main(_release(tmp_path, "console: {port: not-a-port}\n")) == 1


def test_a_release_with_a_clean_config_is_qualified(tmp_path: Path) -> None:
    assert qualify.main(_release(tmp_path, "console: {port: 5180}\n")) == 0
