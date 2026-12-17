#!/usr/bin/env python3
"""Manage the LangGraph checkpoint schema (issue #33).

The checkpoint tables are owned by LangGraph's savers; this script wraps
``setup()`` plus a ``checkpoint_meta`` version row so operators can initialise
or roll back the schema explicitly instead of relying on first-use DDL.

Usage::

    uv run python scripts/checkpoint_schema.py status
    uv run python scripts/checkpoint_schema.py init
    uv run python scripts/checkpoint_schema.py upgrade
    uv run python scripts/checkpoint_schema.py drop --yes   # rollback

Backend and target come from ``TA_CHECKPOINT_BACKEND``,
``TA_CHECKPOINT_SQLITE_PATH`` and ``TA_CHECKPOINT_POSTGRES_URL`` (a
``postgresql://`` ``DATABASE_URL`` is used as the Postgres fallback), and can be
overridden with ``--backend`` / ``--path`` / ``--url``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from typing import List, Optional

from tradingagents.graph.checkpointing import (
    CheckpointConfigurationError,
    CheckpointSettings,
    checkpoint_schema_status,
    drop_checkpoint_schema,
    init_checkpoint_schema,
    postgres_saver_available,
    resolve_settings,
)

COMMANDS = ("status", "init", "upgrade", "drop")


def _build_settings(args: argparse.Namespace) -> CheckpointSettings:
    settings = resolve_settings()
    if args.backend:
        settings = replace(settings, backend=args.backend, requested=args.backend)
    if args.path:
        settings = replace(settings, sqlite_path=args.path)
    if args.url:
        settings = replace(settings, postgres_url=args.url)
    if settings.backend == "memory":
        raise CheckpointConfigurationError("the memory backend has no schema to manage")
    if settings.degraded_reason:
        raise CheckpointConfigurationError(settings.degraded_reason)
    if settings.backend == "postgres" and not postgres_saver_available():
        raise CheckpointConfigurationError(
            "The postgres backend needs 'pip install langgraph-checkpoint-postgres psycopg'"
        )
    if settings.backend == "postgres" and not settings.postgres_url:
        raise CheckpointConfigurationError(
            "A Postgres URL is required (TA_CHECKPOINT_POSTGRES_URL or a postgresql:// DATABASE_URL)"
        )
    return settings


def run(command: str, settings: CheckpointSettings) -> dict:
    if command == "status":
        return checkpoint_schema_status(settings).as_dict()
    if command in ("init", "upgrade"):
        return init_checkpoint_schema(settings)
    return drop_checkpoint_schema(settings)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="LangGraph checkpoint schema management")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in COMMANDS:
        sub = subparsers.add_parser(name, help=f"{name} the checkpoint schema")
        sub.add_argument("--backend", choices=["sqlite", "postgres"], help="override TA_CHECKPOINT_BACKEND")
        sub.add_argument("--path", help="override the SQLite checkpoint path")
        sub.add_argument("--url", help="override the Postgres connection URL")
        if name == "drop":
            sub.add_argument("--yes", action="store_true", help="confirm deleting all checkpoints")

    args = parser.parse_args(argv)
    if args.command == "drop" and not args.yes:
        print("drop deletes every stored checkpoint; re-run with --yes to confirm", file=sys.stderr)
        return 2

    try:
        settings = _build_settings(args)
        report = run(args.command, settings)
    except (CheckpointConfigurationError, ModuleNotFoundError, ImportError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2

    print(json.dumps({"ok": True, "command": args.command, **report}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
