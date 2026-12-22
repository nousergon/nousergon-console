"""`--config <config.d/>` and `console config check`.

The failures these guard: a key declared in two fragments silently overriding
the first, and a page the console refuses at process start passing a check
(2026-11-04: `range: 35d` took every page down).
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from console import config_dir
from console.__main__ import main
from console.adapters import yaml_directory
from console.config import (TOP_LEVEL_KEYS, ConfigError, build_index, check_config, construct,
                            load_config, named_collections)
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
     "sources s: declared twice"),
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
     "sources lambda-metrics: declared twice"),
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
    ({"_a.yaml": {"pages": {1: PAGE, "1": PAGE}}, **SRC}, "DuplicateKeyError in "),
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


@pytest.mark.parametrize("block", [
    {"pages": {1: PAGE, "1": PAGE}},
    {"ticks": {1: {"store": {}}, "1": {"store": {}}}},
    {"products": {1: {"title": "a"}, "1": {"title": "b"}}},
    {"citations": {"base_url": "https://example.com", "repos": ["r"], "aliases": {1: "r", "1": "r"}}},
    {"sql_credentials": {1: "a", "1": "b"}},
    {"demo": {"hide": {"facets": {1: ["a"], "1": ["b"]}}}},
])
def test_an_id_given_as_1_and_as_text_1_is_refused_wherever_a_mapping_keys_one(tmp_path, block):
    """Each block keys its entries by the id as text, so `1` and `'1'` were
    one entry and one was silently lost (#408 r4, r5). The loader refuses two
    keys that are one id in every mapping, for check and serve alike."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"adapters": [], **block}))
    (error,) = check_config(str(path))
    assert ": DuplicateKeyError in " in error, error
    with pytest.raises(yaml.YAMLError):
        load_config(str(path))


@pytest.mark.parametrize("text", [
    "x-a: &a {a: {title: A}}\nx-b: &b {b: {title: B}}\npages: {<<: *a, <<: *b}\n",
    "x-a: &a {a: {title: A}}\npages: {<<: *a, a: {title: B}}\n",
])
def test_a_yaml_merge_key_is_refused_in_config(tmp_path, text):
    """A repeated `<<` kept one mapping and silently dropped page A, and an
    explicit key silently overrode a merged one (#408 r5). Config takes no
    merge key at all, in check and in serve's loader."""
    path = tmp_path / "config.yaml"
    path.write_text(text)
    (error,) = check_config(str(path))
    assert ": MergeKeyError in " in error, error
    with pytest.raises(yaml.YAMLError):
        load_config(str(path))


_REG = {"adapter": "yaml-directory"}


@pytest.mark.parametrize("config, says", [
    ({"registries": [{"name": "r", **_REG, "path": "/nonexistent"},
                     {"name": "r", **_REG, "path": "/elsewhere"}]},
     "sources r: declared twice"),
    ({"registries": [{"name": 1, **_REG, "path": "/a"}, {"name": "1", **_REG, "path": "/b"}]},
     "sources 1: declared twice (ids compare as text: 1 and '1' are one id)"),
    ({"registry": {**_REG, "path": "/a"}, "registries": [{"name": "registry-1", **_REG, "path": "/b"}]},
     "sources registry-1: declared twice"),
    ({"registries": [{"name": "s", **_REG, "path": "/a"}], "adapters": [{"name": "s", "kind": "object-store"}]},
     "sources s: declared twice"),
    # the console's own sources share the namespace (#408 r6)
    ({"registries": [{"name": "ticks", **_REG, "path": "/a"}]},
     "sources ticks: is a name the console gives one of its own sources"),
    ({"adapters": [{"name": "planner-issues", "kind": "object-store"}]},
     "sources planner-issues: is a name the console gives one of its own sources"),
    ({"adapters": [{"name": "driver:object-store", "kind": "object-store"}]},
     "sources driver:object-store: is a name the console gives one of its own sources"),
])
def test_a_repeated_registry_name_is_refused_not_overwritten(tmp_path, config, says):
    """The second registry overwrote the first's row count in the index, so a
    registry that could not be read showed healthy (#408 r5). A source,
    registry or adapter, is one name in one namespace with the console's own
    sources, and the text-comparison note appears only when the two names
    were written as different types (#408 r6)."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    assert check_config(str(path)) == [says]
    with pytest.raises(ConfigError):
        build_index(load_config(str(path)))


_FEED = {"title": "t", "facets": {"a": "b"}}
_CLAUSE = {"number": "transparency_gap", "path": "count", "op": "==", "target": 0}
_MS = {"title": "M", "start": "2026-10-01", "target": "2026-10-31", "requires": ["repo-I1"]}
_ALERT = {"facets": {"a": "b"}}
_AREA = {"title": "A", "link": "/x", "select": {"facets": {"p": "q"}}}
#: For every collection `config.named_collections` finds in a BuildPlan, a
#: config that names one entry twice, as 1 and as '1'. Built as a Python dict,
#: past the loader, so this is the construct-time check alone.
REPEATS = {
    "declared.milestones": {"milestones": [
        {"id": 1, "question": "q?", "clauses": [{"id": "c", **_CLAUSE}]},
        {"id": "1", "question": "q?", "clauses": [{"id": "c", **_CLAUSE}]}]},
    "declared.milestones[].clauses": {"milestones": [
        {"id": "m", "question": "q?", "clauses": [{"id": 1, **_CLAUSE}, {"id": "1", **_CLAUSE}]}]},
    "declared.plan.projects": {"planner": {"org": "o", "projects": [
        {"id": 1, "title": "P"}, {"id": "1", "title": "Q"}]}},
    "declared.plan.projects[].milestones": {"planner": {"org": "o", "projects": [
        {"id": "p", "title": "P", "milestones": [{"id": 1, **_MS}, {"id": "1", **_MS}]}]}},
    "declared.plan.projects[].alerts.sources": {"planner": {"org": "o", "projects": [
        {"id": "p", "title": "P", "alerts": {"sources": [
            {"name": 1, **_ALERT}, {"name": "1", **_ALERT}]}}]}},
    "declared.feeds": {"reports": {"feeds": [{"id": "1", **_FEED}, {"id": "1", **_FEED}]}},
    "declared.layouts": {"pages": {1: PAGE, "1": PAGE}},
    "declared.products": {"products": {1: {"title": "a"}, "1": {"title": "b"}}},
    "declared.home.areas": {"home": {"areas": [{"id": 1, **_AREA}, {"id": "1", **_AREA}]}},
    "registries": {"registries": [{"name": 1, "adapter": "yaml-directory", "path": "/a"},
                                  {"name": "1", "adapter": "yaml-directory", "path": "/b"}]},
    "adapters": {"adapters": [{"name": 1, "kind": "object-store"},
                              {"name": "1", "kind": "object-store"}]},
}


def test_every_named_collection_a_build_holds_refuses_a_repeated_id():
    """Uniqueness was guarded parser by parser, and each review found a block
    that was not (#408 r4, r5). `construct` now checks every collection its
    plan holds, found from the plan's types, so this fails the day a new
    collection appears until it has a row here, and each row must be refused."""
    assert sorted(REPEATS) == sorted(path for path, _ in named_collections())
    for path, config in REPEATS.items():
        with pytest.raises(ConfigError, match="declared twice") as raised:
            construct(config)
        namespace = "sources" if path in ("registries", "adapters") else path.replace("[]", "")
        assert str(raised.value).startswith(f"{namespace} 1: "), (path, raised.value)


@pytest.mark.parametrize("text, where", [
    ("console: {refresh_seconds: .nan}", "console.refresh_seconds"),
    ("console: {refresh_seconds: .inf}", "console.refresh_seconds"),
    ("console: {staleness_factor: .nan}", "console.staleness_factor"),
    ("planner: {thresholds: {threatened_gap: .nan}}", "planner.thresholds.threatened_gap"),
    ("home: {areas: [{stale_hours: .inf}]}", "home.areas[0].stale_hours"),
])
def test_a_non_finite_number_is_refused_in_a_setting_serve_reads(tmp_path, text, where):
    """YAML reads `.nan` and `.inf` as floats and every comparison with NaN is
    false: `refresh_seconds: .nan` rebuilt in a tight loop, `.inf` killed the
    supervisor, a NaN `staleness_factor` read a missed cadence as healthy
    (#408 r5). Check refuses each in a `console:` or declared block, and so
    does serve's build. Adapter setting values are validated by each adapter
    when it runs (tracked separately)."""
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
    assert check_config(str(path)) == ["sources object-store: declared twice"]


def test_a_rebuild_interval_below_a_second_is_refused(tmp_path):
    """`refresh_seconds: 0.001` rebuilt in a tight loop (#408 r5)."""
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"console": {"refresh_seconds": 0.001}}))
    errors = check_config(str(path))
    assert errors and errors[0].startswith("console.refresh_seconds: must be at least 1 second"), errors


def test_a_non_finite_number_serve_never_reads_only_warns(tmp_path, caplog):
    """A `.nan` under an `x-` key, or under a key serve carries unread, is not
    a setting: it must not stop a build (#408 r5)."""
    path = tmp_path / "config.yaml"
    path.write_text("x-anchors: {a: .nan}\nretired: {b: .inf}\nadapters: []\n")
    with caplog.at_level("WARNING"):
        build_index(load_config(str(path)))
    assert "retired" in caplog.text
    assert [e for e in check_config(str(path)) if "finite" in e] == []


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


def test_values_interpolate_whole_embedded_and_escaped(tmp_path):
    """The private overlay supplies values a public fragment names; a list
    value replaces a whole string, `$$` is one `$`, and a regex's `$` stays."""
    d = _tree(tmp_path, {
        "_v.yaml": {"values": {"bucket": "b-1", "prefixes": ["/a/", "/b/"]}},
        "_demo.yaml": {"demo": {"redact": {"prefixes": "${prefixes}"}}},
        "s.yaml": {"name": "s", "kind": "object-store",
                   "config": {"bucket": "${bucket}", "url": "s3://${bucket}/k", "lit": "$${bucket}",
                              "re": "k$"}}})
    config = load_config(str(d))
    assert config["demo"] == {"redact": {"prefixes": ["/a/", "/b/"]}}
    assert config["adapters"][0]["config"] == {"bucket": "b-1", "url": "s3://b-1/k", "lit": "${bucket}",
                                               "re": "k$"}
    assert "values" not in config


@pytest.mark.parametrize("files, says", [
    # a fragment naming a value the overlay lost would otherwise read bucket "${b}"
    ({"s.yaml": {"name": "s", "kind": "object-store", "config": {"bucket": "${b}"}}},
     "adapters[0].config.bucket: names a ${value} that `values:` does not declare"),
    ({"_v.yaml": {"values": {"l": [1]}},
      "s.yaml": {"name": "s", "kind": "object-store", "config": {"url": "s3://${l}"}}},
     "embeds a ${value} that is not text or an integer"),
    # a value outliving its last use is a second home nobody reads
    ({"_v.yaml": {"values": {"b": "x"}}, **SRC}, "values ['b']: declared but never named"),
    ({"_v.yaml": {"values": {"a-b": "x"}}, **SRC}, "a name is a letter or _"),
    ({"_v.yaml": {"values": ["x"]}, **SRC}, "values: must be a mapping"),
    ({"s.yaml": {"name": "s", "kind": "object-store", "config": {"url": "s3://${b/k"}}},
     "adapters[0].config.url: opens a ${ it does not close"),
])
def test_check_refuses_a_value_that_is_missing_unused_or_malformed(tmp_path, capsys, files, says):
    assert main(["config", "check", str(_tree(tmp_path, files))]) == 1
    assert says in capsys.readouterr().out


def test_a_preset_base_key_the_deployment_also_sets_is_refused(tmp_path, monkeypatch):
    """A preset's pages merge by id with the deployment's; any other base key
    has one owner, so the deployment cannot silently override a preset."""
    presets = tmp_path / "presets"
    (presets / "p").mkdir(parents=True)
    (presets / "p" / "_pages.yaml").write_text(yaml.safe_dump({"pages": {"a": PAGE},
                                                                "home": {"areas": []}}))
    (presets / "p" / "src.yaml").write_text(yaml.safe_dump({"name": "src", "kind": "object-store"}))
    (presets / "bad").mkdir()
    (presets / "bad" / "_v.yaml").write_text(yaml.safe_dump({"values": {"x": "y"}}))
    monkeypatch.setattr(config_dir, "PRESETS_DIR", str(presets))
    ok = _tree(tmp_path, {"_base.yaml": {"presets": ["p"], "pages": {"b": PAGE}}})
    assert list(load_config(str(ok))["pages"]) == ["a", "b"]
    (ok / "_home.yaml").write_text(yaml.safe_dump({"home": {"areas": []}}))
    assert "['home']: redefined" in check_config(str(ok))[0]
    (ok / "_home.yaml").unlink()
    (ok / "_base.yaml").write_text(yaml.safe_dump({"presets": ["bad", "p"]}))
    assert "preset bad ['values']: only the deployment declares these" in check_config(str(ok))[0]


def test_the_nousergon_preset_builds_given_a_value_for_each_name_it_references(tmp_path):
    """The public preset fails here, not on the box, when a fragment breaks or
    names a value no deployment can know about; and it holds no account id."""
    names: set[str] = set()
    for path in sorted((Path(config_dir.PRESETS_DIR) / "nousergon").glob("*.yaml")):
        text = path.read_text()
        assert not re.search(r"(?<!\d)\d{12}(?!\d)", text), path.name
        names.update(re.findall(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text))
    values = {n: (["/p/"] if n.endswith("_prefixes") else f"v-{n}".replace("_", "-")) for n in sorted(names)}
    d = _tree(tmp_path, {"_base.yaml": {"presets": ["aws", "nousergon"], "values": values}})
    assert check_config(str(d)) == []
