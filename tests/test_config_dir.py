"""`--config <config.d/>` and `console config check`.

The failures these guard: a key declared in two fragments silently overriding
the first, and a page the console refuses at process start passing a check
(2026-11-04: `range: 35d` took every page down).
"""
from __future__ import annotations

import pytest
import yaml

from console.__main__ import main
from console.adapters import yaml_directory
from console.config import TOP_LEVEL_KEYS, ConfigError, build_index, check_config, load_config
from console.model.envelope import AdapterStatus

PAGE = {"title": "T", "question": "Q?", "sections": [{"type": "text", "body": "x"}]}
SRC = {"src.yaml": {"name": "src", "kind": "object-store"}}


def _tree(tmp_path, files):
    d = tmp_path / "config.d"
    d.mkdir()
    for name, doc in files.items():
        (d / name).parent.mkdir(exist_ok=True)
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
    ({"_a.yaml": {"console": {}}, "_b.yaml": {"console": {}}}, "['console']: redefined"),
    ({"_a.yaml": {"pages": {"p": PAGE}}, "_b.yaml": {"pages": {"p": PAGE}}},
     "(also in _a.yaml): already declared"),
    ({"x.yaml": {"name": "s", "kind": "k"}, "y.yaml": {"name": "s", "kind": "k"}},
     "adapters ['s']: name(s) declared more than once"),
    # an adapter in a `_` file merged into the top level and vanished (#408 r2)
    ({"_lam.yaml": {"name": "lam", "kind": "cloudwatch-metrics"}},
     "unknown top-level key(s) ['kind', 'name']"),
    ({"_a.yaml": {"registries": [5]}}, "registries: must be a list of mappings"),
    ({"_a.yaml": {"adapters": []}}, "must not carry `adapters:`"),
    ({"_a.yaml": {"pages": []}}, "must be a mapping of id"),
    ({"_a.yaml": "[]"}, "must be a mapping"),
    ({"x.yaml": {"name": "s"}}, "needs `name` and `kind`"),
    ({"notes.txt": "ignored"}, "holds no *.yaml fragments"),
    ({"_a.yaml": {"presets": ["nope"]}}, "names a preset the package does not ship"),
    ({"_a.yaml": {"presets": "aws"}}, "must be a list"),
    ({"_a.yaml": {"presets": ["aws"]}, "x.yaml": {"name": "lambda-metrics", "kind": "k"}},
     "adapters ['lambda-metrics']: name(s) declared more than once"),
    ({"_a.yaml": {"presets": ["aws", "aws"]}}, "names a preset more than once"),
    # Strict where serve only warns (#408 r3): an unknown top-level key, a key
    # an adapter fragment carries unread, a file the directory does not load.
    ({"_a.yaml": {"retired": {}}, **SRC}, "unknown top-level key(s) ['retired']"),
    ({"a.yaml": {"name": "a", "kind": "k", "pages": {"p": PAGE}}},
     "adapter a: unknown key(s) ['pages']"),
    ({**SRC, "b.YAML": {"name": "b", "kind": "k"}}, "b.YAML: not loaded"),
    ({**SRC, "sub/b.yaml": {"name": "b", "kind": "k"}}, "sub: not loaded"),
    ({"_a.yaml": {"console": {}}}, "declares no adapter"),
    # A registry the serving build fails one source over (and `index` used to
    # crash on): every declared registry is read as its adapter reads it.
    ({"_a.yaml": {"registry": {"adapter": "yaml-directory", "path": "reg"}}, **SRC,
      "reg/r.yaml": "component_id: a\ncomponent_id: b\n"}, "r.yaml: DuplicateKeyError in "),
    ({"d.yaml": {"name": "d", "kind": "declared-registry", "config": {"path": "docs/r.yaml"}},
      "docs/r.yaml": "rows: {}\nrows: {}\n"}, "r.yaml: DuplicateKeyError in "),
    # check read a yaml-directory path that is a file as one document; the
    # adapter reads a directory and failed the source (#408 r5)
    ({"_a.yaml": {"registry": {"adapter": "yaml-directory", "path": "reg.txt"}}, **SRC,
      "reg.txt": "component_id: a\n"}, "reg.txt: is not a directory of registry rows"),
    # safe_load kept the second `p` and lost the first, check green (#408 review)
    ({"_a.yaml": "pages:\n  p: {title: A}\n  p: {title: B}\n"}, "DuplicateKeyError in "),
    # two keys to YAML, one to a Python dict: refused by what it is (#408 r3)
    ({"_a.yaml": "demo:\n  1: a\n  true: b\n"}, "_a.yaml, line 3, column 3"),
    # pages are keyed by their id as text, so `1` and `'1'` are one page and
    # one of them was silently lost while check passed (#408 r4, B3)
    ({"_a.yaml": {"pages": {1: PAGE}}, "_b.yaml": {"pages": {"1": PAGE}}, **SRC},
     "_b.yaml pages ['1'] (also in _a.yaml): already declared"),
    ({"_a.yaml": {"pages": {1: PAGE, "1": PAGE}}, **SRC}, "_a.yaml pages.1: declared twice"),
    # serve died on int("80a") after check passed (#408 review)
    ({"_a.yaml": {"console": {"port": "80a"}}, **SRC}, "console.port: must be an integer"),
    ({"_a.yaml": {"console": {"refresh_seconds": "5m"}}, **SRC}, "console.refresh_seconds: must be"),
])
def test_check_refuses_a_tree_that_would_override_or_lose_a_declaration(
        tmp_path, capsys, files, says):
    assert main(["config", "check", str(_tree(tmp_path, files))]) == 1
    assert says in capsys.readouterr().out


@pytest.mark.parametrize("config", [
    {"console": {"repo_root": 5}},
    {"console": {"liveness_watcher": [1]}},
    {"sql_credentials": ["x"]},
    {"adapters": [{"name": "a", "kind": "cloudwatch-metric", "enabled": True}]},
    {"adapters": [{"name": "a", "kind": "declared-registry", "enabled": True, "config": [1]}]},
    {"registry": {"adapter": "yaml-directory", "path": 5}},
    {"registries": [{"name": "r"}]},
])
def test_check_refuses_what_serve_cannot_build(tmp_path, capsys, config):
    """Check passed each of these while serve's build crashed or failed a
    source over it, and one printed a raw AttributeError (#408 r3). Check now
    runs serve's own construction (`config.construct`), so whatever serve
    cannot build, check refuses, by key path and never by the value."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    assert main(["config", "check", str(path)]) == 1
    out = capsys.readouterr()
    assert out.err == "" and "attribute" not in out.out
    try:  # serve's build: refused whole, or the source shown FAILED
        index = build_index(load_config(str(path)))
    except ConfigError:
        return
    assert [a.status for a in index.finalize().build_info.adapters] == ["failed"]


@pytest.mark.parametrize("block, where", [
    ({"pages": {1: PAGE, "1": PAGE}}, "pages.1"),
    ({"ticks": {1: {"store": {}}, "1": {"store": {}}}}, "ticks.1"),
    ({"products": {1: {"title": "a"}, "1": {"title": "b"}}}, "products.1"),
    ({"citations": {"base_url": "https://example.com", "repos": ["r"],
                    "aliases": {1: "r", "1": "r"}}}, "citations.aliases.1"),
    ({"sql_credentials": {1: "a", "1": "b"}}, "sql_credentials.1"),
    ({"demo": {"hide": {"facets": {1: ["a"], "1": ["b"]}}}}, "demo.hide.facets.1"),
])
def test_an_id_given_as_1_and_as_text_1_is_refused_in_every_id_keyed_block(tmp_path, block, where):
    """Each block keys its entries by the id as text, so `1` and `'1'` were
    one entry and one was silently lost, or two entries shared one id
    (#408 r4, r5). Every id-keyed block goes through `unique_entries`."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"adapters": [], **block}))
    assert check_config(str(path)) == [
        f"{where}: declared twice (ids compare as text: 1 and '1' are one id)"]


@pytest.mark.parametrize("text, where", [
    ("console: {refresh_seconds: .nan}", "console.refresh_seconds"),
    ("console: {refresh_seconds: .inf}", "console.refresh_seconds"),
    ("console: {staleness_factor: .nan}", "console.staleness_factor"),
    ("planner: {thresholds: {threatened_gap: .nan}}", "planner.thresholds.threatened_gap"),
    ("home: {areas: [{stale_hours: .inf}]}", "home.areas[0].stale_hours"),
    ("adapters: [{name: a, kind: cloudwatch-metrics, enabled: true,"
     " config: {cadence_seconds: .nan}}]", "adapter a.cadence_seconds"),
])
def test_a_non_finite_number_is_refused_wherever_the_config_takes_one(tmp_path, text, where):
    """YAML reads `.nan` and `.inf` as floats and every comparison with NaN is
    false: `refresh_seconds: .nan` rebuilt in a tight loop, `.inf` killed the
    supervisor, a NaN `staleness_factor` read a missed cadence as healthy
    (#408 r5). Check refuses each, and serve's build refuses or fails the
    source."""
    path = tmp_path / "config.yaml"
    path.write_text(text + "\n")
    errors = check_config(str(path))
    assert errors and errors[0].startswith(f"{where}: must be a finite number"), errors
    try:
        index = build_index(load_config(str(path)))
    except ConfigError:
        return
    assert [a.status for a in index.finalize().build_info.adapters] == ["failed"]


def test_an_unnamed_adapter_is_checked_under_the_name_serve_gives_it(tmp_path):
    """Serve names an unnamed adapter after its kind; the strict name check
    used to call it "None", so it passed beside an adapter named after that
    kind, and the two shared one cache slot and source row (#408 r5)."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"adapters": [
        {"name": "object-store", "kind": "object-store"}, {"kind": "object-store"}]}))
    assert check_config(str(path)) == [
        "adapters ['object-store']: name(s) declared more than once"]


def test_check_fails_on_a_page_serve_would_refuse(tmp_path, capsys):
    d = _tree(tmp_path, {"_pages.yaml": {"pages": {"p": {**PAGE, "range": "35d"}}}, **SRC})
    assert main(["config", "check", str(d)]) == 1
    assert "range: must be one of" in capsys.readouterr().out
    (d / "_pages.yaml").write_text(yaml.safe_dump({"pages": {"p": PAGE}}))
    assert main(["config", "check", str(d)]) == 0


def test_serve_warns_where_check_refuses(tmp_path, caplog):
    """A live config carries top-level data blocks the console does not read;
    serve refusing them took the console down on the next deploy (#408 r3).
    Serve warns once and runs; check refuses; an `x-` key is neither."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"x-anchors": {"a": 1}, "retired": [1], "adapters": []}))
    with caplog.at_level("WARNING"):
        assert load_config(str(path))["retired"] == [1]
    assert [r.getMessage().count("retired") for r in caplog.records] == [1]
    assert "x-anchors" not in caplog.text
    assert check_config(str(path)) == [
        "unknown top-level key(s) ['retired']; expected some of "
        f"{sorted(TOP_LEVEL_KEYS)} or an `x-` key"]


def test_an_unreadable_registry_row_fails_its_source_not_the_build(tmp_path):
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "a.yaml").write_text("component_id: a\n")
    (reg / "b.yaml").write_text("component_id: b\ncomponent_id: c\n")
    result = yaml_directory.fetch({"path": str(reg)})
    assert result.status is AdapterStatus.FAILED
    assert [e.id for e in result.entities] == ["a"]
    assert result.unavailable == (f"b.yaml: DuplicateKeyError in {reg / 'b.yaml'}, line 2, column 1",)


def test_a_preset_adds_the_packaged_adapters_ahead_of_the_deployments(tmp_path):
    d = _tree(tmp_path, {"_base.yaml": {"presets": ["aws"]},
                         "own.yaml": {"name": "own", "kind": "object-store"}})
    names = [a["name"] for a in load_config(str(d))["adapters"]]
    assert names == ["events-metrics", "lambda-metrics", "states-metrics", "own"]


def test_relative_local_paths_read_the_copy_beside_the_config(tmp_path, monkeypatch):
    """A release copies its config tree; a relative path read against the
    working directory would follow the mutable checkout instead (system-ops#17).
    One rule for every declared path: an adapter's `LOCAL_PATHS`, a registry
    block's, and `console.repo_root`."""
    d = _tree(tmp_path, {
        "_base.yaml": {"console": {"repo_root": ".."},
                       "registry": {"adapter": "yaml-directory", "path": "registry.d"}},
        "r.yaml": {"name": "r", "kind": "sql-source", "config": {"database": "../x.db"}}})
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    config = load_config(str(d))
    assert config["adapters"][0]["config"]["database"] == str(tmp_path / "x.db")
    assert config["registry"]["path"] == str(d / "registry.d")
    assert config["console"]["repo_root"] == str(tmp_path)
