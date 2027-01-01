"""Async SQLAlchemy engine and session management."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings
from app.project_context import DEFAULT_PROJECT_ID, set_project_id


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    settings.database_url,
    echo=False,
    future=True,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    pool_timeout=30,
    pool_recycle=1800,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
        """Enable WAL + foreign keys for better concurrent reads and integrity."""

        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


async def _resolve_request_project(request: Request, session: AsyncSession) -> str:
    """Resolve the project for one request: URL, session selection, then default."""

    from app.models import Project

    raw_id = request.path_params.get("project_id")
    if raw_id:
        project = await session.get(Project, str(raw_id))
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found.")
        request.state.project = project
        return set_project_id(session, project.id)

    path = request.url.path
    # Human dashboard pages follow the project selected in the website session.
    # Machine-facing URLs stay stable: unprefixed MCP/API/agent routes always
    # resolve the default project, even if the browser has another selected.
    machine_route = (
        path.endswith("/MCP")
        or path.endswith("/agent.md")
        or "/api/" in path
        or path.startswith("/agent.md")
    )
    selected = DEFAULT_PROJECT_ID if machine_route else (
        getattr(request, "session", {}).get("project_id") or DEFAULT_PROJECT_ID
    )
    project = await session.get(Project, str(selected))
    if project is None and selected != DEFAULT_PROJECT_ID:
        project = await session.get(Project, DEFAULT_PROJECT_ID)
    if project is not None:
        request.state.project = project

    # Every rendered page can offer the same project switcher without each
    # route re-querying the catalogue. The list is scoped to the signed-in
    # owner; project isolation is still enforced by set_project_id below.
    # Only fetch project choices on human-facing routes (not machine-facing
    # MCP/API/agent routes) to avoid an unnecessary query on every request.
    if not machine_route:
        from sqlalchemy import select

        projects = (await session.scalars(select(Project).order_by(Project.name))).all()
        request.state.project_choices = [
            {
                "id": item.id,
                "name": item.name,
                "active": bool(project is not None and item.id == project.id),
            }
            for item in projects
        ]
    else:
        request.state.project_choices = []

    return set_project_id(session, project.id if project is not None else str(selected))


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        try:
            await _resolve_request_project(request, session)
            yield session
        except Exception:
            await session.rollback()
            raise


_SCHEMA_COMPAT_STATEMENTS = [
    "ALTER TABLE api_keys ADD COLUMN scopes VARCHAR(500) NOT NULL DEFAULT '*'",
    "ALTER TABLE api_keys ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE api_keys ADD COLUMN provider VARCHAR(40)",
    "ALTER TABLE sandbox_profiles ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE task_runs ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE agent_files ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE oauth_client_configs ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE provider_connections ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE tool_permissions ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE integrations ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    "ALTER TABLE package_plans ADD COLUMN project_id VARCHAR(64) NOT NULL DEFAULT 'default'",
    # Supabase/Postgres: key used to be globally unique. Project-scoped
    # integrations need one record per key per project.
    "ALTER TABLE integrations DROP CONSTRAINT IF EXISTS integrations_key_key",
    "DROP INDEX IF EXISTS ix_tool_permissions_key_tool",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_integrations_project_key ON integrations (project_id, key)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_tool_permissions_project_key_tool ON tool_permissions (project_id, integration_key, tool_name)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_oauth_clients_project ON oauth_client_configs (project_id)",
    "ALTER TABLE agentmesh_users ADD COLUMN google_sub VARCHAR(255)",
]


async def _ensure_schema_compat() -> None:
    """Best-effort additive schema updates for deployments without migrations.

    Each statement runs in its own transaction. On Postgres a statement that
    fails (the column or index already exists) aborts the whole transaction, so
    sharing one would discard every statement after the first already-applied
    one — and, worse, could roll back unrelated work committed nearby.
    """

    for stmt in _SCHEMA_COMPAT_STATEMENTS:
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql(stmt)
        except Exception:
            # Column/table/constraint may already exist or backend may differ.
            pass


# Additive AI schema updates. These run in their own transactions (one per
# statement) because the best-effort block above shares a single transaction on
# Postgres, where the first already-applied ALTER aborts everything after it.


def _ai_schema_statements(datetime_type: str, dialect: str = "") -> list[str]:
    is_postgres = dialect in {"postgresql", "postgres"}
    return [
        # ai_models.variants_json stores a model's named varieties. The ai_*
        # tables shipped before this column existed, and create_all never
        # alters existing tables, so it has to be added here.
        "ALTER TABLE ai_models ADD COLUMN variants_json TEXT NOT NULL DEFAULT '[]'",
        # Multi-key rotation state: why a key is paused, when its quota
        # replenishes, and a per-key request counter for usage accounting.
        "ALTER TABLE ai_provider_credentials ADD COLUMN unavailable_reason VARCHAR(40) NOT NULL DEFAULT ''",
        f"ALTER TABLE ai_provider_credentials ADD COLUMN quota_reset_at {datetime_type}",
        "ALTER TABLE ai_provider_credentials ADD COLUMN request_count INTEGER NOT NULL DEFAULT 0",
        # Profile use case and context-window preference. ai_model_profiles may
        # already exist from an earlier deploy without these columns.
        "ALTER TABLE ai_model_profiles ADD COLUMN use_case VARCHAR(40) NOT NULL DEFAULT 'general'",
        "ALTER TABLE ai_model_profiles ADD COLUMN context_mode VARCHAR(20) NOT NULL DEFAULT 'flexible'",
        "ALTER TABLE ai_model_profiles ADD COLUMN context_window INTEGER",
        "ALTER TABLE ai_model_profiles ADD COLUMN source_profile_id VARCHAR(36) REFERENCES ai_model_profiles(id) ON DELETE SET NULL",
        "CREATE INDEX ix_ai_model_profiles_source_profile_id ON ai_model_profiles (source_profile_id)",
        # Capability intelligence engine: four-state detection with evidence,
        # separated input/output modalities, normalized endpoints, discovered
        # reasoning configuration, provider parameters, output limits and
        # family/routing-suffix grouping. ai_models ships from earlier deploys
        # without these columns, and create_all never alters existing tables.
        "ALTER TABLE ai_models ADD COLUMN capability_states_json TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE ai_models ADD COLUMN input_modalities_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE ai_models ADD COLUMN output_modalities_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE ai_models ADD COLUMN endpoints_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE ai_models ADD COLUMN reasoning_json TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE ai_models ADD COLUMN parameters_json TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE ai_models ADD COLUMN max_output_tokens INTEGER",
        "ALTER TABLE ai_models ADD COLUMN family VARCHAR(255) NOT NULL DEFAULT ''",
        "ALTER TABLE ai_models ADD COLUMN routing_suffix VARCHAR(80) NOT NULL DEFAULT ''",
        # Provider-advertised model-level RPM/RPD hints for key rotation, and
        # advisory usage rows that never enforce a local rejection.
        "ALTER TABLE ai_models ADD COLUMN rpm_limit INTEGER",
        "ALTER TABLE ai_models ADD COLUMN rpd_limit INTEGER",
        "ALTER TABLE ai_models ADD COLUMN tpm_limit INTEGER",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN advisory BOOLEAN NOT NULL DEFAULT FALSE",
        # Intelligent quota management: TPM, concurrency, quota modes/scopes,
        # adaptive ceilings, header metadata, and credential last_success_at.
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN tpm_limit INTEGER",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN concurrency_limit INTEGER",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN quota_mode VARCHAR(20) NOT NULL DEFAULT 'manual'",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN quota_scope VARCHAR(20) NOT NULL DEFAULT 'key'",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN tpm_usage INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN tpm_reserved INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN active_concurrency INTEGER NOT NULL DEFAULT 0",
        f"ALTER TABLE ai_credential_model_quotas ADD COLUMN tpm_window_start {datetime_type}",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN adaptive_rpm_limit INTEGER",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN adaptive_tpm_limit INTEGER",
        "ALTER TABLE ai_credential_model_quotas ADD COLUMN header_limits_json TEXT NOT NULL DEFAULT '{}'",
        f"ALTER TABLE ai_provider_credentials ADD COLUMN last_success_at {datetime_type}",
        "CREATE INDEX IF NOT EXISTS ix_ai_quota_scope ON ai_credential_model_quotas (project_id, provider_key, model_id, quota_scope)",
        # The permanent "Default" profile exists before it is configured, so
        # provider_key and model_id must be nullable on existing tables. Fresh
        # databases get the nullable schema from create_all; this relaxes the
        # NOT NULL constraints on databases created earlier (Postgres syntax —
        # SQLite cannot alter nullability and simply keeps its create_all shape).
        *(
            [
                "ALTER TABLE ai_model_profiles ALTER COLUMN provider_key DROP NOT NULL",
                "ALTER TABLE ai_model_profiles ALTER COLUMN model_id DROP NOT NULL",
            ]
            if is_postgres
            else []
        ),
    ]


async def _ensure_ai_schema() -> None:
    try:
        dialect = engine.dialect.name
    except Exception:  # pragma: no cover - defensive
        dialect = ""
    # Postgres has no DATETIME type; it needs a real timestamp type. SQLite is
    # permissive and the rest of the schema uses DATETIME, so keep that there.
    datetime_type = "TIMESTAMP WITH TIME ZONE" if dialect in {"postgresql", "postgres"} else "DATETIME"
    for stmt in _ai_schema_statements(datetime_type, dialect):
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql(stmt)
        except Exception:
            # Column already exists or backend differs; nothing to do.
            pass
    # Recover lineage for older duplicates created before source_profile_id
    # existed. Only assign a parent when the project/provider/name match is
    # unique, so an ambiguous copy is never linked to the wrong profile.
    try:
        async with engine.begin() as connection:
            rows = (await connection.execute(text(
                "SELECT child.id, child.project_id, child.provider_key, "
                "substr(child.name, 1, length(child.name) - 7) AS base_name "
                "FROM ai_model_profiles AS child "
                "WHERE child.source_profile_id IS NULL AND child.name LIKE '% (copy)'"
            ))).all()
            for child_id, project_id, provider_key, base_name in rows:
                matches = (await connection.execute(text(
                    "SELECT id FROM ai_model_profiles "
                    "WHERE project_id = :project_id "
                    "AND (provider_key = :provider_key OR (provider_key IS NULL AND :provider_key IS NULL)) "
                    "AND name = :base_name AND id <> :child_id",
                    {"project_id": project_id, "provider_key": provider_key,
                     "base_name": base_name, "child_id": child_id},
                ))).all()
                if len(matches) == 1:
                    await connection.execute(text(
                        "UPDATE ai_model_profiles SET source_profile_id = :source_profile_id "
                        "WHERE id = :child_id AND source_profile_id IS NULL"
                    ), {"child_id": child_id, "source_profile_id": matches[0][0]})
    except Exception:
        # Older installations may not have profile tables yet; create_all
        # creates them before this migration on normal startup.
        pass


async def init_db() -> None:
    """Create tables on first run.

    The project intentionally keeps deployment simple. For schema changes after
    launch, add Alembic migrations rather than dropping the SQLite database.
    Runtime ALTERs (_ensure_schema_compat, _ensure_ai_schema) only run on
    SQLite/local deployments. Supabase/Postgres deployments use the explicit
    migration files in supabase/migrations/ instead.
    """

    # Import models so all metadata is registered before create_all.
    from app import (
        ai,  # noqa: F401
        models,  # noqa: F401
    )

    settings.ensure_directories()

    # Table creation commits in its OWN transaction. Every step below is
    # best-effort and can fail on an existing database (an already-applied ALTER,
    # or the duplicate default-project seed); on Postgres such a failure aborts a
    # shared transaction and would silently roll back any brand-new table that
    # create_all had just issued. Keeping create_all separate guarantees new
    # tables persist.
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    dialect = engine.dialect.name
    if dialect != "postgresql":
        # SQLite/local: run best-effort schema compat ALTERs as a fallback.
        await _ensure_schema_compat()
        await _ensure_ai_schema()

    await _seed_default_project()


async def _seed_default_project() -> None:
    from app.models import Project, utcnow

    try:
        async with engine.begin() as connection:
            await connection.execute(
                Project.__table__.insert().values(
                    id=DEFAULT_PROJECT_ID,
                    name="Default",
                    description="The original AgentMesh workspace.",
                    is_default=True,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
    except Exception:
        # Default project already exists.
        pass
