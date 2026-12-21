"""A config directory of fragments, assembled into the one config `serve` loads.

`--config` takes either a single `config.yaml` or a `config.d/` directory,
the drop-in pattern systemd (`*.conf.d/`) and nginx (`conf.d/`) use: one file
per adapter, so adding a source is adding a file and removing one is deleting
it, and two people editing two adapters never touch the same file.

The rules, which every deployment's fragments follow:

- Only `*.yaml` / `*.yml` files count, read in **filename order**. Filename
  order, not file content, decides adapter order, so the config a reviewer
  predicts from `ls` is the config that loads.
- A file whose name starts with `_` is a **base fragment**: a mapping holding
  non-adapter top-level keys (`console:`, `registry:`, `pages:`, ...). A
  top-level key may be set by one base fragment only; a second one is an
  error naming the file, never a silent override. Keys in `MERGED_KEYS` are
  the exception: each is a mapping of id to declaration merged by id across
  fragments, and an id declared twice is an error naming both files.
- Every other file is **one adapter**: a mapping with at least `name` and
  `kind`. Two adapters of one name is an error naming both files.
- An empty directory is an error: a config with no adapters renders exactly
  like a healthy, quiet fleet.

The result is a plain dict, the same shape `load_config` returns for a file.

**Presets.** A top-level `presets: [<name>, ...]` adds the adapter fragments
the package ships under `console/presets/<name>/`, ahead of the deployment's
own, under the same rules (an adapter name declared in both is an error). A
preset carries only what any deployment of that platform wants and no
deployment fact: `aws` is the Lambda, EventBridge and Step Functions
CloudWatch instances, reading the process region.
"""
from __future__ import annotations

import os
from typing import cast

import yaml

#: Where the package's preset fragment directories live.
PRESETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")

#: Filename prefix of a base fragment (non-adapter top-level keys).
BASE_PREFIX = "_"

#: Top-level keys more than one base fragment may carry, merged by id. `pages`
#: is one so that each page set is its own file and two page sets built at
#: once never edit the same file.
MERGED_KEYS = frozenset({"pages"})


class FragmentError(ValueError):
    """A config directory that cannot be assembled. The message names the file."""


def _read(path: str) -> object:
    with open(path) as fh:
        return cast("object", yaml.safe_load(fh))


def assemble(directory: str) -> dict[str, object]:
    """The config a `config.d/` directory declares. Raises `FragmentError`."""
    names = sorted(n for n in os.listdir(directory) if n.endswith((".yaml", ".yml")))
    if not names:
        raise FragmentError(f"{directory} holds no *.yaml fragments")
    base: dict[str, object] = {}
    merged: dict[str, dict[object, object]] = {}
    owners: dict[tuple[str, object], str] = {}
    adapters: list[dict[str, object]] = []
    seen: dict[str, str] = {}
    for fname in names:
        raw = _read(os.path.join(directory, fname))
        if not isinstance(raw, dict):
            raise FragmentError(f"{fname}: a fragment must be a mapping")
        doc = cast("dict[str, object]", raw)
        if fname.startswith(BASE_PREFIX):
            if "adapters" in doc:
                raise FragmentError(f"{fname}: a base fragment must not carry `adapters:`; "
                                    "declare each adapter in its own file")
            overlap = sorted((set(doc) & set(base)) - MERGED_KEYS)
            if overlap:
                raise FragmentError(f"{fname}: redefines {overlap} from an earlier base fragment")
            for key in sorted(MERGED_KEYS & set(doc)):
                part = doc.pop(key)
                if not isinstance(part, dict):
                    raise FragmentError(f"{fname}: `{key}:` must be a mapping of id to declaration")
                entries = cast("dict[object, object]", part)
                into = merged.setdefault(key, {})
                base.setdefault(key, into)
                twice = sorted(str(i) for i in set(entries) & set(into))
                if twice:
                    by = sorted({owners[(key, i)] for i in entries if i in into})
                    raise FragmentError(f"{fname}: {key} {twice} already declared by {', '.join(by)}")
                into.update(entries)
                owners.update({(key, i): fname for i in entries})
            base.update(doc)
            continue
        name, kind = doc.get("name"), doc.get("kind")
        if not name or not kind:
            raise FragmentError(f"{fname}: an adapter fragment needs `name` and `kind`")
        if str(name) in seen:
            raise FragmentError(f"{fname}: adapter {name!r} is already declared by {seen[str(name)]}")
        seen[str(name)] = fname
        adapters.append(doc)
    return {**base, "adapters": adapters}


def with_presets(config: dict[str, object]) -> dict[str, object]:
    """`config` with each named preset's adapters ahead of its own. Raises
    `FragmentError` on an unknown preset or an adapter name declared twice."""
    raw = config.pop("presets", None)
    if raw is None:
        return config
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in cast("list[object]", raw)):
        raise FragmentError("`presets:` must be a list of preset names")
    available = sorted(os.listdir(PRESETS_DIR))
    preset_adapters: list[object] = []
    for name in cast("list[str]", raw):
        if name not in available:
            raise FragmentError(f"unknown preset {name!r}; the package ships {available}")
        preset = assemble(os.path.join(PRESETS_DIR, name))
        preset_adapters.extend(cast("list[object]", preset["adapters"]))
    own = cast("list[object]", config.get("adapters") or [])
    names = [str(cast("dict[str, object]", a).get("name")) for a in [*preset_adapters, *own]
             if isinstance(a, dict)]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise FragmentError(f"adapter {twice} declared by a preset and by this config")
    return {**config, "adapters": [*preset_adapters, *own]}
