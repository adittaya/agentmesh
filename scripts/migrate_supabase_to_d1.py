#!/usr/bin/env python3
"""Migrate AgentMesh metadata from Supabase Postgres to Cloudflare D1.

The target schema lives in ``worker/migrations/``. This tool reads every
project-scoped table from Postgres and emits SQLite/D1-compatible
``INSERT ... ON CONFLICT`` statements. It can write the SQL to a file, or apply
it with ``wrangler d1 execute``.

Examples
--------
Dry run (connect, count rows, write nothing)::

    DATABASE_URL=postgresql://... python3 scripts/migrate_supabase_to_d1.py --dry-run

Export one combined SQL file for review::

    DATABASE_URL=postgresql://... python3 scripts/migrate_supabase_to_d1.py --out d1.sql

Export per-table files and apply them to remote D1::

    DATABASE_URL=postgresql://... python3 scripts/migrate_supabase_to_d1.py --apply --remote

Only known identifier-safe table/column names are interpolated into SQL. Row
values are always quoted with the SQLite string-escaping rule. The DSN is never
printed, logged or written to disk.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Sequence

DEFAULT_DATABASE = "agentmesh-db"
DEFAULT_CONFIG = Path("worker/wrangler.toml")
DEFAULT_OUT_DIR = Path("build/d1-export")
DEFAULT_BATCH_SIZE = 200
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class TableSpec:
    """A table to copy and the column used for upserts."""

    name: str
    columns: tuple[str, ...]
    conflict: str

    def select_sql(self) -> str:
        """Return the (schema-qualified) SELECT for the source table."""
        validate_ident(self.name)
        for column in self.columns:
            validate_ident(column)
        return f"SELECT {', '.join(self.columns)} FROM public.{self.name}"


# Ordered so FK parents are inserted before their children.
TABLES: tuple[TableSpec, ...] = (
    TableSpec(
        "agentmesh_projects",
        ("id", "name", "description", "is_default", "created_at", "updated_at"),
        "id",
    ),
    TableSpec(
        "agentmesh_users",
        ("id", "email", "password_hash", "is_owner", "created_at", "last_login_at"),
        "id",
    ),
    TableSpec(
        "oauth_client_configs",
        (
            "id",
            "project_id",
            "client_id",
            "client_secret_encrypted",
            "redirect_uri",
            "scopes",
            "updated_at",
        ),
        "id",
    ),
    TableSpec(
        "provider_connections",
        (
            "id",
            "project_id",
            "provider",
            "label",
            "account",
            "credential_encrypted",
            "is_active",
            "is_enabled",
            "status",
            "expires_at",
            "last_used_at",
            "created_at",
            "updated_at",
        ),
        "id",
    ),
    TableSpec(
        "tool_permissions",
        ("id", "project_id", "integration_key", "tool_name", "enabled", "updated_at"),
        "id",
    ),
    TableSpec(
        "integrations",
        (
            "id",
            "project_id",
            "key",
            "name",
            "type",
            "description",
            "endpoint",
            "enabled",
            "status",
            "config_encrypted",
            "permissions_json",
            "health_json",
            "last_error",
            "last_checked_at",
            "created_at",
            "updated_at",
        ),
        "id",
    ),
    TableSpec(
        "sandbox_profiles",
        (
            "id",
            "project_id",
            "name",
            "csb_api_key",
            "csb_sandbox_id",
            "status",
            "last_error",
            "last_seen_at",
            "created_at",
            "updated_at",
        ),
        "id",
    ),
    TableSpec(
        "task_runs",
        (
            "id",
            "project_id",
            "sandbox_id",
            "sandbox_name",
            "kind",
            "summary",
            "status",
            "exit_code",
            "duration_ms",
            "output_preview",
            "error_message",
            "orchestration_id",
            "created_at",
            "started_at",
            "finished_at",
        ),
        "id",
    ),
    TableSpec(
        "api_keys",
        (
            "id",
            "project_id",
            "name",
            "prefix",
            "key_hash",
            "key_encrypted",
            "scopes",
            "created_at",
            "expires_at",
            "last_used_at",
            "revoked_at",
        ),
        "id",
    ),
    TableSpec(
        "agent_files",
        (
            "id",
            "project_id",
            "token",
            "original_name",
            "stored_name",
            "content_type",
            "size_bytes",
            "sha256",
            "created_at",
            "expires_at",
            "download_count",
            "last_downloaded_at",
        ),
        "token",
    ),
    TableSpec(
        "package_plans",
        (
            "id",
            "project_id",
            "plan_id",
            "sandbox_id",
            "sandbox_name",
            "manager",
            "status",
            "target_json",
            "packages_json",
            "artifacts_json",
            "bundle_path",
            "bundle_sha256",
            "bundle_size_bytes",
            "approval_token_hash",
            "require_approval",
            "transferred_parts",
            "installed_at",
            "last_error",
            "created_at",
            "updated_at",
        ),
        "id",
    ),
)

# Agent files expose `token` as the D1 primary key, so the source `id` is
# optional. The remaining tables require their conflict key to be present.
OPTIONAL_COLUMNS: dict[str, set[str]] = {
    "agent_files": {"id", "download_count", "last_downloaded_at"},
}

TABLE_INDEX = {spec.name: spec for spec in TABLES}


class MigrationError(RuntimeError):
    """Raised for invalid input or an unrecoverable export failure."""


def validate_ident(value: str) -> str:
    """Return ``value`` if it is a safe SQL identifier, else raise."""
    if not IDENT_RE.match(value):
        raise MigrationError(f"Unsafe SQL identifier: {value!r}")
    return value


def quote_text(value: str) -> str:
    """Quote a string using SQLite's single-quote escaping rule."""
    return "'" + value.replace("'", "''") + "'"


def _isoformat(value: datetime | date | time) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    return value.isoformat()


def sql_literal(value: Any) -> str:
    """Render a Python value as a SQLite/D1 SQL literal.

    * ``None`` -> ``NULL``
    * ``bool`` -> ``1`` / ``0``
    * ``int`` -> decimal
    * ``float`` -> decimal (finite values only; NaN/inf become ``NULL``)
    * ``datetime``/``date``/``time`` -> quoted ISO-8601
    * ``dict``/``list`` -> quoted compact JSON
    * everything else -> quoted string
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return "NULL"
        return repr(value)
    if isinstance(value, (datetime, date, time)):
        return quote_text(_isoformat(value))
    if isinstance(value, (dict, list)):
        return quote_text(json.dumps(value, separators=(",", ":"), sort_keys=True))
    if isinstance(value, (bytes, bytearray, memoryview)):
        # D1 has no bytea; store base64 text for diagnostics.
        import base64

        return quote_text(base64.b64encode(bytes(value)).decode("ascii"))
    return quote_text(str(value))


def insert_statement(spec: TableSpec, row: Sequence[Any]) -> str:
    """Build one upsert statement for ``row`` against ``spec``."""
    if len(row) != len(spec.columns):
        raise MigrationError(
            f"{spec.name}: expected {len(spec.columns)} columns, got {len(row)}"
        )
    columns = ", ".join(validate_ident(c) for c in spec.columns)
    values = ", ".join(sql_literal(value) for value in row)
    updates = ", ".join(
        f"{column} = excluded.{column}"
        for column in spec.columns
        if column != spec.conflict
    )
    if updates:
        conflict = f"ON CONFLICT ({spec.conflict}) DO UPDATE SET {updates}"
    else:
        conflict = f"ON CONFLICT ({spec.conflict}) DO NOTHING"
    return f"INSERT INTO {spec.name} ({columns}) VALUES ({values}) {conflict};"


def render_table_sql(spec: TableSpec, rows: Sequence[Sequence[Any]]) -> str:
    """Render one table's rows as a runnable SQL chunk."""
    header = (
        f"-- AgentMesh D1 import: {spec.name} ({len(rows)} rows)\n"
        f"-- Upsert key: {spec.conflict}\n"
    )
    body = "\n".join(insert_statement(spec, row) for row in rows)
    return header + body + "\n"


def chunked(items: Sequence[Any], size: int) -> list[Sequence[Any]]:
    if size <= 0:
        raise MigrationError("batch size must be positive")
    return [items[i : i + size] for i in range(0, len(items), size)]


def normalize_dsn(dsn: str) -> str:
    """Convert a SQLAlchemy-style DSN into the plain DSN asyncpg expects."""
    value = dsn.strip()
    value = value.replace("+asyncpg://", "://", 1)
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://") :]
    return value


def effective_spec(spec: TableSpec, existing_columns: set[str]) -> TableSpec | None:
    """Restrict a spec to columns present in the source; ``None`` if unusable."""
    optional = OPTIONAL_COLUMNS.get(spec.name, set())
    required = [column for column in spec.columns if column not in optional]
    missing_required = [column for column in required if column not in existing_columns]
    if missing_required:
        return None
    columns = tuple(column for column in spec.columns if column in existing_columns)
    if spec.conflict not in columns:
        return None
    return TableSpec(spec.name, columns, spec.conflict)


def wrangler_command(
    config: Path,
    database: str,
    sql_file: Path,
    *,
    remote: bool,
    wrangler: str | None = None,
) -> list[str]:
    """Build the ``wrangler d1 execute`` command for one SQL file."""
    base = shlex.split(wrangler or os.environ.get("WRANGLER", "npx --yes wrangler"))
    command = base + [
        "d1",
        "execute",
        database,
        "--config",
        str(config),
        "--file",
        str(sql_file),
        "--yes",
    ]
    command.append("--remote" if remote else "--local")
    return command


async def _existing_columns(conn: Any, table: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = $1",
        table,
    )
    return {row["column_name"] for row in rows}


async def _fetch_rows(conn: Any, spec: TableSpec) -> list[Sequence[Any]]:
    records = await conn.fetch(spec.select_sql())
    return [tuple(record[column] for column in spec.columns) for record in records]


async def export_tables(
    dsn: str,
    specs: Sequence[TableSpec],
    *,
    dry_run: bool,
    out: Path | None,
    out_dir: Path | None,
    batch_size: int,
    apply: bool,
    remote: bool,
    config: Path,
    database: str,
    wrangler: str | None,
) -> int:
    """Connect, export the requested tables, and optionally apply them."""
    try:
        import asyncpg  # type: ignore
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise MigrationError(
            "asyncpg is required: install it with `pip install -r requirements.txt`"
        ) from exc

    conn = await asyncpg.connect(normalize_dsn(dsn))
    exported: list[tuple[TableSpec, int]] = []
    try:
        prepared: list[tuple[TableSpec, list[Sequence[Any]]]] = []
        for spec in specs:
            existing = await _existing_columns(conn, spec.name)
            if not existing:
                print(f"skip {spec.name}: table not found in source", file=sys.stderr)
                continue
            effective = effective_spec(spec, existing)
            if effective is None:
                missing = [c for c in spec.columns if c not in existing]
                print(
                    f"skip {spec.name}: missing required columns {missing}",
                    file=sys.stderr,
                )
                continue
            rows = await _fetch_rows(conn, effective)
            exported.append((effective, len(rows)))
            prepared.append((effective, rows))
    finally:
        await conn.close()

    for spec, count in exported:
        print(f"{spec.name}: {count} rows")

    if dry_run:
        return 0

    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        combined = "\n".join(render_table_sql(spec, rows) for spec, rows in prepared)
        out.write_text(combined, encoding="utf-8")
        print(f"wrote {out}")

    files: list[Path] = []
    if apply or out_dir is not None:
        target_dir = out_dir or DEFAULT_OUT_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        for spec, rows in prepared:
            # Chunk by row statements (never split SQL text) so values that
            # contain newlines cannot be corrupted.
            for index, batch in enumerate(chunked(rows, batch_size), start=1):
                path = target_dir / f"{spec.name}_{index:03d}.sql"
                path.write_text(render_table_sql(spec, batch), encoding="utf-8")
                files.append(path)
        print(f"wrote {len(files)} SQL file(s) to {target_dir}")

    if apply:
        for path in files:
            command = wrangler_command(
                config, database, path, remote=remote, wrangler=wrangler
            )
            print(f"apply {path.name} ({'remote' if remote else 'local'})")
            result = subprocess.run(command, check=False)
            if result.returncode != 0:
                raise MigrationError(f"wrangler failed for {path} (exit {result.returncode})")

    return 0


def parse_tables(value: str | None) -> list[TableSpec]:
    if not value:
        return list(TABLES)
    wanted = [item.strip() for item in value.split(",") if item.strip()]
    unknown = [item for item in wanted if item not in TABLE_INDEX]
    if unknown:
        raise MigrationError(
            f"unknown table(s): {', '.join(unknown)}; "
            f"choose from {', '.join(TABLE_INDEX)}"
        )
    return [TABLE_INDEX[item] for item in wanted]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export AgentMesh metadata from Postgres to Cloudflare D1 SQL.",
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help="Postgres DSN (default: $DATABASE_URL). Never printed.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Count rows, write nothing.")
    parser.add_argument("--out", type=Path, default=None, help="Combined SQL output file.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help=f"Per-table SQL output directory (default: {DEFAULT_OUT_DIR}).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply exported files with `wrangler d1 execute`.",
    )
    parser.add_argument(
        "--remote",
        action="store_true",
        help="Apply to remote D1 (default: local D1).",
    )
    parser.add_argument(
        "--database",
        default=DEFAULT_DATABASE,
        help=f"D1 database name (default: {DEFAULT_DATABASE}).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help=f"Wrangler config (default: {DEFAULT_CONFIG}).",
    )
    parser.add_argument("--wrangler", default=None, help="Wrangler command override.")
    parser.add_argument(
        "--tables",
        default=None,
        help="Comma-separated subset, e.g. agentmesh_projects,agent_files.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"Rows per applied SQL file (default: {DEFAULT_BATCH_SIZE}).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = args.dsn or os.environ.get("DATABASE_URL")
    if not dsn:
        print(
            "error: no DSN. Set DATABASE_URL or pass --dsn (value is never printed).",
            file=sys.stderr,
        )
        return 2
    try:
        specs = parse_tables(args.tables)
        return asyncio.run(
            export_tables(
                dsn,
                specs,
                dry_run=args.dry_run,
                out=args.out,
                out_dir=args.out_dir,
                batch_size=args.batch_size,
                apply=args.apply,
                remote=args.remote,
                config=args.config,
                database=args.database,
                wrangler=args.wrangler,
            )
        )
    except MigrationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
