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
local paths, and every name and id unique (`config.repeated_names`).

**Presets and deployment bases.** A top-level `presets: [<name>, ...]` adds
the fragments the package ships under `console/presets/<name>/`, and
`bases: [<name>, ...]` those under `console/bases/<name>/`, ahead of the
deployment's own (presets, then bases, then the deployment), by the same
rules as one directory: a base key has one owner across all of them,
`MERGED_KEYS` merge by id, and adapters keep that order. A name given twice
is an error; an adapter name, page id or base key two of them declare is
refused like any other repeat. Neither may carry `presets:`, `bases:` or
`values:`, which only the deployment declares.

A preset carries only what any deployment of that platform wants and no
deployment fact: `aws` is the Lambda, EventBridge and Step Functions
CloudWatch instances, in the region the AWS SDK resolves for the process.
A deployment base is one deployment's public definition, its pages and
sources, with every private value named as `${name}` for the deployment's
`values:` to supply: `nousergon` is the Nous Ergon fleet's. Bases ship in the
wheel for now; nousergon-console#416 moves them out.

**Values.** The deployment declares its private values once, as a top-level
`values:` mapping of name to value, and any config string (a base's or the
deployment's own) names one as `${name}`: Compose's interpolation syntax in
the role of a Helm values file, so the public definition ships in the
package and the private overlay supplies only values. A string that is
exactly `${name}` becomes the value, whatever its type (a list of prefixes);
inside longer text the value must be text or an integer. As in Compose, `$$`
is a literal `$` and an unclosed `${` is an error; only the braced form
interpolates, so a regex's `$` anchor needs no escape. A reference that is
not a value name (`${}`, `${a b}`, Compose's `${a:-x}` default form) is
refused as malformed. Only values
interpolate, never keys, and a value is never itself read for references. A
reference `values:` does not declare is an error at its key path; a value no
string names is reported as unused (`config check` refuses it, serve warns),
so a value cannot outlive its last use.

**No value in a public base.** `config check` refuses a base that restates
one of the deployment's values (`base_leaks`), naming the base file and the
value's name, never the value: a private value written into the public base
is published the moment the package is. Each value (each item of a list
value) is matched, ignoring case, against the raw text of every base file,
comments included, and against every key and string the file parses to, so
another YAML spelling (an escaped double-quoted string, a block scalar, a
key) is still found. An occurrence wholly inside an `https://github.com/nousergon/`
URL prefix (text or regex spelling) is exempt: it is the public org path,
which a namespace value can share. The scheme fixes the host, and a longer
value or any other occurrence is still a leak.

**Deployment-owned keys.** A deployment fact that is not one private
string (a list of repositories, a credential command) has no place in a
public base, and a value cannot carry it: `config check` matches each item
of a list value against the base's text, and common words recur there. So a
base leaves such a key to the deployment by writing it as `!deployment`
(Helm's `required`, spelled as a YAML tag the way Compose spells `!reset`).
The deployment then sets it by declaring the same top-level key, or an
adapter of the same name and kind, holding only the keys the base marks;
every other key stays the base's, and setting one is refused by key path,
so the one-owner rule above still holds. A marked key the deployment does
not set, or sets to null or an empty string, list or mapping, is refused by
key path, by `serve` and `config check` alike. That is judged after `${name}`
interpolation (`require_set`), on the value serve reads, so a `${name}`
whose value is empty is refused too. Only a key of a mapping
reached through top-level keys and adapter names can be set: a mark inside a
list item or under a merged key (`pages`) has no way to be set, so it is
always refused as unset, never read as empty. What a
deployment sets this way is its own config, not a value: nothing of it is in
the base for `config check` to find.

**Duplicate keys.** Every YAML document the console reads (each fragment, a
single `config.yaml`, registry rows and registry documents) is read by one
loader, which refuses a mapping holding two keys that are one key. PyYAML's
safe loader keeps the last value silently, so a page id declared twice in
one file would vanish before any later check could see it. Two keys are one
key when a Python dict cannot hold both (`1` and `true`, `1` and `1.0`) or
when they are one id (`entry_id`: `1` and `'1'`, since every id-keyed block
keys, looks up and routes by the id as text). This is the one home of that
rule for every mapping, so no block parser repeats it. Both raise
`DuplicateKeyError`, reported by type and line only (`describe_read_error`),
since a parser's text can quote input.

**No merge keys in config.** A config file may not use YAML's `<<` merge
key (`load_config_yaml`). A repeated `<<` keeps one mapping and silently
drops the other (`pages: {<<: *a, <<: *b}` lost page A), and an explicit key
silently overrides a merged one. YAML 1.2 removed `<<`, and strict loaders
refuse it. An anchor and an alias (`&a`, `*a`) still work, and the
deployment's own `x-` keys can hold them.
"""
from __future__ import annotations

import copy
import io
import os
import re
from collections.abc import Callable, Hashable, Iterator, Mapping
from typing import Any, cast

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from .refusal import refused

#: Where the package's preset fragment directories live.
PRESETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets")

#: Where the package's deployment base directories live.
BASES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bases")

#: Filename prefix of a base fragment (non-adapter top-level keys).
BASE_PREFIX = "_"

#: Top-level keys more than one base fragment may carry, merged by id. `pages`
#: is one so that each page set is its own file and two page sets built at
#: once never edit the same file.
MERGED_KEYS = frozenset({"pages"})

#: Top-level keys only the deployment declares, never a preset or a base.
DEPLOYMENT_KEYS = frozenset({"presets", "bases", "values"})

#: `$$` (a literal `$`), `${name}`, or a `${` with no closing brace.
_REFERENCE = re.compile(r"\$(?:(\$)|\{([^}]*)\}|\{)")

#: A value's name: Compose's variable-name rule.
VALUE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

#: The public org URL, in text or regex spelling. The scheme fixes the host as exactly github.com
#: (no userinfo, no other host's suffix); only a value occurrence that lies wholly inside one of
#: these spans is exempt, so a longer value or a second occurrence is still a leak.
_ORG_URL = re.compile(r"https://github(?:\\?\.)com/nousergon/", re.IGNORECASE)


_MERGE_TAG = "tag:yaml.org,2002:merge"


def entry_id(key: object) -> str:
    """The id of a declared entry, as text: the form every id-keyed block is
    keyed, looked up and routed by (a page's `/page/<id>`), and every name
    compared by. So `1` and `'1'` are one id. Three places compare ids, all in
    this form: the YAML loader, for every mapping key (`_UniqueKeyLoader`);
    the cross-fragment merge in `assemble`; and `config.repeated_names`, for
    every name or id `construct` produces."""
    return str(key)


def entries(raw: Mapping[object, object]) -> list[tuple[str, object]]:
    """(id, declaration) for every entry of an id-keyed block, in order, its
    id by `entry_id`. The loader has already refused two keys that are one
    id."""
    return [(entry_id(key), value) for key, value in raw.items()]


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


class MergeKeyError(ConstructorError):
    """A config mapping uses YAML's `<<` merge key."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """`yaml.SafeLoader` that refuses a mapping holding two keys that are one
    key: one a Python dict cannot hold apart, or one id (`entry_id`)."""

    def construct_mapping(
            self, node: MappingNode, deep: bool = False,
    ) -> dict[Hashable, Any]:  # pyright: ignore[reportExplicitAny] - the stub's own type
        # Python-equal key -> its (type, key); and each key's id as text.
        seen: dict[object, tuple[type, object]] = {}
        ids: set[str] = set()
        for key_node, _ in node.value:
            if key_node.tag == _MERGE_TAG:
                self.merge_key(node, key_node)
                continue
            key = cast("object", self.construct_object(key_node, deep=deep))  # pyright: ignore[reportUnknownMemberType]
            try:
                first = seen.get(key)
            except TypeError:  # unhashable: the base class names it
                continue
            if first is None and entry_id(key) not in ids:
                seen[key] = (type(key), key)
                ids.add(entry_id(key))
                continue
            problem = ("found duplicate key" if first == (type(key), key) else
                       "found two keys that are one key in the loaded config")
            raise DuplicateKeyError("while constructing a mapping", node.start_mark,
                                    problem, key_node.start_mark)
        return super().construct_mapping(node, deep)

    def merge_key(self, node: MappingNode, key_node: yaml.Node) -> None:
        """A merge key in a document that is not config: merged as YAML 1.1
        reads it (a registry document is another tool's output)."""


class _ConfigLoader(_UniqueKeyLoader):
    """The loader for config: also refuses YAML's `<<` merge key."""

    def merge_key(self, node: MappingNode, key_node: yaml.Node) -> None:
        raise MergeKeyError("while constructing a mapping", node.start_mark,
                            "found a `<<` merge key, which config does not take",
                            key_node.start_mark)


class Unset:
    """A key a base leaves to the deployment (`!deployment`), until the deployment sets it."""

    def __repr__(self) -> str:
        return DEPLOYMENT_TAG


#: The tag a base writes for a key the deployment sets, and the one value it loads as.
DEPLOYMENT_TAG = "!deployment"
UNSET = Unset()


class Filled:
    """What the deployment set for a `!deployment` key, held until `require_set`
    judges its value after `${name}` interpolation, the value serve reads."""

    def __init__(self, value: object) -> None:
        self.value = value


def _construct_unset(loader: yaml.SafeLoader, node: yaml.Node) -> Unset:
    if not isinstance(node, yaml.ScalarNode) or loader.construct_scalar(node):
        raise ConstructorError(None, None, "found a `!deployment` key that holds a value", node.start_mark)
    return UNSET


_ConfigLoader.add_constructor(DEPLOYMENT_TAG, _construct_unset)


def load_yaml_text(text: str, name: str) -> object:
    """The YAML document `text`, read from `name` (a path or an `s3://` URI,
    which an error's mark names); raises `yaml.YAMLError` (naming the source
    and line) on two keys that are one key."""
    stream = io.StringIO(text)
    stream.name = name  # read by yaml.Reader for its marks
    return cast("object", yaml.load(stream, Loader=_UniqueKeyLoader))  # noqa: S506 - a SafeLoader


def load_config_yaml(path: str) -> object:
    """A config file at `path`: as `load_yaml_text`, and a `<<` merge key raises
    `yaml.YAMLError` too."""
    with open(path) as fh:
        return cast("object", yaml.load(fh, Loader=_ConfigLoader))  # noqa: S506 - a SafeLoader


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


class _Combined:
    """Base fragments and adapters combined by the directory rules: a base
    key has one owner, a `MERGED_KEYS` id one declaration, and adapters keep
    their order."""

    def __init__(self) -> None:
        self.base: dict[str, object] = {}
        self.merged: dict[str, dict[str, object]] = {}
        self.owners: dict[tuple[str, str], str] = {}
        self.adapters: list[object] = []

    def add_base(self, label: str, doc: dict[str, object]) -> None:
        overlap = sorted((set(doc) & set(self.base)) - MERGED_KEYS)
        if overlap:
            raise refused(FragmentError, f"{label} {overlap}", "redefined from an earlier base fragment")
        doc = dict(doc)
        for key in sorted(MERGED_KEYS & set(doc)):
            part = doc.pop(key)
            if not isinstance(part, dict):
                raise refused(FragmentError, f"{label} {key}", "must be a mapping of id to declaration")
            found = dict(entries(cast("dict[object, object]", part)))
            into = self.merged.setdefault(key, {})
            self.base.setdefault(key, into)
            twice = sorted(set(found) & set(into))
            if twice:
                by = sorted({self.owners[(key, i)] for i in twice})
                raise refused(FragmentError, f"{label} {key} {twice} (also in {', '.join(by)})",
                              "already declared")
            into.update(found)
            self.owners.update({(key, i): label for i in found})
        self.base.update(doc)

    def add_deployment(self, doc: dict[str, object], adapters: list[object]) -> None:
        """The deployment's keys and adapters. One a preset or base also
        declares sets that one's `!deployment` keys (`_fill`); where that one
        marks none, it is refused as a repeat, like any other."""
        own = dict(doc)
        for key in sorted(set(own) & set(self.base) - MERGED_KEYS):
            if _marks(self.base[key]):
                self.base[key] = _fill(self.base[key], own.pop(key), key)
        self.add_base("the deployment", own)
        named = {entry_id(cast("dict[str, object]", a).get("name")): i
                 for i, a in enumerate(self.adapters) if isinstance(a, dict)}
        for adapter in adapters:
            given = dict(cast("dict[str, object]", adapter)) if isinstance(adapter, dict) else {}
            i = named.get(entry_id(given.get("name")))
            base = cast("dict[str, object]", self.adapters[i]) if i is not None else {}
            if i is None or not _marks(base):
                self.adapters.append(cast("object", adapter))
                continue
            where = f"adapters[{entry_id(given.pop('name'))}]"
            if given.pop("kind", None) != base.get("kind"):
                raise refused(FragmentError, f"{where}.kind", "differs from the base adapter it sets keys of")
            self.adapters[i] = _fill(base, given, where)

    def config(self) -> dict[str, object]:
        return {**self.base, "adapters": self.adapters}


def _marks(node: object) -> bool:
    """Whether `node` holds a key the base leaves to the deployment."""
    if isinstance(node, Unset):
        return True
    if isinstance(node, dict):
        return any(_marks(v) for v in cast("dict[object, object]", node).values())
    if isinstance(node, list):
        return any(_marks(v) for v in cast("list[object]", node))
    return False


def _fill(base: object, given: object, where: str) -> object:
    """`base` with each `!deployment` key set from `given`, which may set no other key."""
    if isinstance(base, Unset):
        return Filled(given)
    if not (isinstance(base, dict) and isinstance(given, dict)):
        raise refused(FragmentError, where, "is the base's; a deployment sets only the keys it marks !deployment")
    out = dict(cast("dict[object, object]", base))
    for key, value in cast("dict[object, object]", given).items():
        if key not in out:
            raise refused(FragmentError, f"{where}.{key}", "is not a key the base declares for the deployment")
        out[key] = _fill(out[key], value, f"{where}.{key}")
    return out


def _empty(value: object) -> bool:
    """Helm's `required`: null, a blank string, or a list or mapping holding
    nothing but such values, is not set."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return all(_empty(v) for v in cast("list[object]", value))
    if isinstance(value, dict):
        return all(_empty(v) for v in cast("dict[object, object]", value).values())
    return False


def _unset_paths(node: object, where: str) -> Iterator[str]:
    if isinstance(node, Unset) or (isinstance(node, Filled) and _empty(node.value)):
        yield where
    elif isinstance(node, Filled):
        yield from _unset_paths(node.value, where)
    elif isinstance(node, dict):
        for key, value in cast("dict[object, object]", node).items():
            yield from _unset_paths(value, f"{where}.{key}" if where else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(cast("list[object]", node)):
            named = cast("dict[str, object]", value).get("name", i) if isinstance(value, dict) else i
            yield from _unset_paths(cast("object", value), f"{where}[{entry_id(named)}]")


def _unwrap(node: object) -> object:
    if isinstance(node, Filled):
        return node.value
    if isinstance(node, dict):
        return {k: _unwrap(v) for k, v in cast("dict[object, object]", node).items()}
    if isinstance(node, list):
        return [_unwrap(v) for v in cast("list[object]", node)]
    return node


def require_set(config: dict[str, object]) -> dict[str, object]:
    """`config` (already interpolated), once every key a base leaves to the
    deployment holds a value that is not null or empty, as serve reads it.
    Raises `FragmentError` naming each one that does not."""
    unset = list(_unset_paths(config, ""))
    if unset:
        raise refused(FragmentError, f"{unset}", "a base leaves these keys to the deployment (!deployment); set each")
    return cast("dict[str, object]", _unwrap(config))


def assemble(directory: str) -> dict[str, object]:
    """The config a `config.d/` directory declares. Raises `FragmentError`."""
    names = fragment_files(directory)[0]
    if not names:
        raise refused(FragmentError, directory, "holds no *.yaml fragments")
    combined = _Combined()
    for fname in names:
        raw = load_config_yaml(os.path.join(directory, fname))
        if not isinstance(raw, dict):
            raise refused(FragmentError, fname, 'a fragment must be a mapping')
        doc = cast("dict[str, object]", raw)
        if fname.startswith(BASE_PREFIX):
            if "adapters" in doc:
                raise refused(FragmentError, fname, 'a base fragment must not carry `adapters:`; declare each adapter in its own file')
            combined.add_base(fname, doc)
            continue
        name, kind = doc.get("name"), doc.get("kind")
        if not name or not kind:
            raise refused(FragmentError, fname, 'an adapter fragment needs `name` and `kind`')
        combined.adapters.append(doc)
    return combined.config()


def _names(raw: object, key: str) -> list[str]:
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in cast("list[object]", raw)):
        raise refused(FragmentError, key, "must be a list of names")
    names = cast("list[str]", raw)
    if len(set(names)) != len(names):
        if key == "presets":
            raise refused(FragmentError, key, "names a preset more than once")
        raise refused(FragmentError, key, "names a base more than once")
    return names


def with_presets(config: dict[str, object]) -> dict[str, object]:
    """`config` with each named preset's, then each named base's, fragments
    ahead of its own, which set the keys they leave to it (`!deployment`):
    each set one is held as `Filled`, for `require_set` to judge after
    interpolation. Raises `FragmentError` on an unknown or repeated name, a
    declaration two of them make, or a key the deployment may not set."""
    config = dict(config)
    # The packaged fragment sets, in load order: key, what one is called, directory.
    named = [("presets", "preset", PRESETS_DIR, config.pop("presets", None)),
             ("bases", "base", BASES_DIR, config.pop("bases", None))]
    if all(raw is None for *_, raw in named):
        return config
    combined = _Combined()
    for key, what, directory, raw in named:
        if raw is None:
            continue
        available = sorted(os.listdir(directory))
        for name in _names(raw, key):
            if name not in available and key == "presets":
                raise refused(FragmentError, key, "names a preset the package does not ship (see console/presets/)")
            if name not in available:
                raise refused(FragmentError, key, "names a base the package does not ship (see console/bases/)")
            part = assemble(os.path.join(directory, name))
            held = sorted(DEPLOYMENT_KEYS & set(part))
            if held:
                raise refused(FragmentError, f"{what} {name} {held}", "only the deployment declares these")
            combined.adapters.extend(cast("list[object]", part.pop("adapters")))
            combined.add_base(f"{what} {name}", part)
    combined.add_deployment({k: v for k, v in config.items() if k != "adapters"},
                            cast("list[object]", config.get("adapters") or []))
    return combined.config()


def interpolate(config: dict[str, object]) -> tuple[dict[str, object], list[str]]:
    """`config` without its `values:`, each `${name}` in a string replaced by
    that value, and what `values:` declares that no string names (one line,
    or none). Raises `FragmentError` on a malformed `values:`, a reference it
    does not declare, or an embedded value that is not text or an integer."""
    config = dict(config)
    raw = config.pop("values", None)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise refused(FragmentError, "values", "must be a mapping of name to value", raw)
    values = dict(entries(cast("dict[object, object]", raw)))
    bad = sorted(n for n in values if not VALUE_NAME.match(n))
    if bad:
        raise refused(FragmentError, f"values {bad}", "a name is a letter or _, then letters, digits or _")
    used: set[str] = set()

    def lookup(name: str, where: str) -> object:
        if not VALUE_NAME.match(name):
            raise refused(FragmentError, where, "holds a malformed ${...} reference")
        if name not in values:
            raise refused(FragmentError, f"{where} ${{{name}}}", "names a value `values:` does not declare")
        used.add(name)
        return values[name]

    def one(where: str) -> Callable[[re.Match[str]], str]:
        def substitute(match: re.Match[str]) -> str:
            if match.group(1):
                return "$"
            if match.group(2) is None:
                raise refused(FragmentError, where, "opens a ${ it does not close")
            got = lookup(match.group(2), where)
            if isinstance(got, bool) or not isinstance(got, (str, int)):
                raise refused(FragmentError, f"{where} ${{{match.group(2)}}}",
                              "embeds a value that is not text or an integer", got)
            return str(got)
        return substitute

    def walk(node: object, where: str) -> object:
        if isinstance(node, Filled):
            return Filled(walk(node.value, where))
        if isinstance(node, dict):
            return {k: walk(v, f"{where}.{k}" if where else str(k))
                    for k, v in cast("dict[object, object]", node).items()}
        if isinstance(node, list):
            return [walk(v, f"{where}[{i}]") for i, v in enumerate(cast("list[object]", node))]
        if not isinstance(node, str):
            return node
        whole = _REFERENCE.fullmatch(node)
        if whole and whole.group(2) is not None:
            return copy.deepcopy(lookup(whole.group(2), where))
        return _REFERENCE.sub(one(where), node)

    out = cast("dict[str, object]", walk(config, ""))
    unused = sorted(set(values) - used)
    return out, [f"values {unused}: declared but never named as ${{name}}"] if unused else []


def _strings(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        for k, v in cast("dict[object, object]", node).items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for v in cast("list[object]", node):
            yield from _strings(v)
    elif isinstance(node, str):
        yield node


def base_leaks(bases: list[str], values: Mapping[str, object]) -> list[str]:
    """One line per base file that restates a value of `values` (each item
    of a list value), naming the file and the value's name, never the value.
    `bases` are names `with_presets` already accepted."""
    literals = [(name, str(item).casefold()) for name, value in values.items()
                for item in (cast("list[object]", value) if isinstance(value, list) else [value])]
    found: list[str] = []
    for base in bases:
        root = os.path.join(BASES_DIR, base)
        for directory, subdirs, _ in os.walk(root):
            subdirs.sort()
            for fname in fragment_files(directory)[0]:
                path = os.path.join(directory, fname)
                with open(path) as fh:
                    raw = fh.read()
                docs = list(yaml.load_all(raw, Loader=_ConfigLoader))  # noqa: S506 - a SafeLoader
                texts = [t.casefold() for t in (raw, *_strings(docs))]
                rel = os.path.relpath(path, BASES_DIR)
                found += sorted({f"bases/{rel}: restates the value of values.{name}"
                                 for name, lit in literals if any(_restates(t, lit) for t in texts)})
    return found


def _restates(text: str, literal: str) -> bool:
    """True when `literal` occurs in `text` anywhere but wholly inside a public org URL."""
    spans = [m.span() for m in _ORG_URL.finditer(text)]
    start = text.find(literal)
    while start >= 0 and literal:
        end = start + len(literal)
        if not any(a <= start and end <= b for a, b in spans):
            return True
        start = text.find(literal, start + 1)
    return False
