#!/usr/bin/env python3
"""Preview or apply bounded retention cleanup on Supabase/Postgres.

The database owns the retention rules in
``public.agentmesh_cleanup_history(...)`` (see
``supabase/migrations/20261231000004_retention_cleanup.sql``). This script is a
thin CLI wrapper around that function:

* default mode is a dry run that counts rows past each retention cutoff and
  changes nothing;
* ``--apply`` invokes the batched cleanup function and prints rows deleted;
* ``--json`` emits machine-readable output for scheduled jobs.

The DSN comes from ``--dsn`` or ``DATABASE_URL`` and is never printed. Both
``postgres://`` and ``postgresql://`` URLs (including Supabase ``sslmode=...``)
are accepted.

Examples
--------
Preview with defaults::

    DATABASE_URL=postgresql://... python3 scripts/cleanup_database.py

Apply with custom retention and bounded batches::

    DATABASE_URL=postgresql://... python3 scripts/cleanup_database.py --apply \\
        --usage-days 60 --batch-size 2000 --max-batches 25 --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

# (table, timestamp column, retention argument, bind name)
DRY_RUN_TARGETS: tuple[tuple[str, str, str, str], ...] = (
    ("ai_usage_records", "created_at", "usage_days", "days"),
    ("ai_error_logs", "created_at", "error_days", "days"),
    ("ai_generations", "created_at", "generation_days", "days"),
    ("ai_routing_events", "created_at", "routing_days", "days"),
    ("ai_supervisor_events", "created_at", "supervisor_days", "days"),
    ("ai_supervisor_requests", "created_at", "supervisor_days", "days"),
    ("ai_prompt_history", "created_at", "prompt_days", "days"),
    ("ai_activity_history", "created_at", "activity_days", "days"),
    ("ai_gateway_affinities", "expires_at", "affinity_grace_hours", "hours"),
)

CLEANUP_SQL = text(
    """
    SELECT target_table, rows_deleted
    FROM public.agentmesh_cleanup_history(
        :usage_days,
        :error_days,
        :generation_days,
        :routing_days,
        :supervisor_days,
        :prompt_days,
        :activity_days,
        :affinity_grace_hours,
        :batch_size,
        :max_batches
    )
    """
)


@dataclass(frozen=True)
class CleanupOptions:
    usage_days: int = 90
    error_days: int = 30
    generation_days: int = 30
    routing_days: int = 14
    supervisor_days: int = 30
    prompt_days: int = 90
    activity_days: int = 30
    affinity_grace_hours: int = 24
    batch_size: int = 5000
    max_batches: int = 100

    def as_params(self) -> dict[str, int]:
        # Mirror the GREATEST(...) clamps in the SQL cleanup function.
        return {
            "usage_days": max(0, self.usage_days),
            "error_days": max(0, self.error_days),
            "generation_days": max(0, self.generation_days),
            "routing_days": max(0, self.routing_days),
            "supervisor_days": max(0, self.supervisor_days),
            "prompt_days": max(0, self.prompt_days),
            "activity_days": max(0, self.activity_days),
            "affinity_grace_hours": max(0, self.affinity_grace_hours),
            "batch_size": max(1, self.batch_size),
            "max_batches": max(1, self.max_batches),
        }

    def as_dict(self) -> dict[str, int]:
        return self.as_params()


def normalize_async_dsn(raw: str) -> str:
    """Normalise a Supabase/Render Postgres URL for SQLAlchemy asyncpg."""

    value = (raw or "").strip()
    if not value:
        raise ValueError(
            "A PostgreSQL DSN is required via --dsn or the DATABASE_URL environment variable."
        )
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://") :]
    if value.startswith("postgresql://"):
        value = "postgresql+asyncpg://" + value[len("postgresql://") :]
    if not value.startswith("postgresql+asyncpg://"):
        raise ValueError(
            "cleanup_database.py requires a PostgreSQL/Supabase DSN "
            "(postgresql:// or postgres://); SQLite uses app-level cleanup instead."
        )
    parts = urlsplit(value)
    query = dict(parse_qsl(parts.query))
    sslmode = query.pop("sslmode", None)
    query.pop("channel_binding", None)
    if sslmode and "ssl" not in query:
        query["ssl"] = (
            "require"
            if sslmode in {"require", "verify-ca", "verify-full"}
            else sslmode
        )
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


async def run_cleanup(
    dsn: str, options: CleanupOptions, *, apply: bool = False
) -> dict[str, Any]:
    """Run the cleanup (or dry-run counts) and return a JSON-safe report."""

    engine = create_async_engine(normalize_async_dsn(dsn), pool_pre_ping=True)
    params = options.as_params()
    try:
        if apply:
            async with engine.begin() as connection:
                result = await connection.execute(CLEANUP_SQL, params)
                rows = [
                    {"table": str(table), "rows_deleted": int(rows_deleted or 0)}
                    for table, rows_deleted in result.all()
                ]
            return {
                "mode": "apply",
                "retention": options.as_dict(),
                "tables": rows,
            }

        tables: list[dict[str, Any]] = []
        async with engine.connect() as connection:
            for table, column, option_name, bind_name in DRY_RUN_TARGETS:
                amount = params[option_name]
                # Table/column names come from the fixed allowlist above.
                query = text(
                    f"""
                    SELECT
                        now() - make_interval({bind_name} => :amount) AS cutoff,
                        count(*) FILTER (
                            WHERE {column} < now() - make_interval({bind_name} => :amount)
                        ) AS expired
                    FROM public.{table}
                    """
                )
                cutoff, expired = (await connection.execute(query, {"amount": amount})).one()
                tables.append(
                    {
                        "table": table,
                        "cutoff": cutoff.isoformat() if isinstance(cutoff, datetime) else str(cutoff),
                        "expired": int(expired or 0),
                    }
                )
        return {
            "mode": "dry_run",
            "retention": options.as_dict(),
            "tables": tables,
        }
    finally:
        await engine.dispose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Preview or apply bounded retention cleanup using "
            "public.agentmesh_cleanup_history() on Supabase/Postgres."
        )
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("DATABASE_URL", ""),
        help="PostgreSQL DSN (defaults to $DATABASE_URL). Never printed.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete expired rows (default is a dry run that only counts them).",
    )
    parser.add_argument("--usage-days", type=int, default=90, help="ai_usage_records retention (days).")
    parser.add_argument("--error-days", type=int, default=30, help="ai_error_logs retention (days).")
    parser.add_argument("--generation-days", type=int, default=30, help="ai_generations retention (days).")
    parser.add_argument("--routing-days", type=int, default=14, help="ai_routing_events retention (days).")
    parser.add_argument("--supervisor-days", type=int, default=30, help="ai_supervisor_* retention (days).")
    parser.add_argument("--prompt-days", type=int, default=90, help="ai_prompt_history retention (days).")
    parser.add_argument("--activity-days", type=int, default=30, help="ai_activity_history retention (days).")
    parser.add_argument(
        "--affinity-grace-hours",
        type=int,
        default=24,
        help="Grace period after ai_gateway_affinities.expires_at (hours).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=5000,
        help="Rows deleted per bounded batch inside the SQL function.",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=100,
        help="Maximum batches per table per run (bounds lock/WAL impact).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table.")
    return parser


def _render_table(report: dict[str, Any]) -> str:
    lines = [f"mode: {report['mode']}"]
    if report["mode"] == "apply":
        lines.append(f"{'table':32} {'rows_deleted':>12}")
        for row in report["tables"]:
            lines.append(f"{row['table']:32} {row['rows_deleted']:>12}")
    else:
        lines.append(f"{'table':32} {'cutoff':30} {'expired':>10}")
        for row in report["tables"]:
            lines.append(f"{row['table']:32} {row['cutoff']:30} {row['expired']:>10}")
    return "\n".join(lines)


async def _main_async(args: argparse.Namespace) -> int:
    options = CleanupOptions(
        usage_days=args.usage_days,
        error_days=args.error_days,
        generation_days=args.generation_days,
        routing_days=args.routing_days,
        supervisor_days=args.supervisor_days,
        prompt_days=args.prompt_days,
        activity_days=args.activity_days,
        affinity_grace_hours=args.affinity_grace_hours,
        batch_size=args.batch_size,
        max_batches=args.max_batches,
    )
    try:
        report = await run_cleanup(args.dsn, options, apply=args.apply)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - CLI error boundary
        print(f"error: database cleanup failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_render_table(report))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
