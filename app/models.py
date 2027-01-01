"""SQLAlchemy ORM models."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    desc,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.project_context import DEFAULT_PROJECT_ID


def utcnow() -> datetime:
    """Return the current UTC time as a timezone-aware datetime.

    Postgres returns aware datetimes while SQLite drops the offset; use
    :func:`as_utc` before comparing values read from the database.
    """

    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """Normalise a database datetime (naive SQLite or aware Postgres) to UTC."""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class User(Base):
    """The single website owner account (self sign-up on first run)."""

    # Namespaced to avoid colliding with a Supabase `public.users` table.
    __tablename__ = "agentmesh_users"
    __table_args__ = (
        UniqueConstraint("email", name="agentmesh_users_email_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    google_sub: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    is_owner: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Project(Base):
    """An isolated workspace with its own accounts, permissions and settings."""

    __tablename__ = "agentmesh_projects"
    __table_args__ = (
        Index(
            "uq_agentmesh_projects_default",
            "is_default",
            unique=True,
            postgresql_where=text("is_default"),
            sqlite_where=text("is_default"),
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class OAuthClientConfig(Base):
    """Website-managed Google OAuth application settings (no .env required)."""

    __tablename__ = "oauth_client_configs"
    __table_args__ = (UniqueConstraint("project_id", name="uq_oauth_clients_project"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    client_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    client_secret_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    redirect_uri: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    scopes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class ProviderConnection(Base):
    """A website-managed provider credential (Google/Colab or GitHub)."""

    __tablename__ = "provider_connections"
    __table_args__ = (
        Index("ix_provider_connections_project_provider", "project_id", "provider"),
        Index("ix_provider_connections_project_status", "project_id", "status"),
        Index(
            "uq_provider_connections_active",
            "project_id",
            "provider",
            unique=True,
            postgresql_where=text("is_active"),
            sqlite_where=text("is_active"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    provider: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    account: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    credential_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="connected", index=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class ToolPermission(Base):
    """Website-managed per-tool enable flag for every MCP tool."""

    __tablename__ = "tool_permissions"
    __table_args__ = (
        Index(
            "uq_tool_permissions_project_key_tool",
            "project_id",
            "integration_key",
            "tool_name",
            unique=True,
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    integration_key: Mapped[str] = mapped_column(String(80), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(120), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class SandboxProfile(Base):
    __tablename__ = "sandbox_profiles"
    __table_args__ = (Index("ix_sandbox_profiles_project_name", "project_id", "name"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    # Fernet ciphertext. Never store or return the plaintext key.
    csb_api_key: Mapped[str] = mapped_column(Text, nullable=False)
    csb_sandbox_id: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )

    tasks: Mapped[list["TaskRun"]] = relationship(
        back_populates="sandbox",
        passive_deletes=True,
    )


class AgentFile(Base):
    """A file uploaded by an agent for public, tokenized download."""

    __tablename__ = "agent_files"
    __table_args__ = (
        Index("ix_agent_files_project_expires", "project_id", "expires_at"),
        UniqueConstraint("token", name="agent_files_token_key"),
        UniqueConstraint("stored_name", name="agent_files_stored_name_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    token: Mapped[str] = mapped_column(String(128), nullable=False)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_name: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(160), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    download_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_downloaded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ApiKey(Base):
    """A generated control-plane API key with an optional expiry.

    Only a SHA-256 hash is used for authentication. An encrypted copy is kept
    so the dashboard can rebuild the tokenized /agent.md URL later; rotating
    SECRET_KEY makes that copy unreadable but does not invalidate the hash.
    """

    __tablename__ = "api_keys"
    __table_args__ = (
        Index("ix_api_keys_project_created", "project_id", desc("created_at")),
        UniqueConstraint("key_hash", name="api_keys_key_hash_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    prefix: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    key_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    # Comma-separated capability scopes. "*" grants full access for backward compatibility.
    scopes: Mapped[str] = mapped_column(String(500), nullable=False, default="*")
    provider: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TaskRun(Base):
    """A tracked execution (or filesystem operation) for the dashboard."""

    __tablename__ = "task_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    sandbox_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("sandbox_profiles.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sandbox_name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_preview: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    orchestration_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sandbox: Mapped[SandboxProfile | None] = relationship(back_populates="tasks")

    __table_args__ = (
        Index("ix_task_runs_project_status_created", "project_id", "status", desc("created_at")),
        Index("ix_task_runs_status_created", "status", "created_at"),
    )


class Integration(Base):
    """A managed integration exposed through the AgentMesh tool/MCP registry."""

    __tablename__ = "integrations"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_integrations_project_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    key: Mapped[str] = mapped_column(String(80), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    endpoint: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    enabled: Mapped[bool] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="disconnected", index=True)
    # Encrypted JSON configuration/credentials (never returned in plaintext).
    config_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    permissions_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    health_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )


class PackagePlan(Base):
    """A prepared offline package bundle and its tracked install lifecycle.

    Created by ``download_package``; consumed by ``install_package`` only after
    the one-time approval token is presented. Bundle bytes live under a
    0700 storage directory, never in the database.
    """

    __tablename__ = "package_plans"
    __table_args__ = (
        Index("ix_package_plans_project_created", "project_id", desc("created_at")),
        UniqueConstraint("plan_id", name="package_plans_plan_id_key"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    project_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=DEFAULT_PROJECT_ID
    )
    plan_id: Mapped[str] = mapped_column(String(64), nullable=False)
    sandbox_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    sandbox_name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    manager: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="prepared", index=True)
    target_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    packages_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    artifacts_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    bundle_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    bundle_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    bundle_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    approval_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    require_approval: Mapped[bool] = mapped_column(Integer, nullable=False, default=1)
    transferred_parts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    installed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow
    )
