"""`--config <config.d/>` and `console config check`.

The failures these guard: a key declared in two fragments silently overriding
the first, and a page the console refuses at process start passing a check
(2026-11-04: `range: 35d` took every page down).
"""
from __future__ import annotations

import pytest
import yaml

from console.__main__ import main
from console.config import load_config

PAGE = {"title": "T", "question": "Q?", "sections": [{"type": "text", "body": "x"}]}


def _tree(tmp_path, files):
    d = tmp_path / "config.d"
    d.mkdir()
    for name, doc in files.items():
        (d / name).write_text(doc if isinstance(doc, str) else yaml.safe_dump(doc))
    return d


def test_directory_loads_as_the_one_file_it_declares(tmp_path):
    d = _tree(tmp_path, {
        "_base.yaml": {"console": {"port": 5180}},
        "_pages_a.yaml": {"pages": {"a": PAGE}},
        "_pages_b.yaml": {"pages": {"b": PAGE}},
        "b-src.yaml": {"name": "b", "kind": "object-store", "enabled": False},
        "a-src.yaml": {"name": "a", "kind": "object-store", "enabled": False},
    })
    assert load_config(str(d)) == {
        "console": {"port": 5180},
        "pages": {"a": PAGE, "b": PAGE},
        # filename order, not declaration order
        "adapters": [{"name": "a", "kind": "object-store", "enabled": False},
                     {"name": "b", "kind": "object-store", "enabled": False}],
    }


@pytest.mark.parametrize("files, says", [
    ({"_a.yaml": {"console": {}}, "_b.yaml": {"console": {}}}, "redefines ['console']"),
    ({"_a.yaml": {"pages": {"p": PAGE}}, "_b.yaml": {"pages": {"p": PAGE}}},
     "already declared by _a.yaml"),
    ({"x.yaml": {"name": "s", "kind": "k"}, "y.yaml": {"name": "s", "kind": "k"}},
     "already declared by x.yaml"),
    ({"_a.yaml": {"adapters": []}}, "must not carry `adapters:`"),
    ({"_a.yaml": {"pages": []}}, "must be a mapping of id"),
    ({"_a.yaml": "[]"}, "must be a mapping"),
    ({"x.yaml": {"name": "s"}}, "needs `name` and `kind`"),
    ({"notes.txt": "ignored"}, "holds no *.yaml fragments"),
    ({"_a.yaml": {"presets": ["nope"]}}, "unknown preset 'nope'"),
    ({"_a.yaml": {"presets": "aws"}}, "must be a list"),
    ({"_a.yaml": {"presets": ["aws"]}, "x.yaml": {"name": "lambda-metrics", "kind": "k"}},
     "declared by a preset and by this config"),
    # safe_load kept the second `p` and lost the first, check green (#408 review)
    ({"_a.yaml": "pages:\n  p: {title: A}\n  p: {title: B}\n"}, "found duplicate key 'p'"),
    # serve died on int("80a") after check passed (#408 review)
    ({"_a.yaml": {"console": {"port": "80a"}}}, "console.port: must be an integer"),
    ({"_a.yaml": {"console": {"refresh_seconds": "5m"}}}, "console.refresh_seconds: must be"),
])
def test_check_refuses_a_tree_that_would_override_or_lose_a_declaration(
        tmp_path, capsys, files, says):
    assert main(["config", "check", str(_tree(tmp_path, files))]) == 1
    assert says in capsys.readouterr().out


def test_check_fails_on_a_page_serve_would_refuse(tmp_path, capsys):
    d = _tree(tmp_path, {"_pages.yaml": {"pages": {"p": {**PAGE, "range": "35d"}}}})
    assert main(["config", "check", str(d)]) == 1
    assert "`range` must be one of" in capsys.readouterr().out
    (d / "_pages.yaml").write_text(yaml.safe_dump({"pages": {"p": PAGE}}))
    assert main(["config", "check", str(d)]) == 0


def test_a_preset_adds_the_packaged_adapters_ahead_of_the_deployments(tmp_path):
    d = _tree(tmp_path, {"_base.yaml": {"presets": ["aws"]},
                         "own.yaml": {"name": "own", "kind": "object-store"}})
    names = [a["name"] for a in load_config(str(d))["adapters"]]
    assert names == ["events-metrics", "lambda-metrics", "states-metrics", "own"]


def test_a_relative_registry_path_reads_the_copy_beside_the_config(tmp_path, monkeypatch):
    """A release copies its config tree; a relative path read against the
    working directory would follow the mutable checkout instead (system-ops#17)."""
    d = _tree(tmp_path, {"r.yaml": {"name": "r", "kind": "declared-registry",
                                    "config": {"path": "../registry/r.yaml"}}})
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    path = load_config(str(d))["adapters"][0]["config"]["path"]
    assert path == str(tmp_path / "registry" / "r.yaml")
