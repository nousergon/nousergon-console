"""Config loading — the console's only source of topology (§1.1, §2.3).

Everything specific to a deployment lives in `config.yaml` (gitignored) and
nowhere else. The console reads it at start and derives the index, navigation,
search and relation graph from whatever the enabled adapters return — so
adding a component or a source is a config/registry edit, never a code edit
(§3.5). This module loads the file and instantiates the enabled adapters; it
holds no topology of its own.
"""
from __future__ import annotations

import dataclasses
import functools
import types
import typing
import logging
import math
import os
import socket
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from collections.abc import Collection, Iterator
from typing import Any, Callable, ParamSpec, TypeVar, cast

import yaml

from .refusal import describe as describe_refusal, finite_number, refused
from .adapters import (
    changelog_events,
    changelog_retro_feed,
    checks_envelope,
    cloudwatch_metrics,
    declared_registry,
    git_host,
    local_units,
    object_store,
    pipeline_reliability,
    s3_records,
    sql_query,
    sql_source,
    state_machine,
    yaml_directory,
)
from . import demo as demo_mode
from .config_dir import (FragmentError, assemble as assemble_fragments, base_leaks, describe_read_error,
                         entries, entry_id, fragment_files, interpolate, load_config_yaml,
                         require_set, with_presets)
from .drivers import KNOWN_DRIVERS, SOURCE_PREFIX as DRIVER_SOURCE_PREFIX, resolve_bindings
from .drivers.context import defaults as driver_defaults, is_s3
from .index import milestones as milestone_predicates
from .index import actions as your_actions
from .index import ticks as tick_lists
from .index import planner as delivery_planner
from .index import board as planning_board
from .index import current_plan
from .index import citations as citation_links
from .index import home as declared_home
from .index import notices as view_notices
from .index import pages as declared_pages
from .index import products as products_config
from .index import reports as report_feeds
from .index import triage as triage_overlay
from .index import baseline as exceptions_baseline
from .index.build import BuildStage, Supervisor, now_iso
from .index.graph import Index
from .index.onboarding import RegistryRead, compute_onboarding_cost
from .model.descriptor import Descriptor
from .model.envelope import AdapterResult, AdapterStatus
from .model.kinds import EXCEPTION_VALUES
from .qa.questions import measure as measure_answer_latency

#: Adapter registry — name → module with a `fetch` callable. Adding a source
#: is adding an adapter here (§2.3); no other wiring changes.
ADAPTERS = {
    "yaml-directory": yaml_directory,
    "git-host": git_host,
    "object-store": object_store,
    "local-units": local_units,
    "state-machine": state_machine,
    "pipeline-reliability": pipeline_reliability,
    "checks-envelope": checks_envelope,
    "cloudwatch-metrics": cloudwatch_metrics,
    "changelog-events": changelog_events,
    "changelog-retro-feed": changelog_retro_feed,
    "declared-registry": declared_registry,
    "sql-source": sql_source,
    "s3-records": s3_records,
    "sql-query": sql_query,
}


#: The top-level config keys, with the type the loader itself walks (`None`:
#: the block's own parser checks its shape). Any other key is unknown
#: (`unknown_keys`) unless it starts with `EXTENSION_PREFIX`.
TOP_LEVEL_KEYS: dict[str, type | None] = {
    "console": dict, "presets": list, "bases": list, "adapters": list, "registry": dict,
    "registries": list, "registry_manifest": None, "sql_credentials": None,
    "actions": None, "citations": None, "demo": None, "exceptions_baseline": None,
    "home": None, "milestones": None, "notices": None, "pages": None, "planner": None,
    "products": None, "reports": None, "ticks": None, "triage": None, "values": dict,
}

#: The keys one `adapters:` entry (and so one `config.d/` adapter fragment)
#: may carry. The adapter's own settings go under `config:`.
ADAPTER_KEYS = frozenset({"name", "kind", "enabled", "produces", "config"})

#: A key starting with this is the deployment's own (a YAML anchor holder,
#: data another tool reads) and is never unknown: Compose's `x-` extension
#: field rule.
EXTENSION_PREFIX = "x-"

_LOG = logging.getLogger(__name__)


def load_config(path: str) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """The config at `path`: one YAML file, or a `config.d/` directory of
    fragments assembled by `config_dir.assemble`, plus any named `presets:`,
    each `${name}` replaced from `values:` (`config_dir.interpolate`), with
    relative local paths resolved against the config's directory (raises
    `FragmentError`, or `yaml.YAMLError` on a duplicate key).

    The serving path: anything `unknown_keys` names is logged as one warning
    and carried along unread, so a deployment's config that loads today keeps
    loading. `config check` refuses it (`check_config`)."""
    config, unknown = _load(path, strict=False)
    if unknown:
        _LOG.warning("config.unknown path=%s ignored=%r", path, unknown)
    return config


def _load(path: str, *, strict: bool) -> tuple[dict[str, Any], list[str]]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """`load_config`'s config, and what `unknown_keys` names in it; `strict`
    (`config check`) adds each value a named base restates (`base_leaks`)."""
    if os.path.isdir(path):
        config, base = assemble_fragments(path), path
    else:
        raw: object = load_config_yaml(path) or {}
        if not isinstance(raw, dict):
            raise refused(FragmentError, path, 'a config must be a mapping')
        config, base = cast("dict[str, object]", raw), os.path.dirname(path)
    _check_shapes(config)
    bases, values = config.get("bases"), config.get("values")
    config, unused = interpolate(with_presets(config))
    config = require_set(config)
    _check_shapes(config)
    config = resolve_local_paths(config, os.path.abspath(base))
    unknown = [*unknown_keys(config, path), *unused]
    if strict and bases and values:  # both validated by the two calls above
        unknown += base_leaks(cast("list[str]", bases), cast("dict[str, object]", values))
    if os.path.isdir(path) and not config.get("adapters"):
        raise FragmentError("; ".join([f"{path} declares no adapter (no adapter fragment "
                                       "and no preset)", *unknown]))
    return cast("dict[str, Any]", config), unknown  # pyright: ignore[reportExplicitAny] - raw YAML


def _check_shapes(config: dict[str, object]) -> None:
    for key, shape in TOP_LEVEL_KEYS.items():
        value = config.get(key)
        if value is None or shape is None:
            continue
        if not isinstance(value, shape):
            if shape is dict:
                raise refused(FragmentError, key, "must be a mapping", value)
            raise refused(FragmentError, key, "must be a list", value)
        if key in ("adapters", "registries") and not all(
                isinstance(v, dict) for v in cast("list[object]", value)):
            raise refused(FragmentError, key, "must be a list of mappings")


#: `console` keys a release stopped reading. `repo_root` fed §9.8's git-history
#: census, which no longer exists (onboarding cost is unknown until registry
#: rows declare a date). Reported by `unknown_keys`, so `serve` warns and
#: `config check` refuses, rather than a deployment breaking on upgrade.
RETIRED_CONSOLE_KEYS = ("repo_root",)


def unknown_keys(config: dict[str, object], path: str) -> list[str]:
    """What the loader would carry along unread, one line each: a top-level
    key outside `TOP_LEVEL_KEYS`, an adapter key outside `ADAPTER_KEYS` (an
    adapter fragment's stray `pages:` is one), and, for a `config.d/`, an
    entry the directory holds but does not load (a subdirectory the config
    names as a local path excepted). `x-` keys are never unknown.

    The one home for "unknown"; its two callers differ only in severity, the
    Kubernetes field-validation split: `config check` (the strict gate CI and
    the release's qualification step run) reports each as an error, and the
    serving path (`load_config`) warns and keeps running."""
    def unknown(doc: dict[str, object], known: Collection[str]) -> list[str]:
        return sorted(str(k) for k in doc
                      if k not in known and not str(k).startswith(EXTENSION_PREFIX))

    found: list[str] = []
    top = unknown(config, TOP_LEVEL_KEYS)
    if top:
        found.append(f"unknown top-level key(s) {top}; expected some of "
                     f"{sorted(TOP_LEVEL_KEYS)} or an `{EXTENSION_PREFIX}` key")
    for ordinal, entry in enumerate(cast("list[dict[str, object]]", config.get("adapters") or []),
                                    start=1):
        stray = unknown(entry, ADAPTER_KEYS)
        if stray:
            found.append(f"adapter {entry.get('name') or ordinal}: unknown key(s) {stray}; "
                         f"an adapter carries {sorted(ADAPTER_KEYS)}, its settings under `config:`")
    console = config.get("console")
    retired = sorted(k for k in RETIRED_CONSOLE_KEYS
                     if isinstance(console, dict) and k in cast("dict[str, object]", console))
    if retired:
        found.append(f"console: retired key(s) {retired} are no longer read; delete them")
    if os.path.isdir(path):
        named = [os.path.abspath(p) for _, _, p in _local_paths(config)]
        for entry_name in fragment_files(path)[1]:
            full = os.path.abspath(os.path.join(path, entry_name))
            if os.path.isdir(full) and any(p == full or p.startswith(full + os.sep) for p in named):
                continue
            found.append(f"{entry_name}: not loaded; a config.d/ loads only its non-dot "
                         "*.yaml and *.yml files")
    return found


def _declared_paths(kind: object) -> Iterator[tuple[tuple[str, ...], bool]]:
    """(keys, is_registry) for each local path adapter `kind` declares."""
    module = ADAPTERS.get(str(kind))
    for attr, registry in (("LOCAL_PATHS", False), ("REGISTRY_PATHS", True)):
        for keys in cast("tuple[tuple[str, ...], ...]", getattr(module, attr, ())):
            yield keys, registry


def _local_path_slots(config: dict[str, object]
                      ) -> Iterator[tuple[dict[str, object], str, str | None, bool]]:
    """(holder, key, adapter kind, is_registry) for every declared local path the config
    sets: each adapter module's `LOCAL_PATHS` and `REGISTRY_PATHS` (paths into
    its `config:`, or into a registry block, which carries its adapter config
    at its own top level). A value is one path, or a list of paths for an
    adapter that reads several (`PATH_LISTS`)."""
    def slot(holder: object, keys: tuple[str, ...]) -> tuple[dict[str, object], str] | None:
        for key in keys[:-1]:
            holder = cast("dict[str, object]", holder).get(key) if isinstance(holder, dict) else None
        if not isinstance(holder, dict):
            return None
        doc = cast("dict[str, object]", holder)
        value = doc.get(keys[-1])
        return (doc, keys[-1]) if _paths_in(value) else None

    holders: list[tuple[object, str | None, list[tuple[tuple[str, ...], bool]]]] = []
    for block in [config.get("registry"), *cast("list[object]", config.get("registries") or [])]:
        if isinstance(block, dict):
            doc = cast("dict[str, object]", block)
            kind = str(doc.get("adapter"))
            holders.append((doc, kind, list(_declared_paths(kind))))
    for adapter in cast("list[object]", config.get("adapters") or []):
        if isinstance(adapter, dict):
            doc = cast("dict[str, object]", adapter)
            kind = str(doc.get("kind"))
            holders.append((doc.get("config"), kind, list(_declared_paths(kind))))
    for holder, kind, paths in holders:
        for keys, registry in paths:
            found = slot(holder, keys)
            if found is not None:
                yield found[0], found[1], kind, registry


def _paths_in(value: object) -> list[str]:
    """The paths a declared local-path value holds: one non-empty string, or
    a list of them. Anything else holds none."""
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        items = cast("list[object]", value)
        if items and all(isinstance(v, str) and v for v in items):
            return [str(v) for v in items]
    return []


def _local_paths(config: dict[str, object]) -> list[tuple[str | None, bool, str]]:
    """(adapter kind, is_registry, path) for every declared local path the config sets."""
    return [(kind, registry, path) for doc, key, kind, registry in _local_path_slots(config)
            for path in _paths_in(doc[key])]


def registry_errors(kind: str, path: str | list[str]) -> list[str]:
    """Why the registry at `path` cannot be read, read by adapter `kind`'s own
    reader (its `registry_errors`, which calls what its `fetch` calls). `path`
    is the value as configured: a list for an adapter that reads several
    folders as one registry, so the reader sees them together."""
    reader = cast("Callable[[str | list[str]], list[str]] | None",
                  getattr(ADAPTERS.get(kind), "registry_errors", None))
    return reader(path) if reader is not None else []


def resolve_local_paths(config: dict[str, object], base: str) -> dict[str, object]:
    """`config` with every relative local path made absolute against `base`,
    the directory holding the config, in place: the rule Prometheus and
    Compose use for the files their configs name, so a release that copies
    its config tree reads the files copied with it, not whatever the
    process's working directory holds. Which keys are paths is declared once,
    by their owner (`_local_path_slots`). A `~` path is expanded; an absolute
    one, or a registry's `s3://` URI, is kept."""
    for doc, key, _, registry in _local_path_slots(config):
        def absolute(path: str, registry: bool = registry) -> str:
            if registry and is_s3(path):
                return path
            return os.path.normpath(os.path.join(base, os.path.expanduser(path)))

        value, paths = doc[key], _paths_in(doc[key])
        doc[key] = [absolute(p) for p in paths] if isinstance(value, list) else absolute(str(value))
    return config


@dataclass(frozen=True)
class ServeSettings:
    """The `console:` settings `serve` reads before it binds or builds."""

    bind: str
    port: int
    refresh_seconds: float
    staleness_factor: float
    #: The component that watches this surface from outside it (§9.7).
    liveness_watcher: str | None


def serve_settings(config: dict[str, Any]) -> ServeSettings:  # pyright: ignore[reportExplicitAny] - raw YAML
    """The one parse of the `console:` block, read by `serve` before it binds
    and by every build (`construct`). Raises `ConfigError` naming the key."""
    raw: object = config.get("console") or {}
    if not isinstance(raw, dict):
        raise refused(ConfigError, "console", "must be a mapping", raw)
    cfg = cast("dict[str, object]", raw)

    def text(key: str) -> str | None:
        value = cfg.get(key)
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise refused(ConfigError, f"console.{key}", "must be a non-empty string", value)
        return value

    def number(key: str, default: float) -> float:
        value = cfg.get(key)
        if value is None:
            return default
        found = finite_number(ConfigError, f"console.{key}", value)
        if found <= 0:
            raise refused(ConfigError, f"console.{key}", "must be a positive number", value)
        return found

    def interval(key: str, default: float) -> float:
        # A rebuild interval below a second is a tight loop, not a cadence.
        found = number(key, default)
        if found < MIN_INTERVAL_SECONDS:
            raise refused(ConfigError, f"console.{key}", "must be at least 1 second", found)
        return found

    bind = cfg.get("bind", "127.0.0.1")
    if not isinstance(bind, str) or not bind:
        raise refused(ConfigError, "console.bind", "must be a host name or address", bind)
    port = cfg.get("port", 5180)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise refused(ConfigError, "console.port", "must be an integer port 1-65535", port)
    _ = listen_family(bind, port)
    return ServeSettings(
        bind=bind, port=port,
        refresh_seconds=interval("refresh_seconds", DEFAULT_REFRESH_SECONDS),
        staleness_factor=number("staleness_factor", 1.5),
        liveness_watcher=text("liveness_watcher"))


def listen_family(bind: str, port: int) -> socket.AddressFamily:
    """The socket family serve listens with on `bind`: the first result of
    `getaddrinfo(bind, port, SOCK_STREAM, AI_PASSIVE)`, as a dual-stack server
    resolves its listen address (RFC 3493 § 6.1). So an IPv6 literal, an IPv4
    literal and a host name all bind. `config check` (through `serve_settings`)
    and `serve` (`ConsoleServer`) both call this, so they agree on which binds
    work; a bind that does not resolve is refused here."""
    try:
        found = socket.getaddrinfo(bind, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    except (OSError, UnicodeError):
        raise refused(ConfigError, "console.bind", "does not resolve to a listen address",
                      bind) from None
    return found[0][0]


class ConfigError(Exception):
    """A configuration fragment that cannot be honestly indexed.

    Scoped to the one adapter fragment that raised it (alpha-engine-config-
    I8778) — this is `index/merge.py::NamespaceCollision`'s SIBLING class of
    problem (config asserting something that is not a reading of the fleet),
    not a whole-build failure. `build_index` catches a `ConfigError` raised
    while resolving one adapter fragment and fails only that fragment's
    source (§2.3's "a source failure never empties the surface", applied to
    a bad DECLARATION exactly as it already applies to an unreachable one).
    The two CLI pre-flight commands (`console index`, `console
    check-namespace`) call `validate_config` directly, BEFORE any adapter
    runs, so an author-time mistake still fails the PR loudly (§3.6's
    build-time gate) — only the SERVING path (`console serve` /
    `supervised_index`) degrades per source.
    """


def _key_pattern_has_date(pattern: str) -> bool:
    if r"\d{4}-\d{2}-\d{2}" in pattern:
        return True
    for named in pattern.split("(?P<")[1:]:
        group = named.split(">", 1)[0]
        tokens = group.split("_")
        if "date" in tokens or "day" in tokens:
            return True
    return False


def _retention_gaps(config: dict[str, Any]) -> list[str]:  # pyright: ignore[reportExplicitAny] - raw YAML
    adapters = cast("object", config.get("adapters"))
    if not isinstance(adapters, list):
        return []
    missing: list[str] = []
    for index, raw in enumerate(cast("list[object]", adapters)):
        if not isinstance(raw, dict):
            continue
        entry = cast("dict[str, object]", raw)
        if entry.get("kind") != "s3-records":
            continue
        raw_cfg = entry.get("config")
        if not isinstance(raw_cfg, dict):
            continue
        cfg = cast("dict[str, object]", raw_cfg)
        pattern = cfg.get("key_pattern")
        if not isinstance(pattern, str) or not _key_pattern_has_date(pattern):
            continue
        keep_days = cfg.get("keep_days")
        keep_reason = cfg.get("keep_reason")
        if keep_days == "all":
            if isinstance(keep_reason, str) and keep_reason.strip():
                continue
        elif isinstance(keep_days, int) and not isinstance(keep_days, bool):
            if keep_days >= 1:
                continue
        name = entry.get("name")
        missing.append(str(name) if name else f"adapters[{index}]")
    return missing


def validate_config(config: dict[str, Any]) -> None:
    """Refuse a config `config_errors` names anything in, raised whole.

    The strict pre-flight `console index` and `console check-namespace` run
    (`__main__.py`, the build-time gate CI runs), before any adapter. The
    SERVING build never calls it: there one source that cannot be built is
    one FAILED source (`build_index`), because a blanket raise in the build
    emptied the whole index (`nousergon-console-PR112`/`PR113`, measured live
    2026-08-27: `sources: []`, a blank all-clear-looking surface for ~10
    minutes, alpha-engine-config-I8778).
    """
    errors = config_errors(config)
    if errors:
        raise ConfigError("; ".join(errors))


def config_errors(config: dict[str, Any]) -> list[str]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Every refusal of a loaded config, without reading any source.

    The whole of it is `construct`, serve's own construction of every source,
    page and setting: what it raises (reported as `refusal.describe` prints
    it, so an exception that is not a refusal is its type and code location
    only), and each source it could not build. That is the `nginx -t` /
    `terraform validate` rule: the check runs the program's own construction
    path, not a second description of it, so a key serve learns to read is
    checked the day it does. Rules only the strict gate holds are added:
    the dated `s3-records` retention rule (`CONSOLE_RETENTION_CHECK`), and two
    over `yaml-directory` sources (`retired_key_errors`, `registry_folder_collisions`).
    """
    errors: list[str] = []
    retention_mode = os.environ.get("CONSOLE_RETENTION_CHECK", "warn")
    if retention_mode not in ("warn", "enforce"):
        errors.append(str(refused(ConfigError, "CONSOLE_RETENTION_CHECK", "must be 'warn' or 'enforce'")))
    missing_retention = _retention_gaps(config)
    if missing_retention:
        message = (
            "retention check: dated s3-records sources must declare keep_days "
            "or keep_days: all with keep_reason: " + ", ".join(missing_retention)
        )
        if retention_mode == "enforce":
            errors.append(message)
        else:
            print(message)
    try:
        plan = construct(config)
    except Exception as exc:  # noqa: BLE001 - whatever construction raises, the build raises
        errors.append(describe_refusal(exc))
        return errors
    errors.extend(plan.refusals())
    errors.extend(retired_key_errors(plan))
    errors.extend(registry_folder_collisions(plan))
    return errors


def yaml_directory_sources(plan: BuildPlan) -> list[SourcePlan]:
    """Every constructed `yaml-directory` source, registry block or adapter entry."""
    return [s for s in (*plan.registries, *plan.adapters) if s.fetch is yaml_directory.fetch]


def retired_key_errors(plan: BuildPlan) -> list[str]:
    """A `yaml-directory` source setting a key the adapter no longer reads
    (`yaml_directory.RETIRED_KEYS`), one line each. The shared registry
    loader fixes the id and alias fields, so a retired key still set reads as
    configured and does nothing. Strict-only: serve ignores the key, so a
    deployment that still carries the line keeps serving."""
    errors: list[str] = []
    for source in yaml_directory_sources(plan):
        retired = sorted(set(source.cfg) & set(yaml_directory.RETIRED_KEYS))
        if retired:
            errors.append(f"{source.name}: yaml-directory no longer reads {', '.join(retired)}; "
                          "rows are keyed by component_id and alias_ids. Delete the line.")
    return errors


def registry_folder_collisions(plan: BuildPlan) -> list[str]:
    """One line per folder that more than one `yaml-directory` source declares,
    or one source lists twice. Each source loads the folder alone and passes,
    and the index would serve every row twice. Folders compare by resolved
    path (an `s3://` one by its URI), so `./x` and `x` are one folder; this
    only refuses, so following
    links catches more duplicates. Strict-only, read by `config check` and
    `check-namespace`."""
    owners: dict[str, list[str]] = {}
    for source in yaml_directory_sources(plan):
        for folder in yaml_directory.folders(source.cfg):
            resolved = folder.rstrip("/") if is_s3(folder) else os.path.realpath(folder)
            owners.setdefault(resolved, []).append(source.name)
    return [f"registry folder {folder} is declared by more than one registry source: "
            f"{', '.join(names)}" for folder, names in sorted(owners.items()) if len(names) > 1]


def _check_declared_registry_default_state(label: str, cfg: dict[str, Any]) -> None:
    """A `declared-registry` may not default to an exception state
    (alpha-engine-config-I8765). Checked once, where the source is built
    (`_source`), so the strict pre-flight and the serving build cannot drift
    apart on what counts as bad.

    That default is by construction the state of every row NOTHING OBSERVED,
    so naming an exception there asserts a finding about each of them off no
    reading at all — `observability-policy.md` §8.3's "a state derived from
    the absence of evidence". Live cost of the config edit nobody could flag:
    177 of 508 exception rows on 2026-08-27. The message names the FRAGMENT
    so the fix is a one-line edit in a file the operator already has open.
    """
    raw = cfg.get("default_state")
    if raw is None:
        return
    if str(raw).strip().lower() in EXCEPTION_VALUES:
        raise refused(
            ConfigError, f"{label}.default_state",
            "is an exception state. A "
            "declared-registry's default is what a row carries when "
            "NOTHING observed it, so this asserts a finding about every "
            "unobserved row off no reading at all (observability-policy.md "
            "§8.3). Use `default_state: unobserved` and wire an observation "
            "half (an `object-store` adapter over the same identifiers) for "
            "the rows a real read can reach."
        )


def registry_manifest_names(config: dict[str, Any]) -> list[str]:
    """Names in the optional `registry_manifest:` block (console-policy §7).

    Each entry is a registry name, or a mapping with a `name` (and any other
    descriptive keys, such as `location`, which the console does not read).
    A wired registry is matched by the same name its `registry:` /
    `registries:` entry carries. Anything else raises `ConfigError`: a
    manifest entry silently dropped would shrink the very denominator the
    manifest exists to widen.
    """
    raw = config.get("registry_manifest")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise refused(ConfigError, "registry_manifest",
                      "must be a list of registry names or {name: ...} mappings", raw)
    names: list[str] = []
    for i, entry in enumerate(raw):
        name = entry.get("name") if isinstance(entry, dict) else entry
        if not isinstance(name, str) or not name.strip():
            raise refused(ConfigError, f"registry_manifest[{i}]", "has no registry name")
        names.append(name.strip())
    return names


P = ParamSpec("P")


class _StageClock:
    """Wall-clock spans for the build's stages (alpha-engine-config-I13957).

    `enter(name)` closes the stage in progress and opens the next, so the
    stages tile the build and never overlap. A stage that is never entered on a
    pass is simply absent, which the status reports as null -- not 0.0. If the
    build raises, the open stage is recorded `failed` and the stages so far ride
    on the exception (`build_stages`) for the supervisor to show.
    """

    def __init__(self) -> None:
        self.stages: list[BuildStage] = []
        self._open: tuple[str, float] | None = None

    def enter(self, name: str) -> None:
        self.close()
        self._open = (name, time.monotonic())

    def close(self, outcome: str = "ok") -> None:
        if self._open is not None:
            name, started = self._open
            self._open = None
            self.stages.append(BuildStage(name, time.monotonic() - started, outcome))

    def mark_failed(self) -> None:
        """The stage in progress did its work but reported a failure."""
        if self._open is not None:
            name, started = self._open
            self._open = None
            self.stages.append(BuildStage(name, time.monotonic() - started, "failed"))

    def fail(self, exc: BaseException) -> None:
        self.close("failed")
        setattr(exc, "build_stages", tuple(self.stages))


_CLOCK: ContextVar[_StageClock | None] = ContextVar("build_stage_clock", default=None)


def _enter(name: str) -> None:
    """Open build stage `name` on the running build's clock (no-op outside one)."""
    clock = _CLOCK.get()
    if clock is not None:
        clock.enter(name)


def _mark_stage_failed() -> None:
    clock = _CLOCK.get()
    if clock is not None:
        clock.mark_failed()


def _staged(build: Callable[P, Index]) -> Callable[P, Index]:
    """Record the build's stage spans on the index it returns, or on the
    exception it raises (`build_stages`), without touching its signature."""
    @functools.wraps(build)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> Index:
        clock = _StageClock()
        token = _CLOCK.set(clock)
        try:
            index = build(*args, **kwargs)
        except BaseException as exc:
            clock.fail(exc)
            raise
        finally:
            _CLOCK.reset(token)
        clock.close()
        stages = [*clock.stages, BuildStage("graph_fold", index.fold_seconds, "ok")]
        index.build_info = replace(index.build_info, stages=tuple(stages))
        return index
    return wrapper


@dataclass(frozen=True)
class Declarations:
    """Every declared (non-adapter) block of a config, parsed and frozen."""

    milestones: tuple[milestone_predicates.Milestone, ...]
    plan: delivery_planner.Plan
    board: planning_board.Declaration | None
    current: current_plan.Declaration | None
    actions: your_actions.Declaration | None
    actions_error: your_actions.ActionsConfigError | None
    feeds: tuple[report_feeds.Feed, ...]
    ticks: dict[str, tick_lists.Declaration]
    layouts: tuple[declared_pages.Page, ...]
    products: tuple[products_config.Product, ...]
    demo: demo_mode.Demo
    home: declared_home.Home
    citations: citation_links.Citations | None
    notices: dict[str, str]


def parse_declarations(config: dict[str, Any]) -> Declarations:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Parse every declared block, before any adapter runs. Raises on a block
    the build could not evaluate, except `actions:`, whose error is returned so
    the build can fail only that source (`build_index`)."""
    # Parsed FIRST, before any adapter runs: an unknown binding kind or
    # comparator must fail the build naming the milestone and clause, not
    # render as an absence on a page that otherwise looks fine (§4.5). This is
    # the same build `console index --config config.example.yaml` runs on every
    # PR, so a bad declaration is caught there rather than live.
    declared_milestones = milestone_predicates.parse(config.get("milestones"))
    # Same posture for the delivery planner (alpha-engine-config-I12152): a
    # project or milestone this build cannot evaluate fails the build by name.
    declared_plan = delivery_planner.parse(config.get("planner"))
    # The planning board's store (`planner.board`, Brian 2026-11-09): where
    # his ranks, dates and complete ticks are saved from the page.
    declared_board = planning_board.parse(config.get("planner"))
    # The current plan's documents (`planner.current_plan`): a block naming no
    # repository or credential fails the build by name.
    declared_current = current_plan.parse(config.get("planner"))
    # And for Your actions (`/actions`): a block this build cannot honour is a
    # FAILED source naming the key, never a page that silently lists nothing.
    try:
        declared_actions = your_actions.parse(config.get("actions"))
        actions_error = None
    except your_actions.ActionsConfigError as exc:
        declared_actions, actions_error = None, exc
    # And for report feeds (`/reports`): a feed whose selector this build
    # cannot evaluate fails the build by name, never renders an empty page.
    declared_feeds = report_feeds.parse(config.get("reports"))
    # And for declared pages (`/page/<id>`, alpha-engine-config-I12783): a
    # section this build cannot evaluate, or a `report` section naming no
    # declared feed, fails the build by name.
    # And for tick lists (`ticks:`, a checkbox per row of an opted-in table):
    # a list this build cannot honour, or a table naming an undeclared list,
    # fails the build by name.
    declared_ticks = tick_lists.parse(config.get("ticks"))
    declared_layouts = declared_pages.parse(
        config.get("pages"), feeds={f.id for f in declared_feeds},
        ticks=set(declared_ticks))
    # And for products (`/index` groups pages and dashboards by product, Brian
    # 2026-11-05): a page naming an undeclared product fails by name.
    declared_products = products_config.parse(config.get("products"))
    products_config.check_pages(declared_products, declared_layouts)
    # And for demo mode (`/demo/...`, alpha-engine-config-I13023): a `demo:`
    # block that would hide less than it says — an unknown key, a bad regex, a
    # page pattern matching no declared page — fails the build by name.
    declared_demo = demo_mode.parse(
        config.get("demo"), page_ids={p.id for p in declared_layouts})
    # And for the home page's areas and headline tiles (CN-4.3, amended
    # 2026-10-28): an area or tile this build cannot evaluate fails by name.
    declared_front = declared_home.parse(config.get("home"))
    # And for citation links: a `citations:` block the renderer could not use
    # fails the build by name, never links nothing (or the wrong thing).
    declared_citations = citation_links.parse(config.get("citations"))
    # And for notices (`notices:`, one sentence at the top of a view): a key
    # naming an undeclared page fails by name, never shows nowhere.
    declared_notices = view_notices.parse(
        config.get("notices"), page_ids={p.id for p in declared_layouts})
    return Declarations(
        milestones=declared_milestones, plan=declared_plan, board=declared_board,
        current=declared_current,
        actions=declared_actions, actions_error=actions_error, feeds=declared_feeds,
        ticks=declared_ticks, layouts=declared_layouts, products=declared_products,
        demo=declared_demo, home=declared_front, citations=declared_citations,
        notices=declared_notices)


def check_config(path: str) -> list[str]:
    """Every error `serve` would meet loading and building `path` (a file or a
    `config.d/` directory), and more, without reading any source. Empty means
    it builds clean.

    The rule: `config check` refuses everything `serve` refuses, and may
    refuse more. It is serve's own path, not a copy of it: `_load` (what
    `load_config` runs), then `config_errors` (serve's `construct`, plus the
    strict-only rules), then what `unknown_keys` names (serve warns) and each
    declared registry read as its adapter reads it (serve fails that source).
    """
    try:
        config, errors = _load(path, strict=True)
    except FragmentError as exc:
        return [f"{path}: {exc}"]
    except (OSError, yaml.YAMLError) as exc:
        return [f"{path}: {describe_read_error(exc)}"]
    except Exception as exc:  # noqa: BLE001 - whatever loading raises, serve's load raises
        return [f"{path}: {describe_refusal(exc)}"]
    errors.extend(config_errors(config))
    for doc, key, kind, registry in _local_path_slots(config):
        if registry and kind is not None:
            errors.extend(registry_errors(kind, cast("str | list[str]", doc[key])))
    return errors


@dataclass(frozen=True)
class SourcePlan:
    """One configured source as a build constructs it, before any read.

    `fetch` is the adapter's read and `cfg` what it is called with. A source
    the build cannot construct has no `fetch`: its `refusal` is the line
    `config check` prints, and `failed` the FAILED source a serving build
    shows in its place (§2.3: one bad source never empties the surface)."""

    name: str
    enabled: bool
    fetch: Callable[[dict[str, object]], AdapterResult] | None
    cfg: dict[str, object]
    refusal: ConfigError | None = None
    failed: AdapterResult | None = None
    #: The name as the config wrote it (`1` or `'1'`), when it wrote one.
    given: object = None


@dataclass(frozen=True)
class BuildPlan:
    """Everything a build constructs from config before its first read."""

    declared: Declarations
    settings: ServeSettings
    manifest: tuple[str, ...]
    manifest_error: ConfigError | None
    registries: tuple[SourcePlan, ...]
    adapters: tuple[SourcePlan, ...]
    triage: triage_overlay.TriageSource | None
    triage_error: ConfigError | None
    baseline: exceptions_baseline.BaselineSource | None
    baseline_error: ConfigError | None
    driver_context: dict[str, Any]  # pyright: ignore[reportExplicitAny] - drivers' own context

    def refusals(self) -> list[str]:
        """What this plan could not construct, one line each, in build order.
        A serving build shows each as one FAILED source."""
        found = [self.manifest_error, *(s.refusal for s in (*self.registries, *self.adapters))]
        lines = [str(e) for e in found if e is not None]
        if self.declared.actions_error is not None:
            lines.append(f"actions: {self.declared.actions_error}")
        lines.extend(str(e) for e in (self.triage_error, self.baseline_error) if e is not None)
        return lines


def construct(config: dict[str, Any]) -> BuildPlan:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Build every source, page and setting from `config`, reading nothing:
    the pure half of `build_index`, which runs this and then its reads.

    `config check` runs exactly this (`config_errors`), so check and serve
    cannot disagree about what builds. A declared block, a `console:`
    setting or `sql_credentials` that cannot be built raises, as it always
    failed the build; a source that cannot be built is a `SourcePlan`
    carrying its refusal, which serve shows as one FAILED source and check
    reports. Every name and id the plan holds is then checked once
    (`repeated_names`)."""
    read = {k: v for k, v in config.items() if k in TOP_LEVEL_KEYS and k not in _SOURCE_KEYS}
    where = _non_finite(read, "")
    if where is not None:
        raise refused(ConfigError, where, "must be a finite number")
    declared = parse_declarations(config)
    settings = serve_settings(config)
    try:
        manifest, manifest_error = tuple(registry_manifest_names(config)), None
    except ConfigError as exc:
        manifest, manifest_error = (), exc
    registries = tuple(_registry_source(reg, ordinal)
                       for ordinal, reg in enumerate(registry_blocks(config), start=1))
    adapters = tuple(
        _adapter_source(entry, ordinal) for ordinal, entry in enumerate(
            cast("list[dict[str, object]]", config.get("adapters") or []), start=1))
    triage, triage_error = _block(triage_overlay.parse, config.get("triage"))
    baseline, baseline_error = _block(exceptions_baseline.parse, config.get("exceptions_baseline"))
    plan = BuildPlan(
        declared=declared, settings=settings, manifest=manifest,
        manifest_error=manifest_error, registries=registries, adapters=adapters,
        triage=triage, triage_error=triage_error, baseline=baseline,
        baseline_error=baseline_error, driver_context=_driver_context(config))
    twice = repeated_names(plan)
    if twice:
        raise twice[0]
    return plan


def named_collections(cls: type = BuildPlan, path: str = "") -> list[tuple[str, str]]:
    """(path, attribute) for every collection of named things a `BuildPlan`
    holds, found from its types: a `tuple[X, ...]` field, at any depth,
    whose element `X` is a dataclass with an `id` or a `name`. `[]` in a path
    steps into each element. A `SourcePlan` is a leaf: what it holds is the
    source's own output, not config.

    The one list `repeated_names` checks, so a collection a later change
    adds is checked the day it is added."""
    found: list[tuple[str, str]] = []
    hints = typing.get_type_hints(cls)
    for f in dataclasses.fields(cls):
        hint = hints[f.name]
        options = ([a for a in typing.get_args(hint) if a is not type(None)]
                   if typing.get_origin(hint) in (typing.Union, types.UnionType) else [hint])
        for option in options:
            args = typing.get_args(option)
            if typing.get_origin(option) is tuple and len(args) == 2 and args[1] is Ellipsis:
                element = args[0]
                if not (isinstance(element, type) and dataclasses.is_dataclass(element)):
                    continue
                fields = {e.name for e in dataclasses.fields(element)}
                attr = next((a for a in ("id", "name") if a in fields), None)
                if attr is not None:
                    found.append((path + f.name, attr))
                if element is not SourcePlan:
                    found.extend(named_collections(element, f"{path}{f.name}[]."))
            elif isinstance(option, type) and dataclasses.is_dataclass(option):
                found.extend(named_collections(option, f"{path}{f.name}."))
    return found


def _at(value: object, path: str) -> list[object]:
    """Every collection at `path` (a `named_collections` path) under `value`."""
    holders = [value]
    for step in path.split("."):
        name, each = step.removesuffix("[]"), step.endswith("[]")
        nxt: list[object] = []
        for holder in holders:
            got = getattr(holder, name, None)
            if got is None:
                continue
            nxt.extend(cast("tuple[object, ...]", got) if each else [got])
        holders = nxt
    return holders


#: The names a build gives its own sources. A configured source may not take
#: one, nor start with `DRIVER_SOURCE_PREFIX` (each driver's `driver:<name>`):
#: the index keys every source by its name, so the two would share one row.
MANIFEST_SOURCE = "registry_manifest"
PLANNER_ISSUES_SOURCE = "planner-issues"
PLANNER_EPICS_SOURCE = "planner-epics"
BUILT_IN_SOURCES = frozenset({
    MANIFEST_SOURCE, PLANNER_ISSUES_SOURCE, PLANNER_EPICS_SOURCE, planning_board.SOURCE_NAME,
    current_plan.SOURCE_NAME,
    your_actions.SOURCE_NAME, triage_overlay.SOURCE_NAME, exceptions_baseline.SOURCE_NAME,
    exceptions_baseline.TREND_SOURCE_NAME, tick_lists.SOURCE_NAME})


def repeated_names(plan: BuildPlan) -> list[ConfigError]:
    """A refusal, at `<collection> <id>`, for each name or id `plan` holds
    twice, in build order. Ids compare as text (`entry_id`), so `1` and `'1'` are
    one; the reason says so only when the two were written as different
    types (a source keeps the name as written, `SourcePlan.given`).

    The one uniqueness check over everything a build constructs: a repeat
    would share one dict slot, index row or route, and one of the two would
    silently replace the other (a second registry named `r` overwrote the
    first's row count, so a failed registry read healthy). Every source,
    registry or adapter, is one namespace with the console's own sources
    (`BUILT_IN_SOURCES`), since the index keys a source by its name."""
    found: list[ConfigError] = []
    seen: dict[str, dict[str, object]] = {}
    for path, attr in named_collections():
        sources = path in ("registries", "adapters")
        namespace = "sources" if sources else path
        for collection in _at(plan, path):
            if not sources:
                seen[namespace] = {}
            names = seen.setdefault(namespace, {})
            where = namespace.replace("[]", "")
            for item in cast("tuple[object, ...]", collection):
                eid = entry_id(getattr(item, attr))
                given = getattr(item, "given", None) if sources else None
                if sources and (eid in BUILT_IN_SOURCES or eid.startswith(DRIVER_SOURCE_PREFIX)):
                    found.append(refused(ConfigError, f"{where} {eid}",
                                         "is a name the console gives one of its own sources"))
                elif eid in names:
                    first = names[eid]
                    if None not in (first, given) and type(first) is not type(given):
                        found.append(refused(ConfigError, f"{where} {eid}",
                                             "declared twice (ids compare as text: 1 and '1' are one id)"))
                    else:
                        found.append(refused(ConfigError, f"{where} {eid}", "declared twice"))
                names.setdefault(eid, given)
    return found


T = TypeVar("T")


def _block(parse: Callable[[object], T | None], raw: object) -> tuple[T | None, ConfigError | None]:
    """A block a serving build fails one source over: its parse, or the error."""
    try:
        return parse(raw), None
    except ValueError as exc:
        return None, ConfigError(str(exc))


def registry_blocks(config: dict[str, Any]) -> list[dict[str, object]]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Every `registry:`/`registries:` block, in build order."""
    blocks = cast("list[dict[str, object]]", [config["registry"]] if config.get("registry") else [])
    blocks.extend(cast("list[dict[str, object]]", config.get("registries") or []))
    return blocks


def _registry_source(reg: dict[str, object], ordinal: int) -> SourcePlan:
    """A `registry:`/`registries:` block, which carries its adapter config at
    its own top level."""
    name = str(reg.get("name", f"registry-{ordinal}"))
    source = replace(_source(name, f"registry {name}", "adapter", reg.get("adapter"), reg,
                             enabled=True), given=reg.get("name"))
    id_field = reg.get("id_field")
    if source.refusal is None and id_field is not None and not (
            isinstance(id_field, str) and id_field):
        return _refused_source(source, refused(ConfigError, f"registry {name}.id_field",
                                               "must be a non-empty string", id_field))
    return source


def _adapter_source(entry: dict[str, object], ordinal: int) -> SourcePlan:
    """An `adapters:` entry (one `config.d/` adapter fragment), whose adapter
    config is nested under `config:`."""
    kind = entry.get("kind")
    name = str(entry.get("name", kind if kind is not None else f"adapter-{ordinal}"))
    enabled = entry.get("enabled")
    source = replace(_source(name, f"adapter {name}", "kind", kind, entry.get("config"),
                             enabled=enabled is not False and enabled is not None),
                     given=entry.get("name"))
    if source.refusal is None and enabled is not None and not isinstance(enabled, bool):
        return _refused_source(source, refused(ConfigError, f"adapter {name}.enabled",
                                               "must be true or false", enabled))
    return source


def _source(name: str, where: str, kind_key: str, kind: object, raw_cfg: object,
            enabled: bool) -> SourcePlan:
    """Construct one source: its adapter, its config mapping, each local path
    its adapter declares (`LOCAL_PATHS`, `REGISTRY_PATHS`), and the
    `declared-registry` default-state rule. The values of an adapter's other
    settings are validated by the adapter when it runs."""
    cfg = cast("dict[str, object]", raw_cfg) if isinstance(raw_cfg, dict) else {}
    plan = SourcePlan(name=name, enabled=enabled, fetch=None, cfg=cfg)
    module = ADAPTERS.get(kind) if isinstance(kind, str) else None
    if module is None:
        return replace(plan, refusal=refused(
            ConfigError, f"{where}.{kind_key}", "names no adapter this console has (config.ADAPTERS)"),
            failed=_unknown_adapter(name, kind))
    if raw_cfg is not None and not isinstance(raw_cfg, dict):
        return _refused_source(plan, refused(ConfigError, f"{where}.config", "must be a mapping",
                                             raw_cfg))
    lists = bool(getattr(module, "PATH_LISTS", False))
    for keys, registry in _declared_paths(kind):
        if _path_or_unset(cfg, keys, lists=lists):
            continue
        at = f"{where}.{'.'.join(keys)}"
        if lists:
            return _refused_source(plan, refused(
                ConfigError, at, "must be a local path or s3:// URI, or a non-empty list of them"))
        if registry:
            return _refused_source(plan, refused(
                ConfigError, at, "must be a local path or s3:// URI (a non-empty string)"))
        return _refused_source(plan, refused(ConfigError, at, "must be a local path (a non-empty string)"))
    if kind == "declared-registry":
        try:
            _check_declared_registry_default_state(name, cfg)
        except ConfigError as exc:
            return _refused_source(plan, exc)
    return replace(plan, fetch=cast("Callable[[dict[str, object]], AdapterResult]", module.fetch))


#: The top-level keys whose entries are sources: `construct` checks each
#: entry with its source, so one bad entry fails only that source.
_SOURCE_KEYS = frozenset({"adapters", "registry", "registries"})


def _non_finite(value: object, path: str) -> str | None:
    """The key path of the first non-finite number in `value` (YAML's `.nan`
    and `.inf` load as floats), or None. No setting the console reads means
    anything by one, and every comparison with NaN is false, so a range
    check alone cannot refuse it (`refusal.finite_number`). An `x-` key is
    the deployment's own and is never read, so it is not scanned."""
    if isinstance(value, float) and not math.isfinite(value):
        return path or "(top level)"
    if isinstance(value, dict):
        for key, sub in cast("dict[object, object]", value).items():
            if str(key).startswith(EXTENSION_PREFIX):
                continue
            found = _non_finite(sub, f"{path}.{key}" if path else str(key))
            if found is not None:
                return found
    elif isinstance(value, list):
        for n, sub in enumerate(cast("list[object]", value)):
            found = _non_finite(sub, f"{path}[{n}]")
            if found is not None:
                return found
    return None


def _path_or_unset(cfg: dict[str, object], keys: tuple[str, ...], lists: bool = False) -> bool:
    """Whether the declared local path `keys` into `cfg` is unset or a
    non-empty string, or, when `lists`, a non-empty list of them. A value on
    the way that is not a mapping is neither."""
    holder = cfg
    for key in keys[:-1]:
        value = holder.get(key)
        if value is None:
            return True
        if not isinstance(value, dict):
            return False
        holder = cast("dict[str, object]", value)
    value = holder.get(keys[-1])
    return value is None or (isinstance(value, str) and bool(value)) or (
        lists and not isinstance(value, str) and bool(_paths_in(value)))


def _refused_source(plan: SourcePlan, error: ConfigError) -> SourcePlan:
    return replace(plan, fetch=None, refusal=error, failed=_config_error_result(plan.name, error))


@_staged
def build_index(config: dict[str, Any]) -> Index:  # pyright: ignore[reportExplicitAny] - raw YAML
    """Construct every source from config (`construct`), then run every
    enabled adapter once and fold its projection into the index.

    A FAILED adapter contributes its entities as UNREPORTED (handled in the
    index) and does not stop the other adapters — the surface degrades per
    source, never empties (§2.3). A source `construct` could not build (an
    unknown adapter, a `declared-registry`'s `default_state` naming an
    exception state, a config that is not a mapping) is its own FAILED
    source, never a build-wide raise (measured live 2026-08-27: `sources: []`
    for ~10 minutes, alpha-engine-config-I8778). The strict, whole-config
    `validate_config` is called by the CLI's build-time pre-flight commands
    (`__main__.py`), run before any adapter, so CI still fails a PR that
    introduces the mistake.
    """
    index = Index()
    _enter("config_parse")
    # Constructed FIRST, before any adapter runs, so a declaration this build
    # cannot evaluate fails it by name rather than rendering as an absence.
    # `console config check` runs the same function and nothing else.
    plan = construct(config)
    declared = plan.declared
    declared_milestones, declared_plan = declared.milestones, declared.plan
    declared_board, declared_actions = declared.board, declared.actions
    actions_error, declared_feeds = declared.actions_error, declared.feeds
    declared_ticks, declared_layouts = declared.ticks, declared.layouts
    declared_products, declared_demo = declared.products, declared.demo
    declared_front, declared_citations = declared.home, declared.citations
    # One tolerance, set before any claim arrives: the merge's DISABLED/MISSED
    # comparison and §9.6's staleness audit both read it, and they must not be
    # able to disagree about one row (`index/cadence_state.py`).
    index.set_staleness_factor(plan.settings.staleness_factor)
    # §7's denominator is the FLEET's registry set, not the configured one
    # (alpha-engine-config-I10035): parsed before any adapter so a malformed
    # manifest is named, never silently shrinks the count. It fails only its
    # own source; the strict CLI pre-flight (`validate_config`) fails CI.
    for manifest_name in plan.manifest:
        index.declare_manifest_registry(manifest_name)
    if plan.manifest_error is not None:
        index.add_result(_config_error_result(MANIFEST_SOURCE, plan.manifest_error))
    descriptors: list[Descriptor] = []
    registry_reads: list[RegistryRead] = []
    _enter("registry_read")
    for reg in plan.registries:
        index.declare_registry(reg.name)
        if reg.fetch is None:
            if reg.failed is not None:
                index.add_result(reg.failed)
            continue
        result, elapsed = _timed_fetch(reg.fetch, {
            **reg.cfg, "_name": reg.name,
            "known_drivers": KNOWN_DRIVERS,
        })
        index.add_result(result, elapsed_seconds=elapsed)
        index.render_registry(reg.name)
        # §9.1's per-registry denominator: how many rows this registry
        # offered THIS pass, and whether its adapter could even read it.
        index.record_registry_rows(
            reg.name, count=len(result.entities), ok=result.status is AdapterStatus.OK,
        )
        descriptors.extend(result.descriptors)
        # Each yaml-directory read is kept: §9.8 reports over exactly these
        # rows and this status, never over a second read of the same folders.
        if reg.fetch is yaml_directory.fetch:
            registry_reads.append(RegistryRead(reg.name, tuple(yaml_directory.folders(reg.cfg)), result))

    index.declare_facet_families(descriptors)

    # Declared adapters are independent reads (each is its own S3/API/SQL
    # round trip), so they are fetched CONCURRENTLY and folded into the index
    # in declared order. Serially the first build was the sum of ~120 reads:
    # 709s on 2026-11-10, ~1460s on 11-12, past the config-apply probe's
    # 1500s deadline (alpha-engine-config-I13625). Folding stays serial and
    # ordered, so the index is identical to the serial build.
    _enter("adapter_fetch")
    inbox = _Inbox()
    for source in plan.adapters:
        if not source.enabled:
            continue
        if source.fetch is None:
            if source.failed is not None:
                inbox.add_result(source.failed)
            continue
        inbox.queue_fetch(source.fetch, {**source.cfg, "_name": source.name})
    inbox.fold_into(index)

    # The planner's required issues, read by name whatever their age — the
    # repos adapter lists only the newest issues per repo. One read for every
    # ref any milestone declares, so the list lives in the plan and nowhere
    # else.
    if declared_plan.refs or (declared_board is not None and declared_plan.epics):
        _enter("planner_reads")
    if declared_plan.refs:
        from .adapters import git_host as _git_host

        result, elapsed = _timed_fetch(
            lambda cfg: _git_host.fetch_refs(cfg, declared_plan.refs),
            {**declared_plan.fetch, "org": declared_plan.org,
             "_name": PLANNER_ISSUES_SOURCE},
        )
        index.add_result(result, elapsed_seconds=elapsed)

    # The planning board: each declared epic's sub-issues (one cached read per
    # epic, `git_host.fetch_sub_issues`) and Brian's saved inputs.
    board_epics = None
    if declared_board is not None and declared_plan.epics:
        from .adapters import git_host as _git_host

        epic_rows: dict[str, list[_git_host.SubIssue]] = {}

        def _read_epics(cfg: dict[str, object]) -> AdapterResult:
            rows, res = _git_host.fetch_sub_issues(cfg, declared_plan.epics)
            epic_rows.update(rows)
            return res

        result, elapsed = _timed_fetch(
            _read_epics, {**declared_plan.fetch, "org": declared_plan.org,
                          "_name": PLANNER_EPICS_SOURCE})
        index.add_result(result, elapsed_seconds=elapsed)
        board_epics = planning_board.Epics(
            rows=epic_rows,
            unread=tuple(e for e in declared_plan.epics if e not in epic_rows))
    if declared_board is not None:
        _enter("planning_board_read")
    started = time.monotonic()
    board_store, board_results = planning_board.read(declared_board, now_iso())
    elapsed = time.monotonic() - started
    for result in board_results:
        index.add_result(result, elapsed_seconds=elapsed)
    planning_board.attach(index, board_store, board_epics)

    # The current plan's documents, read from the plans repository on every
    # build (`index/current_plan.py`); anything unread is a FAILED source.
    if declared.current is not None:
        _enter("current_plan_read")
    started = time.monotonic()
    plan_docs, plan_results = current_plan.read(declared.current, now_iso())
    for result in plan_results:
        index.add_result(result, elapsed_seconds=time.monotonic() - started)
    current_plan.attach(index, plan_docs)

    # Your actions: open issues carrying a declared label, read from the
    # tracker on every build (`index/actions.py`). Nothing is kept between
    # builds; a failed read is a FAILED source with its reason.
    if actions_error is not None:
        index.add_result(_config_error_result(your_actions.SOURCE_NAME,
                                              ConfigError(str(actions_error))))
    elif declared_actions is not None:
        _enter("your_actions_read")
        started = time.monotonic()
        actions_listing, actions_result = your_actions.read(declared_actions, now_iso())
        index.add_result(actions_result, elapsed_seconds=time.monotonic() - started)
        your_actions.attach(index, actions_listing)

    # Tick lists: each declared list's marks, read from its store on every
    # build (`index/ticks.py`). A store that cannot be read is a FAILED source.
    if declared_ticks:
        _enter("tick_lists_read")
    started = time.monotonic()
    tick_stores, tick_results = tick_lists.read(declared_ticks, now_iso())
    elapsed = time.monotonic() - started
    for result in tick_results:
        index.add_result(result, elapsed_seconds=elapsed)
    tick_lists.attach(index, tick_stores)

    # §2.6: every component's own descriptor said where its facts live. Walking
    # those bindings is what makes onboarding cost ONE FILE — a component whose
    # data lands somewhere no adapter points is read because it said where, not
    # because somebody added a prefix to this file.
    _enter("driver_bindings")
    driver_seconds: dict[str, float] = {}
    for result in resolve_bindings(descriptors, plan.driver_context,
                                   timings=driver_seconds):
        index.add_result(result, elapsed_seconds=driver_seconds.get(
            result.name.removeprefix(DRIVER_SOURCE_PREFIX)))

    # Which issue tracks each red row, and at what priority (`index/triage.py`).
    # Without it every component and run row reads "untriaged" on /exceptions.
    triage_source = plan.triage
    if plan.triage_error is not None:
        index.add_result(_config_error_result(triage_overlay.SOURCE_NAME, plan.triage_error))
    if triage_source is not None:
        _enter("triage_overlay_read")
        started = time.monotonic()
        marks, result = triage_overlay.read(triage_source, now_iso())
        index.add_result(result, elapsed_seconds=time.monotonic() - started)
        index.set_triage(marks)

    # Which red rows are new since yesterday's published list (`index/baseline.py`).
    baseline_source = plan.baseline
    if plan.baseline_error is not None:
        index.add_result(_config_error_result(exceptions_baseline.SOURCE_NAME,
                                              plan.baseline_error))
    if baseline_source is not None:
        from datetime import datetime, timezone

        _enter("exceptions_baseline_read")
        started = time.monotonic()
        base, result = exceptions_baseline.read(baseline_source, datetime.now(timezone.utc))
        index.add_result(result, elapsed_seconds=time.monotonic() - started)
        index.set_exceptions_baseline(base)
        started = time.monotonic()
        points, trend_result = exceptions_baseline.read_trend(
            baseline_source, datetime.now(timezone.utc))
        trend_elapsed = time.monotonic() - started
        if trend_result is not None:
            index.add_result(trend_result, elapsed_seconds=trend_elapsed)
        index.set_exceptions_trend(points)

    # §9.7: which component watches this surface from outside it. A fleet fact,
    # so it arrives as configuration and never as a literal here (§2.3).
    index.set_liveness_watcher(plan.settings.liveness_watcher)
    # §9.8, over the registry reads this build made.
    _enter("onboarding_cost")
    index.set_onboarding_cost(compute_onboarding_cost(registry_reads))
    # §9.4: run the standing question set against the index just built.
    _enter("answer_latency")
    index.set_answer_latency(measure_answer_latency(index))
    # Declarations only — evaluation is per query, over the built graph, and
    # nothing about it is cached (§5.6).
    _enter("milestone_journal")
    milestone_predicates.attach(index, declared_milestones)
    delivery_planner.attach(index, declared_plan)
    report_feeds.attach(index, declared_feeds)
    declared_pages.attach(index, declared_layouts)
    products_config.attach(index, declared_products)
    demo_mode.attach(index, declared_demo)
    declared_home.attach(index, declared_front)
    citation_links.attach(index, declared_citations)
    view_notices.attach(index, declared.notices)
    # ONE OBSERVATION PER BUILD (§4.4, alpha-engine-config-I9083). `evaluate`
    # is per QUERY and a page refresh is not an observation, so the clause
    # journal — the durable record of every clause's status, and the only
    # thing that makes a MET -> UNMET transition a fact rather than something
    # a reader reconstructs by remembering last week's number — is written
    # here, exactly once per build.
    #
    # A no-op unless a milestone declares a `journal:` block, so
    # `config.example.yaml`, the CI build gate and every unit test read and
    # write nothing. Never fatal: a journal that cannot be read or written is
    # a defect in the RECORDING of the predicate, and blanking a surface a
    # dozen working sources are rendering over it would be the larger one
    # (alpha-engine-config-I8778). It is recorded on the index instead, where
    # the pane renders it.
    try:
        reports = milestone_predicates.journal(index)
    except Exception as exc:  # noqa: BLE001 - recorded, never swallowed
        reports = [{"error": f"{type(exc).__name__}: {exc}", "written": False}]
    milestone_predicates.attach_journal_report(index, reports)
    # §4.3's landing view, computed ONCE here — on the supervisor thread, at
    # the very end of the build the milestone journal write above already
    # depends on — rather than once per request (alpha-engine-config-I10615).
    # The build already costs ~150s on the box; this adds a few seconds to
    # that, never to a request. Must run after `attach_journal_report`: the
    # model's milestone pane reads the SAME journal report this build just
    # wrote, not a re-read of a file that may not exist until this call
    # returns.
    from .index.landing import build as _build_landing_model

    _enter("landing_model")
    index.set_landing_model(_build_landing_model(index))
    # The planner, published for readers that cannot reach the console (the
    # cloud plan and nightly sessions read the board from S3). After the
    # landing model, so the document matches what /planner.json serves.
    published = planning_board.store(index)
    if published is not None and published.declaration.publish is not None:
        _enter("publish")
        planning_board.publish(index, now_iso())
        if published.publish_error:
            _mark_stage_failed()
    return index


class _Inbox:
    """Adapter outcomes in declared order; the reads themselves run concurrently."""

    def __init__(self) -> None:
        self._slots: list[AdapterResult | int] = []
        self._jobs: list[tuple[Callable[[dict[str, object]], AdapterResult],
                               dict[str, object]]] = []

    def add_result(self, result: AdapterResult) -> None:
        """An outcome already known (unknown adapter, bad config)."""
        self._slots.append(result)

    def queue_fetch(self, fetch: Callable[[dict[str, object]], AdapterResult],
                    cfg: dict[str, object]) -> None:
        self._slots.append(len(self._jobs))
        self._jobs.append((fetch, cfg))

    def fold_into(self, index: Index) -> None:
        # Streamed: each result is folded as soon as it (and every result
        # declared before it) is in, then dropped. Holding every adapter's
        # whole result until the last one finished kept ~120 sources' raw
        # rows resident at once on top of the index being served
        # (alpha-engine-config-I15010).
        fetched = _fetch_iter(self._jobs)
        for slot in self._slots:
            if isinstance(slot, int):
                result, elapsed = next(fetched)
                index.add_result(result, elapsed_seconds=elapsed)
                del result
            else:
                index.add_result(slot)


#: Concurrent adapter reads per build. The reads are network-bound, but the
#: service runs inside a 300 MiB MemoryHigh cgroup on a 2 vCPU box, and each
#: read holds its whole result in memory (object_store adds its own pool of up
#: to 8 per adapter). At 12 the first build went from ~1,460 s serial to 2,055 s
#: with the box CPU-saturated, the unit pinned at MemoryHigh and two OOM kills
#: (2026-11-19, aec#13625). 3 keeps some overlap without the memory pile-up.
FETCH_WORKERS = 3


def _fetch_iter(
    jobs: list[tuple[Callable[[dict[str, object]], AdapterResult], dict[str, object]]],
) -> Iterator[tuple[AdapterResult, float]]:
    """Yield each job's `_timed_fetch` result in declared order, with at most
    `FETCH_WORKERS` reads in flight and none finished ahead of the consumer
    beyond that window, so results are never all resident at once."""
    if len(jobs) <= 1:
        for f, c in jobs:
            yield _timed_fetch(f, c)
        return
    from collections import deque
    from concurrent.futures import Future, ThreadPoolExecutor

    workers = min(FETCH_WORKERS, len(jobs))
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="adapter-fetch") as pool:
        pending: deque[Future[tuple[AdapterResult, float]]] = deque()
        queued = iter(jobs)
        for f, c in queued:
            pending.append(pool.submit(_timed_fetch, f, c))
            if len(pending) >= workers:
                break
        while pending:
            done = pending.popleft().result()
            nxt = next(queued, None)
            if nxt is not None:
                pending.append(pool.submit(_timed_fetch, *nxt))
            yield done
            del done


def _timed_fetch(fetch: Callable[..., Any], config: dict[str, Any]) -> tuple[Any, float]:
    """Wall-clock one adapter fetch. I7124 deliverable 1: the 93.5s split.

    Measured on the box as one number; without a per-source elapsed the
    cadence decision (deliverable 3) is a guess, and raising refresh_seconds
    to fit a slow build would hide whichever source actually dominates.
    """
    started = time.monotonic()
    return fetch(config), time.monotonic() - started


def _unknown_adapter(name: str, kind: Any) -> AdapterResult:
    """A configured source naming an adapter this build does not have (§2.3).

    It used to `continue` — the source vanished from the surface AND from
    `build_info.adapters`, so nothing said a configured source was not being
    read. That is the exact failure mode of a config applied ahead of the code
    that implements its adapter: the console renders a smaller fleet, entirely
    silently, and looks healthy doing it.

    Not an exception, because one bad config entry must not empty a surface a
    dozen working sources are rendering. It is a FAILED source with the reason
    named, which is what §2.3 asks of every unreachable source.
    """
    return AdapterResult(
        name=str(name),
        status=AdapterStatus.FAILED,
        fetched_at=now_iso(),
        unavailable=(f"adapter:{kind}",),
    )


def _config_error_result(name: str, exc: ConfigError) -> AdapterResult:
    """A per-fragment `ConfigError`, rendered as a FAILED source (§2.3).

    The sibling of `_unknown_adapter`: a configured source this build cannot
    honestly build, named and red on every page, never a build-wide raise
    (alpha-engine-config-I8778). The error text IS the `unavailable` reason —
    it already names the fragment and the fix (`_check_declared_registry_
    default_state`'s message), so the landing page's failing-source row is
    the same one-line edit the operator would get from `console index`.
    """
    return AdapterResult(
        name=name,
        status=AdapterStatus.FAILED,
        fetched_at=now_iso(),
        unavailable=(str(exc),),
    )


def _sql_credentials(raw: object) -> dict[str, str]:
    """`sql_credentials:`, a mapping of credential reference to connection
    target (`drivers/sql_source.py`). Raises `ConfigError` naming the key."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise refused(ConfigError, "sql_credentials", "must be a mapping of reference to target", raw)
    creds = entries(cast("dict[object, object]", raw))
    if not all(isinstance(v, str) and v for _, v in creds):
        raise refused(ConfigError, "sql_credentials", "every target must be a non-empty string")
    return {k: cast("str", v) for k, v in creds}


def _driver_context(config: dict[str, Any]) -> dict[str, Any]:
    """Console-level facilities a driver may need — never topology (§2.7).

    A clock and a staleness factor. Which bucket, group or table a component
    uses is in that component's descriptor, and nothing here may carry it.
    """
    return {
        # Production readers first (`drivers/context.py`) — a build with no
        # injected reader is the LIVE build, and until 2026-08-17 that build
        # had none, so every S3-bound binding failed on the box (config-I7425).
        **driver_defaults(),
        "staleness_factor": serve_settings(config).staleness_factor,
        # Values live only in the gitignored runtime config; descriptors carry
        # the stable key, never a DSN or password (§2.7).
        "sql_credentials": _sql_credentials(config.get("sql_credentials")),
        **(config.get("_driver_context") or {}),
    }


#: How often the index is rebuilt when the config does not say. Deliberately a
#: minute rather than an hour: §5.9's failure is a surface that looks live and
#: is not, and the cost of being wrong in the cheap direction is a few extra
#: reads of sources the console already reads.
DEFAULT_REFRESH_SECONDS = 60.0

#: The shortest rebuild interval `console.refresh_seconds` takes.
MIN_INTERVAL_SECONDS = 1.0


def supervised_index(config: dict[str, Any], source: str | None = None) -> Supervisor:
    """An index that rebuilds on a cadence and swaps atomically (§5.9).

    The whole of "the console renders, it never owns" (§5.6) made operational:
    nothing is owned, so keeping the surface current is re-deriving it. The one
    thing kept across a RESTART is the last good index (`warm_start.py`), served
    marked stale until the first rebuild replaces it.

    Each built index carries this process's PID and `source`, the resolved
    path the config was loaded from (`BuildInfo.pid`, `.config`).
    """
    refresh = serve_settings(config).refresh_seconds
    # defer_first_build: the caller binds a port right after this returns, and
    # a full pass takes 93.5s on the live box. See Supervisor.__init__.
    from .index import warm_start

    def build() -> Index:
        index = build_index(config)
        index.build_info = replace(index.build_info, pid=os.getpid(), config=source)
        return index

    return Supervisor(
        build, refresh_seconds=refresh,
        defer_first_build=True,
        warm_start_path=warm_start.default_path(),
    )
