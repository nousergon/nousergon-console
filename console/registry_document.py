"""One reader for the source shape "a YAML document naming many entities"
(`console-policy.md` §2.3, §2.5).

Two readers of the fleet's `ARTIFACT_REGISTRY.yaml` now exist and they are
halves of one row:

- `adapters/declared_registry.py` — the DECLARATION half: what is expected to
  exist, keyed by the document's own id field.
- `adapters/object_store.py`'s `keys_from:` binding — the OBSERVATION half: a
  HEAD per declared key, emitting a claim under the SAME identifier.

**Why this is one module rather than two private copies.** The merge in §2.5
is by identifier, so the two halves meet only while they agree, exactly, about
how the document is walked (`entries_field`), which of the two top-level
shapes it is in, and which field is the id. A second copy of that walk is not
a duplication of convenience — the first time the copies disagree by one
character the halves stop merging and the surface renders a declared row that
nothing observed BESIDE an observed row nothing declared, which is the defect
class this whole slice exists to remove, wearing a new hat
(`shared-code-policy.md`'s second-adoption trigger, reached here for a reason
stronger than repetition).

Nothing in here knows any deployment's field names, bucket, keys or paths: the
caller passes the field names its own config declares (§2.3).

**Rows.** The other registry shape, a directory of one YAML row per entity,
is read by `read_rows`, the one reader for the `yaml-directory` adapter, the
namespace check and §9.8's onboarding census. A row it cannot read (bad YAML,
a repeated key, not a mapping) comes back as an error naming the file, never
a raise and never a skip: the adapter fails its own source with it, and
`config check` and `check-namespace` refuse the config, through each
adapter's `registry_errors` (`row_directory_errors` or `document_errors`).
"""
from __future__ import annotations

import os
from typing import Any, Mapping, cast

import yaml

from .config_dir import describe_read_error, load_yaml


def read_rows(directory: str) -> tuple[list[tuple[str, dict[str, object]]], list[str]]:
    """(file name, row) for every `*.yaml`/`*.yml` row in `directory`, in name
    order (an empty file is an empty row), and one error per row that cannot
    be read, naming the file."""
    rows: list[tuple[str, dict[str, object]]] = []
    errors: list[str] = []
    for fname in sorted(os.listdir(directory)):
        if not fname.endswith((".yaml", ".yml")):
            continue
        try:
            row: object = load_yaml(os.path.join(directory, fname)) or {}
        except (OSError, yaml.YAMLError) as exc:
            errors.append(f"{fname}: {describe_read_error(exc)}")
            continue
        if not isinstance(row, dict):
            errors.append(f"{fname}: a registry row must be a mapping, not {type(row).__name__}")
            continue
        rows.append((fname, cast("dict[str, object]", row)))
    return rows, errors


def row_directory_errors(path: str) -> list[str]:
    """Why the row directory at `path` cannot be read as `read_rows` reads
    it; empty when it reads clean or does not exist (a missing source is the
    serving build's FAILED `all`, a runtime fact)."""
    if not os.path.exists(path):
        return []
    if not os.path.isdir(path):
        return [f"{path}: is not a directory of registry rows"]
    return [f"{path}/{e}" for e in read_rows(path)[1]]


def document_errors(path: str) -> list[str]:
    """Why the registry document at `path` cannot be read as `load` reads it;
    empty when it reads clean or does not exist."""
    if not os.path.exists(path):
        return []
    if not os.path.isfile(path):
        return [f"{path}: is not a registry document"]
    try:
        _ = load(path)
    except (OSError, yaml.YAMLError) as exc:
        return [f"{path}: {describe_read_error(exc)}"]
    return []


def load(path: str) -> Any:
    """The parsed document. Raises — the caller decides what a source it
    cannot read renders as, and for both callers that is `FAILED`, never an
    empty result rendered as a fleet with no artifacts (§5.5)."""
    return load_yaml(path) or {}


def dig(raw: Any, dotted: str | None) -> Any:
    """Walk a dotted path (`observations.entries`) into a nested document.

    A path that does not resolve returns `[]` rather than raising: a document
    whose shape does not match the configured field names has no entries to
    offer, which the caller reports as such.
    """
    if not dotted:
        return raw
    cursor = raw
    for part in str(dotted).split("."):
        if not isinstance(cursor, Mapping) or part not in cursor:
            return []
        cursor = cursor[part]
    return cursor


def entries(raw: Any) -> list[tuple[str | None, Mapping[str, Any]]]:
    """`[(mapping-key-or-None, entry)]`. Both natural top-level shapes are
    accepted (mirrors `model/descriptor.py`'s "one mapping or a list of them" —
    a format that rejects a defensible spelling is a format people work
    around):

    - a list of entry mappings, each carrying its own id
    - a mapping of id -> entry, the mapping key supplying `entry_id`'s fallback
    """
    if isinstance(raw, list):
        return [(None, e) for e in raw if isinstance(e, Mapping)]
    if isinstance(raw, Mapping):
        return [(str(k), v) for k, v in raw.items() if isinstance(v, Mapping)]
    return []


def entry_id(
    entry: Mapping[str, Any], mapping_key: str | None, id_field: str,
) -> str | None:
    val = entry.get(id_field)
    if val:
        return str(val)
    if mapping_key is not None:
        return str(mapping_key)
    return None


def read(
    path: str, entries_field: str | None, id_field: str,
) -> list[tuple[str, Mapping[str, Any]]]:
    """`[(id, entry)]` — the whole walk in one call, for a caller that needs
    only identified entries. Entries with no resolvable id are dropped; a
    caller that must COUNT them walks the three steps itself."""
    raw = dig(load(path), entries_field)
    out: list[tuple[str, Mapping[str, Any]]] = []
    for mapping_key, entry in entries(raw):
        eid = entry_id(entry, mapping_key, id_field)
        if eid:
            out.append((eid, entry))
    return out
