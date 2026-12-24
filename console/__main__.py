"""`python -m console` — build the index from config and serve it.

A clean checkout runs the console with this and nothing else (no build step,
no database — docs/stack-decision.md). The index is built from the enabled
adapters at start and served read-only; a restart re-derives it, which is the
whole of §5.6's "renders, never owns" made operational.

Commands:

- ``console`` / ``console serve`` — build the index and serve it.
- ``console index`` — build the index and print a machine-readable JSON dump
  of its entities and edges to stdout (the versioned §5.3 projection).
- ``console units --config <host config> --out DIR`` — write the systemd units
  ``nousergon_lib.host_deploy`` installs for this console (``host_units.py``).
- ``console qualify --release DIR`` — the checks a release passes before
  ``host_deploy`` activates it (``qualify.py``).
- ``console probe --config-dir DIR --release-config FILE`` — whether the
  served index is a finished one built from that release (``probe.py``).
- ``console config check <path>`` — load a config file or ``config.d/``
  directory exactly as ``serve`` would and exit 1 naming every error;
  ``--host-config FILE`` also compares its token commands with that file's
  ``github_app`` modes.
- ``console reading-list --config <list yaml>`` — build one week of a reading
  list, dry-run (``jobs/reading_list/cli.py``); ``--publish`` reads and writes
  the object store and records a ``run_check`` verdict (``publish.py``).

``--config`` takes a ``config.yaml`` file or a ``config.d/`` directory of
fragments (``config_dir.py``).
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from .config import (build_index, check_config, load_config, serve_settings, supervised_index,
                     validate_config)
from .diagnose import doctor, render_text
from .index.graph import Index
from .jobs.reading_list import cli as reading_list
from .index.namespace import check as check_namespace, unreadable as unreadable_rows
from .render.json import dumps as wire_dumps, index_dump
from .server.app import serve


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="console", description=__doc__)
    ap.add_argument("--config", default="config.yaml",
                    help="config.yaml file or config.d/ directory (see config.example.yaml)")
    ap.add_argument("--host", default=None, help="override bind host (default from config)")
    ap.add_argument("--port", type=int, default=None, help="override port (default from config)")
    sub = ap.add_subparsers(dest="command",
                            metavar="{serve,index,check-namespace,doctor,config,units,qualify,probe,reading-list}")
    # Sub-parser flags use SUPPRESS so a flag given before the subcommand
    # survives (the sub-parser default would otherwise overwrite it).
    serve_p = sub.add_parser("serve", help="build the index and serve it (default)")
    serve_p.add_argument("--config", default=argparse.SUPPRESS,
                         help="config.yaml file or config.d/ directory (see config.example.yaml)")
    serve_p.add_argument("--host", default=argparse.SUPPRESS,
                         help="override bind host (default from config)")
    serve_p.add_argument("--port", type=int, default=argparse.SUPPRESS,
                         help="override port (default from config)")
    index_p = sub.add_parser(
        "index",
        help="build the index and print a machine-readable JSON dump to stdout",
    )
    index_p.add_argument("--config", default=argparse.SUPPRESS,
                         help="config.yaml file or config.d/ directory (see config.example.yaml)")
    ns_p = sub.add_parser(
        "check-namespace",
        help="fail if this configuration declares any identifier twice (§3.6)",
    )
    ns_p.add_argument("--config", default=argparse.SUPPRESS,
                      help="config.yaml file or config.d/ directory (see config.example.yaml)")
    doctor_p = sub.add_parser(
        "doctor",
        help="say why an identifier is or is not on the surface (§3.9)",
    )
    doctor_p.add_argument("identifier",
                          help="a component_id, run id, artifact key, tracker ref…")
    doctor_p.add_argument("--config", default=argparse.SUPPRESS,
                          help="config.yaml file or config.d/ directory (see config.example.yaml)")
    config_p = sub.add_parser("config", help="check a config file or config.d/ directory")
    config_sub = config_p.add_subparsers(dest="config_command", required=True)
    check_p = config_sub.add_parser(
        "check", help="exit 1 unless `serve` would load this config without error")
    check_p.add_argument("path", help="a config.yaml file or a config.d/ directory")
    check_p.add_argument("--host-config", help="the host configuration: also compare its github_app modes")
    # The three entry points nousergon_lib.host_deploy runs, named in the host
    # configuration's `deploy:` section (`render`, `qualify`, `health.report`).
    units_p = sub.add_parser("units", help="write the systemd units host_deploy installs")
    units_p.add_argument("--config", default=argparse.SUPPRESS, required=True,
                         help="the host configuration: a YAML file with a deploy: section")
    units_p.add_argument("--out", required=True, help="the directory to write the units into")
    qualify_p = sub.add_parser("qualify", help="check a staged release before it is activated")
    qualify_p.add_argument("--release", required=True, help="the release directory")
    probe_p = sub.add_parser("probe", help="report the ready process and release as JSON, or exit 1")
    probe_p.add_argument("--config-dir", required=True, help="the release's config.d/ directory")
    probe_p.add_argument("--release-config", required=True, help="the release's host configuration")
    reading_list.add_parser(sub)
    args = ap.parse_args(argv)

    if args.command == "reading-list":
        return reading_list.run(args)
    if args.command == "units":
        from .host_units import render  # needs the `deploy` extra (nousergon-lib)

        render(Path(args.config), Path(args.out))
        return 0
    if args.command == "qualify":
        from .qualify import main as qualify

        return qualify(Path(args.release))
    if args.command == "probe":
        from .probe import main as probe

        return probe(args.config_dir, args.release_config)
    if args.command == "config":
        errors = check_config(args.path)
        if args.host_config and not errors:
            from .host_units import token_mode_errors  # needs the `deploy` extra (nousergon-lib)

            errors = token_mode_errors(load_config(args.path), Path(args.host_config))
        for error in errors:
            print(error)
        print(f"{args.path}: {len(errors)} error(s)" if errors else f"{args.path}: ok")
        return 1 if errors else 0
    config = load_config(args.config)
    if args.command == "index":
        # Strict build-time gate (§3.6, alpha-engine-config-I8778): `index`
        # is what CI runs against `config.example.yaml`, so a per-adapter
        # `ConfigError` must still fail the PR here even though `build_index`
        # itself now degrades that adapter rather than raising — the SERVING
        # path (below) is what must never go blank over one bad fragment.
        validate_config(config)
        print(_dump(build_index(config)))
        return 0
    if args.command == "check-namespace":
        # Same strict pre-flight as `index` (alpha-engine-config-I8778) —
        # this command reads committed files only and runs no adapter, so it
        # is usable as a pull-request gate on a machine with no access to any
        # fleet source, and a bad `default_state` should fail it too rather
        # than only surfacing once `index` also runs.
        validate_config(config)
        # A row this check cannot read is a row whose ids it cannot vouch for.
        unreadable = unreadable_rows(config)
        for error in unreadable:
            print(f"unreadable registry row: {error}")
        collisions = check_namespace(config)
        for collision in collisions:
            print(collision.render())
        if unreadable and not collisions:
            return 1
        if collisions:
            print(
                "\ndeclared namespace is not unique — console-policy.md §3.6 "
                "requires a collision to fail the build rather than shadow "
                "(nousergon-console-I80)"
            )
            return 1
        print("declared namespace is unique (§3.6)")
        return 0
    if args.command == "doctor":
        diagnosis = doctor(build_index(config), args.identifier)
        print(render_text(diagnosis))
        # A non-zero exit when the identifier is not fully reachable, so this
        # is usable as a check in a deploy script rather than only by eye.
        return 0 if diagnosis.ok else 1

    settings = serve_settings(config)  # the parse `config check` runs
    host = args.host or settings.bind
    port = args.port or settings.port

    # §5.9: the index rebuilds on a declared cadence and swaps atomically. A
    # surface built once at start and served indefinitely renders every row's
    # as-of frozen at boot while looking exactly like a live one.
    # Order matters and is the point: supervised_index defers the first build,
    # so this binds in milliseconds and the first index arrives on the
    # supervisor thread. Until it does, the surface serves an empty index
    # marked stale with "first index build has not completed yet" — visibly
    # not-yet-built rather than a refused connection.
    supervisor = supervised_index(config, os.path.realpath(args.config))
    server = serve(supervisor, host=host, port=port)
    supervisor.start()
    print(f"nousergon-console serving on http://{host}:{port} — "
          f"first index build in flight; the surface reports itself stale "
          f"until it lands", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        supervisor.stop()
        server.server_close()
    return 0


def _dump(index: Index) -> str:
    """The machine-readable projection — the SAME serializer the HTTP JSON
    representation uses (`render/json.py`).

    Deliberately shared: a CLI dump with its own entity shape is a second wire
    format, and the two would answer the same question differently the first
    time either changed.
    """
    return wire_dumps(index_dump(index))


if __name__ == "__main__":
    raise SystemExit(main())
