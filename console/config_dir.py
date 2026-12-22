"""A config directory of fragments, assembled into the one config `serve` loads.

`--config` takes either a single `config.yaml` or a `config.d/` directory,
the drop-in pattern systemd (`*.conf.d/`) and nginx (`conf.d/`) use: one file
per adapter, so adding a source is adding a file and removing one is deleting
it, and two people editing two adapters never touch the same file.

The rules, which every deployment's fragments follow:

- Only `*.yaml` / `*.yml` files count, read in **filename order**, and a
  dotfile never does (an editor's `.#name.yaml` lock file): the glob rule
  nginx's `include conf.d/*.conf` and systemd's `*.conf` drop-ins follow.
  Filename order, not file content, decides adapter order, so the config a
  reviewer predicts from `ls` is the config that loads. Anything else in the
  directory is not loaded, and `config check` names each such entry
  (`fragment_files`), so a `10-a.YAML` cannot pass for a loaded adapter.
- A file whose name starts with `_` is a **base fragment**: a mapping holding
  non-adapter top-level keys (`console:`, `registry:`, `pages:`, ...). A
  top-level key may be set by one base fragment only; a second one is an
  error naming the file, never a silent override. Keys in `MERGED_KEYS` are
  the exception: each is a mapping of id to declaration merged by id across
  fragments, and an id declared twice is an error naming both files.
- Every other file is **one adapter**: a mapping with at least `name` and
  `kind`, carrying only the keys an `adapters:` entry may carry
  (`config.ADAPTER_KEYS`).
- A directory that declares no adapter (none of its own and none from a
  preset) is an error: a config with no adapters renders exactly like a
  healthy, quiet fleet.

The result is a plain dict, the same shape `load_config` returns for a file,
and from here on both go through the same checks in `console/config.py`: the
known top-level and adapter keys (`config.unknown_keys`, so a stray key such
as an adapter's `name:` in a `_`-prefixed file is named instead of vanishing),
local paths, and adapter-name uniqueness in `validate_config`.

**Presets.** A top-level `presets: [<name>, ...]` adds the adapter fragments
the package ships under `console/presets/<name>/`, ahead of the deployment's
own. A preset named twice is an error; an adapter name a preset and the
deployment both declare fails `validate_config` like any other repeat. A
preset carries only what any deployment of that platform wants and no
deployment fact: `aws` is the Lambda, EventBridge and Step Functions
CloudWatch instances, in the region the AWS SDK resolves for the process.

**Duplicate keys.** Every fragment, and a single `config.yaml`, is read with
`load_yaml`, which refuses a mapping that names one key twice. PyYAML's safe
loader keeps the last value silently, so a page id declared twice in one file
would vanish before the cross-file checks above could see it. Keys are
compared by type and value, as YAML does: `1:` and `true:` are two keys, not
one repeated. A Python dict still cannot hold both (`1 == True`), so such a
pair is refused too. Both raise `DuplicateKeyError`, reported by type and
line only (`describe_read_error`), since a parser's text can quote input.

**Duplicate keys** in every other YAML document the console reads (registry
rows, registry documents) are refused by the same loader.
"""
from __future__ import annotations

import os
from collections.abc import Hashable, Mapping
from typing import Any, cast

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from .refusal import E, refused

#: Where the package's preset fragment directories live.
PRESETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")

#: Filename prefix of a base fragment (non-adapter top-level keys).
BASE_PREFIX = "_"

#: Top-level keys more than one base fragment may carry, merged by id. `pages`
#: is one so that each page set is its own file and two page sets built at
#: once never edit the same file.
MERGED_KEYS = frozenset({"pages"})


_MERGE_TAG = "tag:yaml.org,2002:merge"


def entry_id(key: object) -> str:
    """The id of an entry in a mapping of id to declaration: its key as text,
    the form every id-keyed block is keyed, looked up and routed by (a page's
    `/page/<id>`). `unique_entries` and the cross-fragment merge in
    `assemble` compare ids only in this form, so `1` and `'1'`, two YAML
    keys, are one id and refused as a repeat rather than one silently
    replacing the other."""
    return str(key)


def unique_entries(raw: Mapping[object, object], error: type[E], where: str
                   ) -> list[tuple[str, object]]:
    """(id, declaration) for every entry of an id-keyed block, in order, its
    id by `entry_id`. Two keys that are one id are refused with `error`.

    The one rule for every id-keyed block: `pages:`, `ticks:`, `products:`,
    `citations.aliases`, `sql_credentials:`, `demo.hide.facets`, and each
    merged block of a base fragment."""
    out: list[tuple[str, object]] = []
    seen: set[str] = set()
    for key, value in raw.items():
        eid = entry_id(key)
        if eid in seen:
            raise refused(error, f"{where}.{eid}", "declared twice (ids compare as text: 1 and '1' are one id)")
        seen.add(eid)
        out.append((eid, value))
    return out


class FragmentError(ValueError):
    """A config directory that cannot be assembled. The message names the file."""


class DuplicateKeyError(ConstructorError):
    """A mapping names one key twice (or two keys one Python dict cannot hold)."""


def describe_read_error(exc: OSError | yaml.YAMLError) -> str:
    """`exc` as its type and location only (file, line, column), never its
    text: a parser's message can quote the input it rejected."""
    mark = getattr(exc, "problem_mark", None)
    where = (f" in {mark.name}, line {mark.line + 1}, column {mark.column + 1}"
             if isinstance(mark, yaml.Mark) else "")
    if isinstance(exc, OSError):
        where = f" ({exc.strerror or 'error'}) on {exc.filename}" if exc.filename else ""
    return f"{type(exc).__name__}{where}"


class _UniqueKeyLoader(yaml.SafeLoader):
    """`yaml.SafeLoader` that refuses a mapping naming one key twice."""

    def construct_mapping(
            self, node: MappingNode, deep: bool = False,
    ) -> dict[Hashable, Any]:  # pyright: ignore[reportExplicitAny] - the stub's own type
        # Python-equal key -> the first (type, key) seen under it.
        seen: dict[object, tuple[type, object]] = {}
        for key_node, _ in node.value:
            if key_node.tag == _MERGE_TAG:
                continue
            key = cast("object", self.construct_object(key_node, deep=deep))  # pyright: ignore[reportUnknownMemberType]
            try:
                first = seen.get(key)
            except TypeError:  # unhashable: the base class names it
                continue
            if first is None:
                seen[key] = (type(key), key)
                continue
            # Same type and value: a repeated key. Otherwise two YAML keys one
            # dict cannot hold apart (`1` and `true`). Both are refused.
            problem = ("found duplicate key" if first == (type(key), key) else
                       "found two keys that are one key in the loaded config")
            raise DuplicateKeyError("while constructing a mapping", node.start_mark,
                                    problem, key_node.start_mark)
        return super().construct_mapping(node, deep)


def load_yaml(path: str) -> object:
    """The YAML document at `path`; raises `yaml.YAMLError` (naming the file
    and line) on a duplicate mapping key."""
    with open(path) as fh:
        return cast("object", yaml.load(fh, Loader=_UniqueKeyLoader))  # noqa: S506 - a SafeLoader


def fragment_files(directory: str) -> tuple[list[str], list[str]]:
    """(loaded, not loaded): the directory's entry names, each in name order.
    Loaded is every non-dot `*.yaml`/`*.yml` file; everything else (another
    suffix, a dotfile, a subdirectory) is not loaded."""
    loaded: list[str] = []
    skipped: list[str] = []
    for name in sorted(os.listdir(directory)):
        fragment = (not name.startswith(".") and name.endswith((".yaml", ".yml"))
                    and os.path.isfile(os.path.join(directory, name)))
        (loaded if fragment else skipped).append(name)
    return loaded, skipped


def assemble(directory: str) -> dict[str, object]:
    """The config a `config.d/` directory declares. Raises `FragmentError`."""
    names = fragment_files(directory)[0]
    if not names:
        raise refused(FragmentError, directory, "holds no *.yaml fragments")
    base: dict[str, object] = {}
    merged: dict[str, dict[str, object]] = {}
    owners: dict[tuple[str, str], str] = {}
    adapters: list[dict[str, object]] = []
    for fname in names:
        raw = load_yaml(os.path.join(directory, fname))
        if not isinstance(raw, dict):
            raise refused(FragmentError, fname, 'a fragment must be a mapping')
        doc = cast("dict[str, object]", raw)
        if fname.startswith(BASE_PREFIX):
            if "adapters" in doc:
                raise refused(FragmentError, fname, 'a base fragment must not carry `adapters:`; declare each adapter in its own file')
            overlap = sorted((set(doc) & set(base)) - MERGED_KEYS)
            if overlap:
                raise refused(FragmentError, f"{fname} {overlap}", "redefined from an earlier base fragment")
            for key in sorted(MERGED_KEYS & set(doc)):
                part = doc.pop(key)
                if not isinstance(part, dict):
                    raise refused(FragmentError, f"{fname} {key}", "must be a mapping of id to declaration")
                entries = dict(unique_entries(cast("dict[object, object]", part), FragmentError,
                                              f"{fname} {key}"))
                into = merged.setdefault(key, {})
                base.setdefault(key, into)
                twice = sorted(set(entries) & set(into))
                if twice:
                    by = sorted({owners[(key, i)] for i in twice})
                    raise refused(FragmentError, f"{fname} {key} {twice} (also in {', '.join(by)})",
                                  "already declared")
                into.update(entries)
                owners.update({(key, i): fname for i in entries})
            base.update(doc)
            continue
        name, kind = doc.get("name"), doc.get("kind")
        if not name or not kind:
            raise refused(FragmentError, fname, 'an adapter fragment needs `name` and `kind`')
        adapters.append(doc)
    return {**base, "adapters": adapters}


def with_presets(config: dict[str, object]) -> dict[str, object]:
    """`config` with each named preset's adapters ahead of its own. Raises
    `FragmentError` on an unknown preset or a preset named twice."""
    raw = config.pop("presets", None)
    if raw is None:
        return config
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in cast("list[object]", raw)):
        raise FragmentError("`presets:` must be a list of preset names")
    names = cast("list[str]", raw)
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise refused(FragmentError, "presets", "names a preset more than once")
    available = sorted(os.listdir(PRESETS_DIR))
    preset_adapters: list[object] = []
    for name in names:
        if name not in available:
            raise refused(FragmentError, "presets", "names a preset the package does not ship (see console/presets/)")
        preset = assemble(os.path.join(PRESETS_DIR, name))
        preset_adapters.extend(cast("list[object]", preset["adapters"]))
    own = cast("list[object]", config.get("adapters") or [])
    return {**config, "adapters": [*preset_adapters, *own]}
