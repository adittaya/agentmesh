"""Unit tests for the Postgres -> D1 migration helpers.

These tests never touch a database: they exercise the pure SQL-rendering and
spec-selection logic in ``scripts/migrate_supabase_to_d1.py``.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "migrate_supabase_to_d1.py"
_spec = importlib.util.spec_from_file_location("migrate_supabase_to_d1", SCRIPT)
assert _spec and _spec.loader
migrate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = migrate
_spec.loader.exec_module(migrate)


def test_sql_literal_scalar_types() -> None:
    assert migrate.sql_literal(None) == "NULL"
    assert migrate.sql_literal(True) == "1"
    assert migrate.sql_literal(False) == "0"
    assert migrate.sql_literal(42) == "42"
    assert migrate.sql_literal(3.5) == "3.5"
    assert migrate.sql_literal("plain") == "'plain'"
    assert migrate.sql_literal("it's") == "'it''s'"


def test_sql_literal_datetime_is_utc_iso() -> None:
    naive = datetime(2026, 12, 10, 15, 30, 0)
    assert migrate.sql_literal(naive) == "'2026-12-10T15:30:00+00:00'"

    aware = datetime(2026, 12, 10, 15, 30, 0, tzinfo=timezone.utc)
    assert migrate.sql_literal(aware) == "'2026-12-10T15:30:00+00:00'"


def test_sql_literal_json_is_compact_and_quoted() -> None:
    assert migrate.sql_literal({"b": 1, "a": 2}) == "'{\"a\":2,\"b\":1}'"
    assert migrate.sql_literal([1, "x"]) == "'[1,\"x\"]'"


def test_sql_literal_rejects_non_finite_floats() -> None:
    assert migrate.sql_literal(float("nan")) == "NULL"
    assert migrate.sql_literal(float("inf")) == "NULL"


def test_quote_text_escapes_single_quotes() -> None:
    assert migrate.quote_text("a'b''c") == "'a''b''''c'"


def test_sql_literal_preserves_newlines() -> None:
    # Newlines are valid inside a quoted SQL string; the exporter must not
    # split statements by line when writing per-table chunks.
    assert migrate.sql_literal("line1\nline2") == "'line1\nline2'"


def test_render_table_sql_handles_newline_values_without_extra_statements() -> None:
    spec = migrate.TableSpec("task_runs", ("id", "summary"), "id")
    sql = migrate.render_table_sql(spec, [("a", "first\nsecond"), ("b", "plain")])
    assert sql.count("INSERT INTO task_runs") == 2
    assert "first\nsecond" in sql


def test_insert_statement_upserts_on_conflict() -> None:
    spec = migrate.TableSpec("agentmesh_projects", ("id", "name", "is_default"), "id")
    statement = migrate.insert_statement(spec, ("default", "Default", True))
    assert statement == (
        "INSERT INTO agentmesh_projects (id, name, is_default) "
        "VALUES ('default', 'Default', 1) "
        "ON CONFLICT (id) DO UPDATE SET name = excluded.name, "
        "is_default = excluded.is_default;"
    )


def test_insert_statement_rejects_column_mismatch() -> None:
    spec = migrate.TableSpec("t", ("id", "name"), "id")
    with pytest.raises(migrate.MigrationError):
        migrate.insert_statement(spec, ("only-one",))


def test_render_table_sql_contains_header_and_rows() -> None:
    spec = migrate.TableSpec("agent_files", ("token", "original_name"), "token")
    sql = migrate.render_table_sql(spec, [("abc", "a.zip"), ("def", "b.zip")])
    assert "-- AgentMesh D1 import: agent_files (2 rows)" in sql
    assert "-- Upsert key: token" in sql
    assert sql.count("INSERT INTO agent_files") == 2


def test_tables_cover_phase3_scope() -> None:
    names = [spec.name for spec in migrate.TABLES]
    required = {
        "agentmesh_projects",
        "agentmesh_users",
        "oauth_client_configs",
        "provider_connections",
        "tool_permissions",
        "integrations",
        "sandbox_profiles",
        "task_runs",
        "api_keys",
        "agent_files",
        "package_plans",
    }
    assert required.issubset(set(names))
    # FK parents must be copied before children.
    assert names.index("agentmesh_projects") < names.index("provider_connections")
    assert names.index("sandbox_profiles") < names.index("task_runs")
    assert names.index("agentmesh_projects") < names.index("agent_files")


def test_effective_spec_keeps_optional_columns_when_present() -> None:
    spec = migrate.TABLE_INDEX["agent_files"]
    existing = {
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
    }
    effective = migrate.effective_spec(spec, existing)
    assert effective is not None
    assert effective.conflict == "token"
    assert "download_count" in effective.columns


def test_effective_spec_drops_missing_optional_columns() -> None:
    spec = migrate.TABLE_INDEX["agent_files"]
    existing = {
        "project_id",
        "token",
        "original_name",
        "stored_name",
        "content_type",
        "size_bytes",
        "sha256",
        "created_at",
        "expires_at",
    }
    effective = migrate.effective_spec(spec, existing)
    assert effective is not None
    assert "id" not in effective.columns
    assert "download_count" not in effective.columns


def test_effective_spec_returns_none_for_missing_required_column() -> None:
    spec = migrate.TABLE_INDEX["provider_connections"]
    assert migrate.effective_spec(spec, {"id", "provider"}) is None


def test_chunked_splits_rows_and_rejects_bad_size() -> None:
    assert migrate.chunked([1, 2, 3, 4, 5], 2) == [[1, 2], [3, 4], [5]]
    with pytest.raises(migrate.MigrationError):
        migrate.chunked([1], 0)


def test_normalize_dsn_accepts_sqlalchemy_urls() -> None:
    assert migrate.normalize_dsn("postgres+asyncpg://u:p@h/db") == "postgresql://u:p@h/db"
    assert migrate.normalize_dsn("postgresql+asyncpg://u:p@h/db") == "postgresql://u:p@h/db"
    assert migrate.normalize_dsn("postgres://u:p@h/db") == "postgresql://u:p@h/db"


def test_wrangler_command_targets_remote_d1() -> None:
    command = migrate.wrangler_command(
        Path("worker/wrangler.toml"),
        "agentmesh-db",
        Path("build/x.sql"),
        remote=True,
        wrangler="wrangler",
    )
    assert command[:4] == ["wrangler", "d1", "execute", "agentmesh-db"]
    assert "--file" in command and "build/x.sql" in command
    assert "--remote" in command
    assert "--yes" in command


def test_parse_tables_rejects_unknown_names() -> None:
    with pytest.raises(migrate.MigrationError):
        migrate.parse_tables("agentmesh_projects,not_a_table")
    selected = migrate.parse_tables("agent_files")
    assert [spec.name for spec in selected] == ["agent_files"]


def test_validate_ident_rejects_injection() -> None:
    with pytest.raises(migrate.MigrationError):
        migrate.validate_ident("agent_files; DROP TABLE x")
