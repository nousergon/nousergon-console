"""Config loading — the console's only source of topology (§1.1, §2.3).

Everything specific to a deployment lives in `config.yaml` (gitignored) and
nowhere else. The console reads it at start and derives the index, navigation,
search and relation graph from whatever the enabled adapters return — so
adding a component or a source is a config/registry edit, never a code edit
(§3.5). This module loads the file and instantiates the enabled adapters; it
holds no topology of its own.
"""
from __future__ import annotations

import functools
import logging
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from collections.abc import Collection, Iterator
from typing import Any, Callable, ParamSpec, cast

import yaml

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
from . import registry_document
from .config_dir import (FragmentError, assemble as assemble_fragments, describe_read_error,
                         fragment_files, load_yaml, with_presets)
from .drivers import KNOWN_DRIVERS, resolve_bindings
from .drivers.context import defaults as driver_defaults
from .index import milestones as milestone_predicates
from .index import actions as your_actions
from .index import ticks as tick_lists
from .index import planner as delivery_planner
from .index import board as planning_board
from .index import citations as citation_links
from .index import home as declared_home
from .index import pages as declared_pages
from .index import products as products_config
from .index import reports as report_feeds
from .index import triage as triage_overlay
from .index import baseline as exceptions_baseline
from .index.build import BuildStage, Supervisor, now_iso
from .index.graph import Index
from .index.onboarding import compute_onboarding_cost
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
    "console": dict, "presets": list, "adapters": list, "registry": dict,
    "registries": list, "registry_manifest": None, "sql_credentials": None,
    "actions": None, "citations": None, "demo": None, "exceptions_baseline": None,
    "home": None, "milestones": None, "pages": None, "planner": None,
    "products": None, "reports": None, "ticks": None, "triage": None,
}

#: The keys one `adapters:` entry (and so one `config.d/` adapter fragment)
#: may carry. The adapter's own settings go under `config:`.
ADAPTER_KEYS = frozenset({"name", "kind", "enabled", "produces", "config"})

#: A key starting with this is the deployment's own (a YAML anchor holder,
#: data another tool reads) and is never unknown: Compose's `x-` extension
#: field rule.
EXTENSION_PREFIX = "x-"

#: Keys of the `console:` block that name a local file or directory, as
#: paths into the block (the adapters declare theirs as `LOCAL_PATHS`, or
#: `REGISTRY_PATHS` for a registry `registry_document` reads).
CONSOLE_LOCAL_PATHS: tuple[tuple[str, ...], ...] = (("repo_root",),)

_LOG = logging.getLogger(__name__)


def load_config(path: str) -> dict[str, Any]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """The config at `path`: one YAML file, or a `config.d/` directory of
    fragments assembled by `config_dir.assemble`, plus any named `presets:`,
    with relative local paths resolved against the config's directory (raises
    `FragmentError`, or `yaml.YAMLError` on a duplicate key).

    The serving path: anything `unknown_keys` names is logged as one warning
    and carried along unread, so a deployment's config that loads today keeps
    loading. `config check` refuses it (`check_config`)."""
    config, unknown = _load(path)
    if unknown:
        _LOG.warning("config.unknown path=%s ignored=%r", path, unknown)
    return config


def _load(path: str) -> tuple[dict[str, Any], list[str]]:  # pyright: ignore[reportExplicitAny] - raw YAML
    """`load_config`'s config, and what `unknown_keys` names in it."""
    if os.path.isdir(path):
        config, base = assemble_fragments(path), path
    else:
        raw: object = load_yaml(path) or {}
        if not isinstance(raw, dict):
            raise FragmentError(f"{path}: a config must be a mapping")
        config, base = cast("dict[str, object]", raw), os.path.dirname(path)
    _check_shapes(config)
    config = resolve_local_paths(with_presets(config), os.path.abspath(base))
    unknown = unknown_keys(config, path)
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
            raise FragmentError(f"`{key}:` must be a {'mapping' if shape is dict else 'list'}, "
                                f"not {type(value).__name__}")
        if key in ("adapters", "registries") and not all(
                isinstance(v, dict) for v in cast("list[object]", value)):
            raise FragmentError(f"`{key}:` must be a list of mappings")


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
    if os.path.isdir(path):
        named = [os.path.abspath(p) for _, p in _local_paths(config)]
        for entry_name in fragment_files(path)[1]:
            full = os.path.abspath(os.path.join(path, entry_name))
            if os.path.isdir(full) and any(p == full or p.startswith(full + os.sep) for p in named):
                continue
            found.append(f"{entry_name}: not loaded; a config.d/ loads only its non-dot "
                         "*.yaml and *.yml files")
    return found


def _local_path_slots(config: dict[str, object]) -> Iterator[tuple[dict[str, object], str, bool]]:
    """(holder, key, is_registry) for every declared local path the config
    sets: `CONSOLE_LOCAL_PATHS`, and each adapter module's `LOCAL_PATHS` and
    `REGISTRY_PATHS` (paths into its `config:`, or into a registry block,
    which carries its adapter config at its own top level)."""
    def slot(holder: object, keys: tuple[str, ...]) -> tuple[dict[str, object], str] | None:
        for key in keys[:-1]:
            holder = cast("dict[str, object]", holder).get(key) if isinstance(holder, dict) else None
        if not isinstance(holder, dict):
            return None
        doc = cast("dict[str, object]", holder)
        value = doc.get(keys[-1])
        return (doc, keys[-1]) if isinstance(value, str) and value else None

    def declared(kind: object) -> Iterator[tuple[tuple[str, ...], bool]]:
        module = ADAPTERS.get(str(kind))
        for attr, registry in (("LOCAL_PATHS", False), ("REGISTRY_PATHS", True)):
            for keys in cast("tuple[tuple[str, ...], ...]", getattr(module, attr, ())):
                yield keys, registry

    holders: list[tuple[object, list[tuple[tuple[str, ...], bool]]]] = [
        (config.get("console"), [(keys, False) for keys in CONSOLE_LOCAL_PATHS])]
    for block in [config.get("registry"), *cast("list[object]", config.get("registries") or [])]:
        if isinstance(block, dict):
            doc = cast("dict[str, object]", block)
            holders.append((doc, list(declared(doc.get("adapter")))))
    for adapter in cast("list[object]", config.get("adapters") or []):
        if isinstance(adapter, dict):
            doc = cast("dict[str, object]", adapter)
            holders.append((doc.get("config"), list(declared(doc.get("kind")))))
    for holder, paths in holders:
        for keys, registry in paths:
            found = slot(holder, keys)
            if found is not None:
                yield found[0], found[1], registry


def _local_paths(config: dict[str, object]) -> list[tuple[bool, str]]:
    """(is_registry, path) for every declared local path the config sets."""
    return [(registry, str(doc[key])) for doc, key, registry in _local_path_slots(config)]


def resolve_local_paths(config: dict[str, object], base: str) -> dict[str, object]:
    """`config` with every relative local path made absolute against `base`,
    the directory holding the config, in place: the rule Prometheus and
    Compose use for the files their configs name, so a release that copies
    its config tree reads the files copied with it, not whatever the
    process's working directory holds. Which keys are paths is declared once,
    by their owner (`_local_path_slots`). A `~` path is expanded; an absolute
    one is kept."""
    for doc, key, _ in _local_path_slots(config):
        doc[key] = os.path.normpath(os.path.join(base, os.path.expanduser(str(doc[key]))))
    return config


@dataclass(frozen=True)
class ServeSettings:
    """The `console:` settings `serve` reads before it binds or builds."""

    bind: str
    port: int
    refresh_seconds: float
    staleness_factor: float


def serve_settings(config: dict[str, Any]) -> ServeSettings:  # pyright: ignore[reportExplicitAny] - raw YAML
    """The one parse of `console.bind`, `port`, `refresh_seconds` and
    `staleness_factor`, shared by `serve` and `config check` so a value serve
    would refuse cannot pass the check. Raises `ConfigError` naming the key."""
    raw: object = config.get("console") or {}
    if not isinstance(raw, dict):
        raise ConfigError("console: must be a mapping")
    cfg = cast("dict[str, object]", raw)

    def number(key: str, default: float) -> float:
        value = cfg.get(key)
        if value is None:
            return default
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ConfigError(f"console.{key}: must be a positive number, not {type(value).__name__}")
        return float(value)

    bind = cfg.get("bind", "127.0.0.1")
    if not isinstance(bind, str) or not bind:
        raise ConfigError(f"console.bind: must be a host name or address, not {type(bind).__name__}")
    port = cfg.get("port", 5180)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
        raise ConfigError(f"console.port: must be an integer port 1-65535, not {type(port).__name__}")
    return ServeSettings(
        bind=bind, port=port,
        refresh_seconds=number("refresh_seconds", DEFAULT_REFRESH_SECONDS),
        staleness_factor=number("staleness_factor", 1.5))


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
    """Refuse a config whose declarations would manufacture findings.

    **One rule so far** (alpha-engine-config-I8765): a `declared-registry` may
    not set `default_state` to a member of `EXCEPTION_VALUES`. That default is
    by construction the state of every row NOTHING OBSERVED, so naming an
    exception there asserts a finding about each of them off no reading at all
    — `observability-policy.md` §8.3's "a state derived from the absence of
    evidence", and the exact defect `index/graph.py::_reconcile` already
    refuses for Components ("ABSENT requires a successful discovery pass").
    Live cost of the config edit nobody could flag: 177 of 508 exception rows
    on 2026-08-27.

    Raised, not logged — but only reachable from two places now
    (alpha-engine-config-I8778): the `console index` / `console
    check-namespace` CLI pre-flight (`__main__.py`), which is the strict
    build-time gate CI runs, and `_check_declared_registry_default_state`
    below, which `build_index` calls PER FRAGMENT so one bad fragment fails
    only its own source rather than raising here and emptying the whole
    index (`nousergon-console-PR112`/`PR113` shipped the blanket call that
    did that — measured live 2026-08-27 22:43-22:5xZ: `sources: []`,
    `exceptions: 0`, a blank all-clear-looking surface for ~10 minutes).
    The message names the FRAGMENT so the fix is a one-line edit in a file
    the operator already has open.
    """
    retention_mode = os.environ.get("CONSOLE_RETENTION_CHECK", "warn")
    if retention_mode not in ("warn", "enforce"):
        raise ConfigError(
            "CONSOLE_RETENTION_CHECK must be 'warn' or 'enforce', "
            f"not {retention_mode!r}"
        )
    missing_retention = _retention_gaps(config)
    if missing_retention:
        message = (
            "retention check: dated s3-records sources must declare keep_days "
            "or keep_days: all with keep_reason: " + ", ".join(missing_retention)
        )
        if retention_mode == "enforce":
            raise ConfigError(message)
        print(message)

    # Adapter names are unique, whatever declared them: one file, two
    # `config.d/` fragments, or a preset and the deployment. A repeated name
    # would share one adapter cache slot and one source row (`_name`).
    names = [str(cast("dict[str, object]", a).get("name"))
             for a in cast("list[object]", config.get("adapters") or []) if isinstance(a, dict)]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ConfigError(f"adapters: name(s) {twice} declared more than once")
    for label, cfg in _declared_registry_configs(config):
        _check_declared_registry_default_state(label, cfg)
    # Second rule (alpha-engine-config-I10035): a malformed
    # `registry_manifest:` would shrink §7's denominator unseen.
    registry_manifest_names(config)
    # Third rule: a `triage:` block the build could not read from.
    try:
        triage_overlay.parse(config.get("triage"))
        exceptions_baseline.parse(config.get("exceptions_baseline"))
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _check_declared_registry_default_state(label: str, cfg: dict[str, Any]) -> None:
    """The one rule in `validate_config`, scoped to one fragment.

    Shared by the strict CLI pre-flight (`validate_config`, called once per
    fragment in a loop) and `build_index`'s per-adapter degrade (called
    inline for the one fragment about to be built) — one rule, one place it
    is checked, so the two paths cannot drift apart on what counts as bad.
    """
    raw = cfg.get("default_state")
    if raw is None:
        return
    if str(raw).strip().lower() in EXCEPTION_VALUES:
        raise ConfigError(
            f"{label}: `default_state: {raw}` is an exception state. A "
            "declared-registry's default is what a row carries when "
            "NOTHING observed it, so this asserts a finding about every "
            "unobserved row off no reading at all (observability-policy.md "
            "§8.3). Use `default_state: unobserved` and wire an observation "
            "half (an `object-store` adapter over the same identifiers) for "
            "the rows a real read can reach."
        )


def _declared_registry_configs(config: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """`(fragment label, adapter config)` for every configured declared-registry.

    Both shapes: a `registry:`/`registries:` entry carries its adapter config at
    the top level, an `adapters:` entry nests it under `config:`. The label is
    the entry's `name`, which is the `config.d/<name>.yaml` fragment filename in
    the fleet's own assembler (`nous-ergon-ops/scripts/console_config.py`), so
    the error names the file to edit.
    """
    out: list[tuple[str, dict[str, Any]]] = []
    registries = ([config["registry"]] if config.get("registry") else [])
    registries.extend(config.get("registries") or [])
    for reg in registries:
        if reg.get("adapter") == "declared-registry":
            out.append((str(reg.get("name", "registry")), reg))
    for entry in config.get("adapters") or []:
        if entry.get("kind") == "declared-registry":
            out.append((str(entry.get("name", "declared-registry")),
                        entry.get("config") or {}))
    return out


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
        raise ConfigError("registry_manifest must be a list of registry names "
                          f"or {{name: ...}} mappings, got {type(raw).__name__}")
    names: list[str] = []
    for i, entry in enumerate(raw):
        name = entry.get("name") if isinstance(entry, dict) else entry
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"registry_manifest[{i}] has no registry name: {entry!r}")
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
    actions: your_actions.Declaration | None
    actions_error: your_actions.ActionsConfigError | None
    feeds: tuple[report_feeds.Feed, ...]
    ticks: dict[str, tick_lists.Declaration]
    layouts: tuple[declared_pages.Page, ...]
    products: tuple[products_config.Product, ...]
    demo: demo_mode.Demo
    home: declared_home.Home
    citations: citation_links.Citations | None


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
    return Declarations(
        milestones=declared_milestones, plan=declared_plan, board=declared_board,
        actions=declared_actions, actions_error=actions_error, feeds=declared_feeds,
        ticks=declared_ticks, layouts=declared_layouts, products=declared_products,
        demo=declared_demo, home=declared_front, citations=declared_citations)


def check_config(path: str) -> list[str]:
    """Every error `serve` would meet loading `path` (a file or a `config.d/`
    directory), and more, without running an adapter. Empty means it loads
    clean.

    The rule: `config check` refuses everything `serve` refuses, and may
    refuse more. It covers assembly, `validate_config` and every declared
    block's parser, including the ones a serving build degrades to one FAILED
    source (`actions:`, a bad `default_state`, a registry row or document that
    cannot be read), and what serve only warns about (`unknown_keys`).
    """
    try:
        config, errors = _load(path)
    except FragmentError as exc:
        return [f"{path}: {exc}"]
    except (OSError, yaml.YAMLError) as exc:
        return [f"{path}: {describe_read_error(exc)}"]
    for preflight in (validate_config, serve_settings):
        try:
            _ = preflight(config)
        except ConfigError as exc:
            errors.append(str(exc))
    try:
        declared = parse_declarations(config)
    except Exception as exc:  # noqa: BLE001 - any raise here fails the serving build
        errors.append(f"{type(exc).__name__}: {exc}")
    else:
        if declared.actions_error is not None:
            errors.append(f"actions: {declared.actions_error}")
    for registry, local in _local_paths(config):
        if registry:
            errors.extend(registry_document.read_errors(local))
    return errors


@_staged
def build_index(config: dict[str, Any]) -> Index:
    """Run every enabled adapter once and fold its projection into the index.

    A FAILED adapter contributes its entities as UNREPORTED (handled in the
    index) and does not stop the other adapters — the surface degrades per
    source, never empties (§2.3). A per-fragment `ConfigError` (currently:
    a `declared-registry`'s `default_state` naming an exception state) is
    caught HERE, per fragment, and fails only that fragment's source — never
    a blanket `validate_config(config)` call, which would fail the whole
    build over one bad fragment while every other source stayed healthy
    (measured live 2026-08-27: `sources: []` for ~10 minutes,
    alpha-engine-config-I8778). The strict, whole-config `validate_config` is
    still called directly by the CLI's build-time pre-flight commands
    (`__main__.py`), run before any adapter, so CI still fails a PR that
    introduces the mistake.
    """
    index = Index()
    _enter("config_parse")
    # Parsed FIRST, before any adapter runs (`parse_declarations`), so a
    # declaration this build cannot evaluate fails it by name rather than
    # rendering as an absence. `console config check` runs the same function.
    declared = parse_declarations(config)
    declared_milestones, declared_plan = declared.milestones, declared.plan
    declared_board, declared_actions = declared.board, declared.actions
    actions_error, declared_feeds = declared.actions_error, declared.feeds
    declared_ticks, declared_layouts = declared.ticks, declared.layouts
    declared_products, declared_demo = declared.products, declared.demo
    declared_front, declared_citations = declared.home, declared.citations
    # One tolerance, set before any claim arrives: the merge's DISABLED/MISSED
    # comparison and §9.6's staleness audit both read it, and they must not be
    # able to disagree about one row (`index/cadence_state.py`).
    index.set_staleness_factor(serve_settings(config).staleness_factor)
    # §7's denominator is the FLEET's registry set, not the configured one
    # (alpha-engine-config-I10035): parsed before any adapter so a malformed
    # manifest is named, never silently shrinks the count. Per-fragment like
    # every other ConfigError here (alpha-engine-config-I8778): it fails only
    # its own source; the strict CLI pre-flight (`validate_config`) fails CI.
    try:
        for manifest_name in registry_manifest_names(config):
            index.declare_manifest_registry(manifest_name)
    except ConfigError as exc:
        index.add_result(_config_error_result("registry_manifest", exc))
    descriptors: list[Descriptor] = []
    _enter("registry_read")
    # The registry adapter is configured under its own `registry:` block.
    registry_entries = ([config["registry"]] if config.get("registry") else [])
    registry_entries.extend(config.get("registries") or [])
    for ordinal, reg in enumerate(registry_entries, start=1):
        name = reg.get("name", f"registry-{ordinal}")
        index.declare_registry(name)
        if reg.get("adapter") not in ADAPTERS:
            index.add_result(_unknown_adapter(name, reg.get("adapter")))
            continue
        if reg.get("adapter") == "declared-registry":
            try:
                _check_declared_registry_default_state(name, reg)
            except ConfigError as exc:
                index.add_result(_config_error_result(name, exc))
                continue
        module = ADAPTERS[reg["adapter"]]
        result, elapsed = _timed_fetch(module.fetch, {
            **reg, "_name": name,
            "known_drivers": KNOWN_DRIVERS,
        })
        index.add_result(result, elapsed_seconds=elapsed)
        index.render_registry(name)
        # §9.1's per-registry denominator: how many rows this registry
        # offered THIS pass, and whether its adapter could even read it.
        index.record_registry_rows(
            name, count=len(result.entities), ok=result.status is AdapterStatus.OK,
        )
        descriptors.extend(result.descriptors)

    index.declare_facet_families(descriptors)

    # Declared adapters are independent reads (each is its own S3/API/SQL
    # round trip), so they are fetched CONCURRENTLY and folded into the index
    # in declared order. Serially the first build was the sum of ~120 reads:
    # 709s on 2026-11-10, ~1460s on 11-12, past the config-apply probe's
    # 1500s deadline (alpha-engine-config-I13625). Folding stays serial and
    # ordered, so the index is identical to the serial build.
    _enter("adapter_fetch")
    inbox = _Inbox()
    for entry in config.get("adapters", []) or []:
        if not entry.get("enabled"):
            continue
        kind = entry.get("kind")
        module = ADAPTERS.get(kind)
        if module is None:
            inbox.add_result(_unknown_adapter(entry.get("name", kind), kind))
            continue
        name = entry.get("name", kind)
        if kind == "declared-registry":
            try:
                _check_declared_registry_default_state(str(name), entry.get("config") or {})
            except ConfigError as exc:
                inbox.add_result(_config_error_result(str(name), exc))
                continue
        cfg = {**entry.get("config", {}), "_name": name}
        inbox.queue_fetch(module.fetch, cast("dict[str, object]", cfg))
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
             "_name": "planner-issues"},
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
                          "_name": "planner-epics"})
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
    for result in resolve_bindings(descriptors, _driver_context(config),
                                   timings=driver_seconds):
        index.add_result(result, elapsed_seconds=driver_seconds.get(
            result.name.removeprefix("driver:")))

    # Which issue tracks each red row, and at what priority (`index/triage.py`).
    # Without it every component and run row reads "untriaged" on /exceptions.
    try:
        triage_source = triage_overlay.parse(config.get("triage"))
    except ValueError as exc:
        index.add_result(_config_error_result(triage_overlay.SOURCE_NAME, ConfigError(str(exc))))
        triage_source = None
    if triage_source is not None:
        _enter("triage_overlay_read")
        started = time.monotonic()
        marks, result = triage_overlay.read(triage_source, now_iso())
        index.add_result(result, elapsed_seconds=time.monotonic() - started)
        index.set_triage(marks)

    # Which red rows are new since yesterday's published list (`index/baseline.py`).
    try:
        baseline_source = exceptions_baseline.parse(config.get("exceptions_baseline"))
    except ValueError as exc:
        index.add_result(_config_error_result(exceptions_baseline.SOURCE_NAME,
                                              ConfigError(str(exc))))
        baseline_source = None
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

    # §9.8: computed once per build (a git subprocess per registry row is not
    # something a request handler should pay for). `console.repo_root` names
    # the git repository whose history dates the registry rows; it defaults
    # to the process's working directory (config.py carries no filesystem
    # literal of its own, §2.3). The rows are the files the registry adapter
    # reads: `load_config` has already resolved a relative registry `path`
    # (and a relative `repo_root`) against the config's directory, so the two
    # cannot name different files.
    console_cfg = config.get("console") or {}
    # §9.7: which component watches this surface from outside it. A fleet fact,
    # so it arrives as configuration and never as a literal here (§2.3).
    index.set_liveness_watcher(console_cfg.get("liveness_watcher"))
    repo_root = console_cfg.get("repo_root") or os.getcwd()
    registry_paths = [str(r["path"]) for r in registry_entries if r.get("path")]
    registry_id_field = next(
        (r.get("id_field", "component_id") for r in registry_entries if r.get("path")),
        "component_id",
    )
    _enter("onboarding_cost")
    index.set_onboarding_cost(
        compute_onboarding_cost(repo_root, registry_paths, id_field=registry_id_field)
    )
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
        "sql_credentials": dict(config.get("sql_credentials") or {}),
        **(config.get("_driver_context") or {}),
    }


#: How often the index is rebuilt when the config does not say. Deliberately a
#: minute rather than an hour: §5.9's failure is a surface that looks live and
#: is not, and the cost of being wrong in the cheap direction is a few extra
#: reads of sources the console already reads.
DEFAULT_REFRESH_SECONDS = 60.0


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
