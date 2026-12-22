"""A refused declaration never echoes the value it refused (`console/refusal.py`).

The failure this guards: `config check` (new in #408) prints every parser's
refusal, and a serving build renders some on every page, so a parser that
formatted the rejected value (`not {value!r}`) put whatever was typed into
the wrong key, a token, a private host, a bucket, into CI logs and pages.
"""
from __future__ import annotations

import ast
import os
import pathlib

import pytest
import yaml

from console.config import check_config, load_config
from console.refusal import is_refusal_name

ROOT = pathlib.Path(__file__).resolve().parent.parent / "console"
SENTINEL = "sentinel-7f3a-do-not-echo"
#: Builtins a fixed reason may call on module constants (`sorted(KINDS)`).
_REASON_CALLS = {"sorted", "list", "len", "str", "join"}


def _is_config_error(func: ast.expr) -> bool:
    return isinstance(func, ast.Name) and is_refusal_name(func.id)


def _constant_only(node: ast.expr) -> bool:
    """Every name `node` reads is a module constant (UPPER_CASE) or an allowed builtin."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and not (sub.id.isupper() or sub.id in _REASON_CALLS):
            return False
        if isinstance(sub, ast.Attribute) and sub.attr not in _REASON_CALLS and not sub.attr.isupper():
            return False
    return True


def _offences() -> list[str]:
    out: list[str] = []
    for path in sorted(ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text())
        where = path.relative_to(ROOT.parent)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _is_config_error(node.func) and any(isinstance(a, ast.JoinedStr) for a in node.args):
                out.append(f"{where}:{node.lineno}: build the message with refused()")
            if isinstance(node.func, ast.Name) and node.func.id == "refused" and len(node.args) >= 3:
                path_arg, reason = node.args[1], node.args[2]
                if isinstance(path_arg, ast.JoinedStr) and any(
                        isinstance(v, ast.FormattedValue) and v.conversion != -1
                        for v in path_arg.values):
                    out.append(f"{where}:{node.lineno}: a path names ids, never a repr")
                if isinstance(reason, ast.JoinedStr) and not all(
                        _constant_only(v.value) for v in reason.values
                        if isinstance(v, ast.FormattedValue)):
                    out.append(f"{where}:{node.lineno}: a reason is fixed text")
                elif not isinstance(reason, (ast.Constant, ast.JoinedStr)):
                    out.append(f"{where}:{node.lineno}: a reason is fixed text")
    return out


def test_every_refusal_is_built_by_refused_with_a_fixed_reason():
    assert _offences() == []


PAGE = {"title": "T", "question": "Q?", "sections": [{"type": "text", "body": "x"}]}
S = SENTINEL


@pytest.mark.parametrize("config", [
    {"console": {"port": S}},
    {"console": {"refresh_seconds": S}},
    {"pages": {"p": {**PAGE, "range": S}}},
    {"pages": {"p": {**PAGE, "sections": [{"type": S}]}}},
    {"pages": {"p": {**PAGE, "links": [{"title": "t", "url": S}]}}},
    {"pages": {"p": {**PAGE, "sections": [{"type": "report", "feed": S}]}}},
    {"planner": {"projects": [{"id": "p", "title": "t", "kind": S}]}},
    {"planner": {"projects": [{"id": "p", "title": "t", "milestones": [
        {"id": "m", "title": "t", "start": S, "target": "2026-01-01"}]}]}},
    {"planner": {"projects": [], "thresholds": {"threatened_gap": S}}},
    {"reports": {"feeds": [{"id": "f", "title": "t", "kind": S}]}},
    {"products": {"p": {"title": "t", "links": [{"title": "t", "url": S}]}}},
    {"demo": {"pages": [S]}},
    {"demo": {"redact": {"patterns": [S + "("]}}},
    {"citations": {"base_url": "https://example.com", "repos": [S + "/x"]}},
    {"milestones": [{"id": "m", "question": "q?", "clauses": [
        {"id": "c", "number": "n", "path": "x", "op": S, "value": 1}]}]},
    {"registry_manifest": [{"other": S}]},
    {"presets": [S]},
])
def test_a_refused_value_never_reaches_check_or_serve_output(tmp_path, capsys, caplog, config):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    errors = check_config(str(path))
    assert errors, "the row must be refused, or it guards nothing"
    try:  # serve's own load, and what it logs
        _ = load_config(str(path))
    except Exception as exc:  # noqa: BLE001 - its text is serve's output
        errors.append(str(exc))
    out = capsys.readouterr()
    assert S not in "\n".join([*errors, out.out, out.err, caplog.text])


def test_an_unreadable_registry_row_is_reported_without_its_text(tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "r.yaml").write_text(f"component_id: a\ncomponent_id: {S}\nx: [{S}\n")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"registry": {"adapter": "yaml-directory", "path": "reg"}}))
    errors = check_config(str(path))
    assert errors and S not in "\n".join(errors)
