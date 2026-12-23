"""`values:` and `${name}`, and deployment bases that carry base fragments.

The failures these guard: a public base naming a private value the
deployment never supplied (a bucket read as the literal `${b}`), a value
outliving its last use, and a deployment silently overriding a base.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from console import config_dir
from console.adapters import git_host
from console.model.envelope import AdapterStatus
from console.__main__ import main
from console.config import check_config, load_config
from tests.test_config_dir import PAGE, SRC, _tree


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


def _src(url: str) -> dict[str, object]:
    return {"s.yaml": {"name": "s", "kind": "object-store", "config": {"url": url}}}


@pytest.mark.parametrize("files, says", [
    # a fragment naming a value the overlay lost would otherwise read bucket "${b}"
    (_src("s3://${b}/k"), "adapters[0].config.url ${b}: names a value `values:` does not declare"),
    ({"_v.yaml": {"values": {"l": [1]}}, **_src("s3://${l}")},
     "adapters[0].config.url ${l}: embeds a value that is not text or an integer"),
    # Compose's default and error forms, and names it refuses, are not values here
    (_src("s3://${}/k"), "adapters[0].config.url: holds a malformed ${...} reference"),
    (_src("s3://${a b}/k"), "adapters[0].config.url: holds a malformed ${...} reference"),
    (_src("s3://${a:-x}/k"), "adapters[0].config.url: holds a malformed ${...} reference"),
    (_src("s3://${b/k"), "adapters[0].config.url: opens a ${ it does not close"),
    # a value outliving its last use is a second home nobody reads
    ({"_v.yaml": {"values": {"b": "x"}}, **SRC}, "values ['b']: declared but never named"),
    ({"_v.yaml": {"values": {"a-b": "x"}}, **SRC}, "a name is a letter or _"),
    ({"_v.yaml": {"values": ["x"]}, **SRC}, "values: must be a mapping"),
    ({"_a.yaml": {"bases": ["nope"]}, **SRC}, "bases: names a base the package does not ship"),
])
def test_check_refuses_a_value_that_is_missing_unused_or_malformed(tmp_path, capsys, files, says):
    assert main(["config", "check", str(_tree(tmp_path, files))]) == 1
    assert says in capsys.readouterr().out


def test_a_base_key_the_deployment_also_sets_is_refused(tmp_path, monkeypatch):
    """A base's pages merge by id with the deployment's; any other base key
    has one owner, so the deployment cannot silently override a base."""
    bases = tmp_path / "bases"
    (bases / "p").mkdir(parents=True)
    (bases / "p" / "_pages.yaml").write_text(yaml.safe_dump({"pages": {"a": PAGE},
                                                              "home": {"areas": []}}))
    (bases / "p" / "src.yaml").write_text(yaml.safe_dump({"name": "src", "kind": "object-store"}))
    (bases / "bad").mkdir()
    (bases / "bad" / "_v.yaml").write_text(yaml.safe_dump({"values": {"x": "y"}}))
    monkeypatch.setattr(config_dir, "BASES_DIR", str(bases))
    ok = _tree(tmp_path, {"_base.yaml": {"presets": ["aws"], "bases": ["p"], "pages": {"b": PAGE}}})
    config = load_config(str(ok))
    assert list(config["pages"]) == ["a", "b"]
    # presets first, then bases, then the deployment
    assert [a["name"] for a in config["adapters"]][-2:] == ["states-metrics", "src"]
    (ok / "_home.yaml").write_text(yaml.safe_dump({"home": {"areas": []}}))
    assert "['home']: redefined" in check_config(str(ok))[0]
    (ok / "_home.yaml").unlink()
    (ok / "_base.yaml").write_text(yaml.safe_dump({"bases": ["bad", "p"]}))
    assert "base bad ['values']: only the deployment declares these" in check_config(str(ok))[0]


def test_the_nousergon_base_builds_given_a_value_for_each_name_it_references(tmp_path):
    """The public base fails here, not on the box, when a fragment breaks or
    names a value no deployment can know about; and it holds no account id
    and restates none of the (invented) values `config check` compares it with."""
    names: set[str] = set()
    for path in sorted((Path(config_dir.BASES_DIR) / "nousergon").glob("*.yaml")):
        text = path.read_text()
        assert not re.search(r"(?<!\d)\d{12}(?!\d)", text), path.name
        names.update(re.findall(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)\}", text))
    values = {n: (["/p/"] if n.endswith("_prefixes") else f"v-{n}".replace("_", "-")) for n in sorted(names)}
    d = _tree(tmp_path, {"_base.yaml": {"presets": ["aws"], "bases": ["nousergon"], "values": values},
                         **DEPLOYMENT_KEYS})
    assert check_config(str(d)) == []


#: What a deployment of the `nousergon` base sets of the keys it leaves to it (`!deployment`).
#: Repository names and command words that recur across the base: no `values:` list could pass.
_TOKEN = ["helper", "--config", "app.yaml", "--mode", "issues-read", "token", "{repo}"]
DEPLOYMENT_KEYS = {
    "_actions.yaml": {"actions": {"repo": "asks", "pr_repos": ["crucible"], "token_command": _TOKEN, "write_token_command": [*_TOKEN[:4], "w", "token", "{repo}"]}},
    "merged-prs.yaml": {"name": "merged-prs", "kind": "git-host",
                        "config": {"repos": ["crucible", "nousergon-lib"], "token_command": _TOKEN}}}


@pytest.mark.parametrize("drop, says", [
    ("merged-prs.yaml", "adapters[merged-prs].config.repos"),
    ("_actions.yaml", "actions.token_command"),
])
def test_a_key_the_base_leaves_to_the_deployment_is_named_when_unset(tmp_path, drop, says):
    """A base that leaves a deployment fact out must not build as if it had one."""
    files = {k: v for k, v in DEPLOYMENT_KEYS.items() if k != drop}
    names = {n: "x" for p in (Path(config_dir.BASES_DIR) / "nousergon").glob("*.yaml")
             for n in re.findall(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)\}", p.read_text())}
    d = _tree(tmp_path, {"_base.yaml": {"bases": ["nousergon"], "values": names}, **files})
    out = check_config(str(d))
    assert len(out) == 1 and says in out[0] and "leaves these keys to the deployment" in out[0]


def test_a_deployment_sets_only_the_keys_a_base_leaves_to_it(tmp_path, monkeypatch):
    """The deployment fills `!deployment` keys; every other key of that block stays the base's."""
    _base_with(tmp_path, monkeypatch, {
        "_a.yaml": "home: {areas: []}\nx-a: {keep: 1, cmd: !deployment }\n",
        "src.yaml": "name: src\nkind: object-store\nconfig: {bucket: b, list: !deployment }\n"})
    filled = {"_d.yaml": {"x-a": {"cmd": ["c", "{repo}"]}},
              "src.yaml": {"name": "src", "kind": "object-store", "config": {"list": ["a"]}}}
    (tmp_path / "ok").mkdir()
    config = load_config(str(_tree(tmp_path / "ok", {"_base.yaml": {"bases": ["b"]}, **filled})))
    assert config["x-a"] == {"keep": 1, "cmd": ["c", "{repo}"]}
    assert config["adapters"] == [{"name": "src", "kind": "object-store", "config": {"bucket": "b", "list": ["a"]}}]
    for i, (name, doc, says) in enumerate([
            ("_d.yaml", {"x-a": {"keep": 2, "cmd": []}}, "x-a.keep: is the base's"),
            ("_d.yaml", {"x-a": {"cmd": [], "more": 1}}, "x-a.more: is not a key the base declares"),
            ("src.yaml", {"name": "src", "kind": "git-host", "config": {"list": []}}, "adapters[src].kind: differs")]):
        (tmp_path / str(i)).mkdir()
        d = _tree(tmp_path / str(i), {"_base.yaml": {"bases": ["b"]}, **{**filled, name: doc}})
        assert says in check_config(str(d))[0]
    single = tmp_path / "config.yaml"  # one file need not give an adapter's kind
    single.write_text(yaml.safe_dump({"bases": ["b"], "x-a": {"cmd": ["c"]},
                                      "adapters": [{"name": "src", "config": {"list": ["a"]}}]}))
    assert "adapters[src].kind: differs" in check_config(str(single))[0]


def _base_with(tmp_path, monkeypatch, files: dict[str, str]):
    bases = tmp_path / "bases"
    (bases / "b").mkdir(parents=True)
    for name, text in files.items():
        (bases / "b" / name).write_text(text)
    monkeypatch.setattr(config_dir, "BASES_DIR", str(bases))


def test_check_refuses_a_private_value_restated_in_a_public_base(tmp_path, monkeypatch, capsys):
    """A value the overlay keeps private, written into the public base in any
    YAML spelling or case, would ship in the package: refused by file and
    value name, and the refusal never prints the value."""
    _base_with(tmp_path, monkeypatch, {
        "_a.yaml": "home: {areas: []}\nx-a: '^Q\\d{7}$'\n",              # plain
        "_b.yaml": 'x-b: "^Q\\\\d{7}$"\n',                                # escaped double-quoted
        "_c.yaml": '"^Q\\\\d{7}$": 1\n',                                  # a key
        "_d.yaml": "# see /zz-space/\nx-d: 1\n",                          # a comment
        "_e.yml": "x-e: |\n  owner ZEDOPS\n",                             # a .yml block scalar
        "src.yaml": "name: src\nkind: object-store\nconfig: {u: '${pattern}${who}', p: '${ns}'}\n"})
    d = _tree(tmp_path, {"_base.yaml": {"bases": ["b"], "values": {
        "pattern": r"^Q\d{7}$", "ns": ["/zz-space/"], "who": "ZedOps"}}})
    assert main(["config", "check", str(d)]) == 1
    out = capsys.readouterr().out
    for line in ("bases/b/_a.yaml: restates the value of values.pattern",
                 "bases/b/_b.yaml: restates the value of values.pattern",
                 "bases/b/_c.yaml: restates the value of values.pattern",
                 "bases/b/_d.yaml: restates the value of values.ns",
                 "bases/b/_e.yml: restates the value of values.who"):
        assert line in out
    for secret in (r"^q\d{7}$", "zz-space", "zedops"):
        assert secret not in out.lower()
    assert load_config(str(d))["adapters"][0]["config"]["u"]  # serve does not run the check


def test_the_public_org_url_is_not_a_namespace_value_leak(tmp_path, monkeypatch):
    """A namespace value that is also the public org path is not found in the
    org's own URL, in text or regex spelling."""
    _base_with(tmp_path, monkeypatch, {
        "_a.yaml": "home: {areas: []}\nx-u: https://github.com/nousergon/x\nx-r: 'https://github\\.com/nousergon/'\n",
        "src.yaml": "name: src\nkind: object-store\nconfig: {p: '${ns}'}\n"})
    d = _tree(tmp_path, {"_base.yaml": {"bases": ["b"], "values": {"ns": "/nousergon/"}}})
    assert check_config(str(d)) == []


def test_the_org_url_exemption_does_not_cover_another_host(tmp_path, monkeypatch):
    """Only the exact github.com host is the public org path: a namespace value in a
    URL on a host whose name ends in github.com is still a leak."""
    _base_with(tmp_path, monkeypatch, {
        "_a.yaml": "home: {areas: []}\nx-u: https://notgithub.com/nousergon/x\n",
        "_b.yaml": "x-r: 'cdn\\.github\\.com/nousergon/'\n",
        "_c.yaml": "x-p: https://evil.example/github.com/nousergon/x\n",
        "_d.yaml": "x-s: https://github.com/nousergon/a /nousergon/\n",
        "src.yaml": "name: src\nkind: object-store\nconfig: {p: '${ns}'}\n"})
    d = _tree(tmp_path, {"_base.yaml": {"bases": ["b"], "values": {"ns": "/nousergon/"}}})
    out = "\n".join(check_config(str(d)))
    assert "bases/b/_a.yaml: restates the value of values.ns" in out
    assert "bases/b/_b.yaml: restates the value of values.ns" in out
    assert "bases/b/_c.yaml: restates the value of values.ns" in out
    assert "bases/b/_d.yaml: restates the value of values.ns" in out


def test_a_longer_value_inside_the_org_url_is_still_a_leak(tmp_path, monkeypatch):
    """The exemption covers only the org path itself: a value that extends past it is refused."""
    _base_with(tmp_path, monkeypatch, {
        "_a.yaml": "home: {areas: []}\nx-u: https://github.com/nousergon/zz-deep/x\n",
        "src.yaml": "name: src\nkind: object-store\nconfig: {p: '${ns}'}\n"})
    d = _tree(tmp_path, {"_base.yaml": {"bases": ["b"], "values": {"ns": "/nousergon/zz-deep/"}}})
    assert "bases/b/_a.yaml: restates the value of values.ns" in "\n".join(check_config(str(d)))


@pytest.mark.parametrize("repos", [None, [], ""])
def test_an_empty_repo_list_is_unset_and_never_a_window_of_quiet_days(tmp_path, repos):
    """A null or empty `repos` would read no repository and count every day as 0 merges: config
    check names it unset, and the merged-PR adapter fails closed if one ever reaches it."""
    names = {n: "x" for p in (Path(config_dir.BASES_DIR) / "nousergon").glob("*.yaml")
             for n in re.findall(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)\}", p.read_text())}
    merged = DEPLOYMENT_KEYS["merged-prs.yaml"]
    files = {**DEPLOYMENT_KEYS, "merged-prs.yaml": {**merged, "config": {**merged["config"], "repos": repos}}}
    out = check_config(str(_tree(tmp_path, {"_base.yaml": {"bases": ["nousergon"], "values": names}, **files})))
    assert len(out) == 1 and "adapters[merged-prs].config.repos" in out[0]
    result = git_host.fetch({"org": "o", "repos": repos, "include_prs": True, "include_issues": False},
                            lister=lambda o, r: [], pr_lister=lambda o, r: [])
    assert result.status is AdapterStatus.FAILED


@pytest.mark.parametrize("value", [[], "", None, "   ", ["  "]])
def test_a_marked_key_set_through_a_value_that_resolves_empty_is_refused(tmp_path, monkeypatch, value):
    """`write_token_command: ${cmd}` with an empty `cmd` reads as set before interpolation and as
    no command after it: judged on the value serve reads, so serve and config check refuse it."""
    _base_with(tmp_path, monkeypatch, {"_a.yaml": "home: {areas: []}\nx-a: {keep: 1, cmd: !deployment }\n",
                                       "src.yaml": "name: src\nkind: object-store\n"})
    d = _tree(tmp_path, {"_base.yaml": {"bases": ["b"], "values": {"cmd": value}}, "_d.yaml": {"x-a": {"cmd": "${cmd}"}}})
    out = check_config(str(d))
    assert len(out) == 1 and "['x-a.cmd']: a base leaves these keys to the deployment" in out[0]
    with pytest.raises(config_dir.FragmentError, match=re.escape("['x-a.cmd']")):
        load_config(str(d))


@pytest.mark.parametrize("raw", ["   ", [], ["  "]])
def test_a_declared_but_blank_writer_command_is_refused_not_read_as_no_writer(raw):
    """A blank `write_token_command` must fail the config, never parse to "no writer" (ticks then 403)."""
    from console.index import actions
    with pytest.raises(actions.ActionsConfigError, match="names no command"):
        actions._command(raw, "write_token_command")
