"""`values:` and `${name}`, and presets that carry base fragments.

The failures these guard: a public preset naming a private value the
deployment never supplied (a bucket read as the literal `${b}`), a value
outliving its last use, and a deployment silently overriding a preset.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from console import config_dir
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
