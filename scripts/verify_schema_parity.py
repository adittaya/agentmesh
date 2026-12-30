#!/usr/bin/env python3
"""Verify that a Supabase/Postgres database matches the SQLAlchemy models.

The canonical source of truth for the AgentMesh schema is the SQLAlchemy
metadata in ``app/models.py`` and ``app/ai/models.py``, materialised through
``supabase/migrations/``. This script fails (exit code 1) when the live database
drifts from that metadata:

* missing or unexpected tables (except explicitly allowlisted
  migration-owned tables such as the supervisor tables);
* missing or unexpected columns;
* column type or nullability mismatches;
* missing, mismatched or unexpected indexes (name, columns, uniqueness and
  partial-index predicate);
* missing, mismatched or unexpected UNIQUE constraints.

The DSN comes from ``--dsn`` or ``DATABASE_URL`` and is never printed.

Example::

    DATABASE_URL=postgresql://... python3 scripts/verify_schema_parity.py
    python3 scripts/verify_schema_parity.py --dsn postgresql://... --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.dialects import postgresql

_PG_DIALECT = postgresql.dialect()

# Tables intentionally owned by SQL migrations/runtime rather than SQLAlchemy
# models. 20261229000000_resilient_supervisor.sql creates the durable-worker
# tables; the runtime only talks to them through Supabase REST/gateway helpers.
# ``render_keepalive`` is a pre-existing hosted-only heartbeat table kept for
# backward compatibility with external Render ping jobs.
DEFAULT_ALLOW_EXTRA_TABLES: frozenset[str] = frozenset(
    {"ai_supervisor_events", "ai_supervisor_requests", "render_keepalive"}
)


@dataclass(frozen=True)
class Problem:
    category: str
    table: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {
            "category": self.category,
            "table": self.table,
            "detail": self.detail,
        }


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
            "verify_schema_parity.py requires a PostgreSQL/Supabase DSN "
            "(postgresql:// or postgres://)."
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


def _canonical_type(value: Any) -> str:
    """Normalise dialect-specific type spellings used by Postgres reflection."""

    text = " ".join(str(value).upper().split())
    # SQLAlchemy's generic Float compiles to FLOAT on Postgres, which Postgres
    # stores/reflection-reports as DOUBLE PRECISION (both are float8).
    if text == "DOUBLE PRECISION":
        return "FLOAT"
    return text


def _normalize_predicate(value: Any) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).strip().split()).lower()
    while text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    return text or None


def _index_columns(index: Any) -> tuple[str, ...]:
    """Extract ordered column names from a SQLAlchemy Index (incl. DESC)."""

    names: list[str] = []
    for expression in index.expressions:
        current = expression
        for _ in range(8):
            if hasattr(current, "name"):
                names.append(str(current.name))
                break
            inner = getattr(current, "element", None)
            if inner is None:
                inner = getattr(current, "clause", None)
            if inner is None:
                names.append(str(current))
                break
            current = inner
        else:
            names.append(str(current))
    return tuple(names)


def load_model_metadata() -> Any:
    """Import the ORM models and return their SQLAlchemy MetaData."""

    root = Path(__file__).resolve().parent.parent
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import app.ai.models  # noqa: F401, PLC0415 - registers AI tables
    import app.models as core_models  # noqa: PLC0415

    return core_models.Base.metadata


def _expected_index(index: Any) -> dict[str, Any]:
    where = index.dialect_options.get("postgresql", {}).get("where")
    return {
        "unique": bool(index.unique),
        "columns": _index_columns(index),
        "where": _normalize_predicate(where),
    }


def _expected_schema(metadata: Any) -> dict[str, dict[str, Any]]:
    expected: dict[str, dict[str, Any]] = {}
    for name, table in metadata.tables.items():
        columns: dict[str, dict[str, Any]] = {}
        for column in table.columns:
            columns[column.name] = {
                "type": _canonical_type(column.type.compile(dialect=_PG_DIALECT)),
                "nullable": bool(column.nullable),
            }
        indexes: dict[str, dict[str, Any]] = {}
        for index in table.indexes:
            if index.name:
                indexes[index.name] = _expected_index(index)
        unique: dict[str, tuple[str, ...]] = {}
        for constraint in table.constraints:
            if constraint.__class__.__name__ == "UniqueConstraint" and constraint.name:
                unique[constraint.name] = tuple(
                    column.name for column in constraint.columns
                )
        expected[name] = {
            "columns": columns,
            "indexes": indexes,
            "unique": unique,
        }
    return expected


def _reflect_schema(connection: Any, schema: str) -> dict[str, dict[str, Any]]:
    from sqlalchemy import inspect  # noqa: PLC0415

    inspector = inspect(connection)
    actual: dict[str, dict[str, Any]] = {}
    for table in sorted(inspector.get_table_names(schema=schema)):
        columns: dict[str, dict[str, Any]] = {}
        for column in inspector.get_columns(table, schema=schema):
            columns[column["name"]] = {
                "type": _canonical_type(column["type"].compile(dialect=_PG_DIALECT)),
                "nullable": bool(column.get("nullable", True)),
            }
        indexes: dict[str, dict[str, Any]] = {}
        for index in inspector.get_indexes(table, schema=schema):
            # Unique-constraint backing indexes are reported in
            # get_unique_constraints() too; compare them as constraints only.
            if index.get("duplicates_constraint"):
                continue
            name = index.get("name")
            if not name:
                continue
            dialect_options = index.get("dialect_options", {})
            indexes[name] = {
                "unique": bool(index.get("unique")),
                "columns": tuple(index.get("column_names") or ()),
                "where": _normalize_predicate(dialect_options.get("postgresql_where")),
            }
        unique: dict[str, tuple[str, ...]] = {}
        for constraint in inspector.get_unique_constraints(table, schema=schema):
            name = constraint.get("name")
            if name:
                unique[name] = tuple(constraint.get("column_names") or ())
        actual[table] = {
            "columns": columns,
            "indexes": indexes,
            "unique": unique,
        }
    return actual


def compare_schemas(
    expected: dict[str, dict[str, Any]],
    actual: dict[str, dict[str, Any]],
    *,
    allow_extra_tables: set[str] | frozenset[str],
) -> list[Problem]:
    problems: list[Problem] = []
    expected_tables = set(expected)
    actual_tables = set(actual)

    for table in sorted(expected_tables - actual_tables):
        problems.append(Problem("missing_table", table, "table is missing from database"))
    for table in sorted(actual_tables - expected_tables):
        if table in allow_extra_tables:
            continue
        problems.append(
            Problem("unexpected_table", table, "table is not declared in SQLAlchemy metadata")
        )

    for table in sorted(expected_tables & actual_tables):
        exp_table = expected[table]
        act_table = actual[table]
        exp_columns = exp_table["columns"]
        act_columns = act_table["columns"]

        for name in sorted(set(exp_columns) - set(act_columns)):
            problems.append(
                Problem("missing_column", table, f"column '{name}' is missing from database")
            )
        for name in sorted(set(act_columns) - set(exp_columns)):
            problems.append(
                Problem(
                    "unexpected_column",
                    table,
                    f"column '{name}' is not declared in SQLAlchemy metadata",
                )
            )
        for name in sorted(set(exp_columns) & set(act_columns)):
            exp_col = exp_columns[name]
            act_col = act_columns[name]
            if exp_col["type"] != act_col["type"]:
                problems.append(
                    Problem(
                        "column_type",
                        table,
                        f"column '{name}': expected {exp_col['type']}, found {act_col['type']}",
                    )
                )
            if exp_col["nullable"] != act_col["nullable"]:
                problems.append(
                    Problem(
                        "column_nullability",
                        table,
                        f"column '{name}': expected nullable={exp_col['nullable']}, "
                        f"found nullable={act_col['nullable']}",
                    )
                )

        exp_indexes = exp_table["indexes"]
        act_indexes = act_table["indexes"]
        for name in sorted(set(exp_indexes) - set(act_indexes)):
            problems.append(
                Problem("missing_index", table, f"index '{name}' is missing from database")
            )
        for name in sorted(set(act_indexes) - set(exp_indexes)):
            problems.append(
                Problem(
                    "unexpected_index",
                    table,
                    f"index '{name}' is not declared in SQLAlchemy metadata",
                )
            )
        for name in sorted(set(exp_indexes) & set(act_indexes)):
            if exp_indexes[name] != act_indexes[name]:
                problems.append(
                    Problem(
                        "index_mismatch",
                        table,
                        f"index '{name}': expected {exp_indexes[name]}, "
                        f"found {act_indexes[name]}",
                    )
                )

        exp_unique = exp_table["unique"]
        act_unique = act_table["unique"]
        for name in sorted(set(exp_unique) - set(act_unique)):
            problems.append(
                Problem(
                    "missing_unique_constraint",
                    table,
                    f"unique constraint '{name}' is missing from database",
                )
            )
        for name in sorted(set(act_unique) - set(exp_unique)):
            problems.append(
                Problem(
                    "unexpected_unique_constraint",
                    table,
                    f"unique constraint '{name}' is not declared in SQLAlchemy metadata",
                )
            )
        for name in sorted(set(exp_unique) & set(act_unique)):
            if exp_unique[name] != act_unique[name]:
                problems.append(
                    Problem(
                        "unique_constraint_mismatch",
                        table,
                        f"unique constraint '{name}': expected columns "
                        f"{exp_unique[name]}, found {act_unique[name]}",
                    )
                )
    return problems


async def verify_schema(
    dsn: str,
    *,
    schema: str = "public",
    allow_extra_tables: set[str] | frozenset[str] = DEFAULT_ALLOW_EXTRA_TABLES,
) -> dict[str, Any]:
    """Compare the live database schema against SQLAlchemy metadata."""

    from sqlalchemy.ext.asyncio import create_async_engine  # noqa: PLC0415

    metadata = load_model_metadata()
    expected = _expected_schema(metadata)
    engine = create_async_engine(normalize_async_dsn(dsn), pool_pre_ping=True)
    try:
        async with engine.connect() as connection:
            actual = await connection.run_sync(_reflect_schema, schema)
    finally:
        await engine.dispose()

    problems = compare_schemas(expected, actual, allow_extra_tables=allow_extra_tables)
    allowlisted = sorted((set(actual) - set(expected)) & set(allow_extra_tables))
    return {
        "ok": not problems,
        "schema": schema,
        "expected_tables": len(expected),
        "actual_tables": len(actual),
        "allowlisted_tables": allowlisted,
        "problems": [problem.as_dict() for problem in problems],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify that a Supabase/Postgres schema matches SQLAlchemy metadata "
            "(tables, columns, types, nullability, indexes and unique constraints)."
        )
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("DATABASE_URL", ""),
        help="PostgreSQL DSN (defaults to $DATABASE_URL). Never printed.",
    )
    parser.add_argument("--schema", default="public", help="Database schema (default: public).")
    parser.add_argument(
        "--allow-extra-table",
        action="append",
        default=[],
        metavar="TABLE",
        help=(
            "Additional migration-owned table to allow as extra (repeatable). "
            f"Built-in allowlist: {', '.join(sorted(DEFAULT_ALLOW_EXTRA_TABLES))}."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of text.")
    return parser


async def _main_async(args: argparse.Namespace) -> int:
    allowed = set(DEFAULT_ALLOW_EXTRA_TABLES) | set(args.allow_extra_table or [])
    try:
        report = await verify_schema(args.dsn, schema=args.schema, allow_extra_tables=allowed)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - CLI error boundary
        print(f"error: schema parity check failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        if report["ok"]:
            allowlisted = (
                f", migration-owned allowed: {', '.join(report['allowlisted_tables'])}"
                if report["allowlisted_tables"]
                else ""
            )
            print(
                f"Schema parity OK: {report['expected_tables']} model tables matched "
                f"({report['actual_tables']} database tables{allowlisted})."
            )
        else:
            print(
                f"Schema parity FAILED: {len(report['problems'])} problem(s) "
                f"across {report['expected_tables']} model tables."
            )
            for problem in report["problems"]:
                print(
                    f"[{problem['category']}] {problem['table']}: {problem['detail']}"
                )
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
