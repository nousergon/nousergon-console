"""The `CONSOLE_RETENTION_CHECK` pre-flight over dated records sources."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from console.config import ConfigError, load_config, validate_config


def _config(
    *,
    keep_days: Any = None,
    keep_reason: Any = None,
    key_pattern: str = "daily/(?P<date>\\d{4}-\\d{2}-\\d{2}).json",
) -> dict[str, Any]:
    cfg: dict[str, Any] = {"bucket": "bucket", "key_pattern": key_pattern}
    if keep_days is not None:
        cfg["keep_days"] = keep_days
    if keep_reason is not None:
        cfg["keep_reason"] = keep_reason
    return {
        "adapters": [
            {"name": "dated-records", "kind": "s3-records", "config": cfg},
        ]
    }


def test_warn_prints_dated_source_without_keep_days(monkeypatch, capsys):
    monkeypatch.setenv("CONSOLE_RETENTION_CHECK", "warn")
    validate_config(_config())
    out = capsys.readouterr().out
    assert "dated-records" in out
    assert "keep_days" in out


def test_default_mode_is_warn(monkeypatch, capsys):
    monkeypatch.delenv("CONSOLE_RETENTION_CHECK", raising=False)
    validate_config(_config())
    assert "dated-records" in capsys.readouterr().out


def test_enforce_rejects_dated_source_without_keep_days(monkeypatch):
    monkeypatch.setenv("CONSOLE_RETENTION_CHECK", "enforce")
    with pytest.raises(ConfigError, match="dated-records"):
        validate_config(_config())


def test_enforce_accepts_numeric_keep_days(monkeypatch):
    monkeypatch.setenv("CONSOLE_RETENTION_CHECK", "enforce")
    validate_config(_config(keep_days=30))


def test_enforce_accepts_all_with_reason(monkeypatch):
    monkeypatch.setenv("CONSOLE_RETENTION_CHECK", "enforce")
    validate_config(_config(keep_days="all", keep_reason="audit history"))


def test_enforce_rejects_all_without_reason(monkeypatch):
    monkeypatch.setenv("CONSOLE_RETENTION_CHECK", "enforce")
    with pytest.raises(ConfigError, match="dated-records"):
        validate_config(_config(keep_days="all"))


def test_undated_source_is_not_checked(monkeypatch):
    monkeypatch.setenv("CONSOLE_RETENTION_CHECK", "enforce")
    validate_config(_config(key_pattern="latest.json"))


def test_config_example_passes_retention_enforce(monkeypatch):
    monkeypatch.setenv("CONSOLE_RETENTION_CHECK", "enforce")
    root = Path(__file__).resolve().parents[1]
    validate_config(load_config(str(root / "config.example.yaml")))
