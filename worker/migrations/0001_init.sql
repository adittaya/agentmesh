-- AgentMesh D1 schema (Cloudflare D1 / SQLite dialect).
--
-- This mirrors the Postgres models in `app/models.py` for the tables the edge
-- worker and the strangler backend are expected to own during Phase 3:
--
--   projects, oauth client config, provider connections, tool permissions,
--   integrations, sandbox profiles, task runs, API keys, package plans.
--
-- `agent_files` (artifact metadata) is handled separately in 0002 because the
-- live edge worker may have created a reduced version of that table already.
--
-- Conventions:
--   * ids are TEXT (UUIDs or short slugs such as the `default` project).
--   * booleans are INTEGER 0/1 (SQLite has no native boolean).
--   * timestamps are ISO-8601 TEXT in UTC (SQLite has no timestamptz).
--   * JSON payloads are TEXT and are kept byte-for-byte from Postgres.
--
-- Apply with:
--   npx wrangler d1 migrations apply agentmesh-db --remote --config worker/wrangler.toml
--
-- Migrations are tracked by Wrangler, so each file runs once per database.

-- ── Workspace registry ──────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS agentmesh_projects (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_default  INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_agentmesh_projects_default
    ON agentmesh_projects (is_default) WHERE is_default = 1;

INSERT INTO agentmesh_projects (id, name, description, is_default, created_at, updated_at)
VALUES ('default', 'Default', 'The original AgentMesh workspace.', 1,
        strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
        strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
ON CONFLICT (id) DO NOTHING;

-- ── Owner account ───────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS agentmesh_users (
    id            TEXT PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_owner      INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_agentmesh_users_email
    ON agentmesh_users (email);

-- ── Google OAuth application config (per project) ───────────────────────────

CREATE TABLE IF NOT EXISTS oauth_client_configs (
    id                     TEXT PRIMARY KEY,
    project_id             TEXT NOT NULL DEFAULT 'default',
    client_id              TEXT NOT NULL DEFAULT '',
    client_secret_encrypted TEXT,
    redirect_uri           TEXT NOT NULL DEFAULT '',
    scopes                 TEXT NOT NULL DEFAULT '',
    updated_at             TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_oauth_clients_project
    ON oauth_client_configs (project_id);

-- ── Provider credentials (Google/Colab, GitHub) ─────────────────────────────

CREATE TABLE IF NOT EXISTS provider_connections (
    id                   TEXT PRIMARY KEY,
    project_id           TEXT NOT NULL DEFAULT 'default',
    provider             TEXT NOT NULL,
    label                TEXT NOT NULL DEFAULT '',
    account              TEXT NOT NULL DEFAULT '',
    credential_encrypted TEXT NOT NULL,
    is_active            INTEGER NOT NULL DEFAULT 0,
    is_enabled           INTEGER NOT NULL DEFAULT 1,
    status               TEXT NOT NULL DEFAULT 'connected',
    expires_at           TEXT,
    last_used_at         TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_provider_connections_provider
    ON provider_connections (provider);
CREATE INDEX IF NOT EXISTS ix_provider_connections_status
    ON provider_connections (status);
CREATE INDEX IF NOT EXISTS ix_provider_connections_project_provider
    ON provider_connections (project_id, provider);
CREATE INDEX IF NOT EXISTS ix_provider_connections_project_status
    ON provider_connections (project_id, status);

-- A project may have at most one active credential per provider.
CREATE UNIQUE INDEX IF NOT EXISTS uq_provider_connections_active
    ON provider_connections (project_id, provider) WHERE is_active = 1;

-- ── Per-tool enable flags ───────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS tool_permissions (
    id              TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL DEFAULT 'default',
    integration_key TEXT NOT NULL,
    tool_name       TEXT NOT NULL,
    enabled         INTEGER NOT NULL DEFAULT 1,
    updated_at      TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_tool_permissions_project_key_tool
    ON tool_permissions (project_id, integration_key, tool_name);

-- ── Managed integrations ────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS integrations (
    id               TEXT PRIMARY KEY,
    project_id       TEXT NOT NULL DEFAULT 'default',
    key              TEXT NOT NULL,
    name             TEXT NOT NULL,
    type             TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    endpoint         TEXT NOT NULL DEFAULT '',
    enabled          INTEGER NOT NULL DEFAULT 1,
    status           TEXT NOT NULL DEFAULT 'disconnected',
    config_encrypted TEXT,
    permissions_json TEXT NOT NULL DEFAULT '{}',
    health_json      TEXT NOT NULL DEFAULT '{}',
    last_error       TEXT,
    last_checked_at  TEXT,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_integrations_project_key
    ON integrations (project_id, key);
CREATE INDEX IF NOT EXISTS ix_integrations_key
    ON integrations (key);
CREATE INDEX IF NOT EXISTS ix_integrations_status
    ON integrations (status);

-- ── Sandbox profiles ────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS sandbox_profiles (
    id             TEXT PRIMARY KEY,
    project_id     TEXT NOT NULL DEFAULT 'default',
    name           TEXT NOT NULL,
    csb_api_key    TEXT NOT NULL,
    csb_sandbox_id TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active',
    last_error     TEXT,
    last_seen_at   TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_sandbox_profiles_project_name
    ON sandbox_profiles (project_id, name);
CREATE INDEX IF NOT EXISTS ix_sandbox_profiles_sandbox_id
    ON sandbox_profiles (csb_sandbox_id);
CREATE INDEX IF NOT EXISTS ix_sandbox_profiles_status
    ON sandbox_profiles (status);

-- ── Task runs ───────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS task_runs (
    id               TEXT PRIMARY KEY,
    project_id       TEXT NOT NULL DEFAULT 'default',
    sandbox_id       TEXT REFERENCES sandbox_profiles (id) ON DELETE SET NULL,
    sandbox_name     TEXT NOT NULL,
    kind             TEXT NOT NULL,
    summary          TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'running',
    exit_code        INTEGER,
    duration_ms      INTEGER,
    output_preview   TEXT,
    error_message    TEXT,
    orchestration_id TEXT,
    created_at       TEXT NOT NULL,
    started_at       TEXT,
    finished_at      TEXT
);

CREATE INDEX IF NOT EXISTS ix_task_runs_project_status_created
    ON task_runs (project_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_task_runs_status_created
    ON task_runs (status, created_at);
CREATE INDEX IF NOT EXISTS ix_task_runs_sandbox_id
    ON task_runs (sandbox_id);
CREATE INDEX IF NOT EXISTS ix_task_runs_orchestration_id
    ON task_runs (orchestration_id);

-- ── API keys ────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS api_keys (
    id            TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL DEFAULT 'default',
    name          TEXT NOT NULL,
    prefix        TEXT NOT NULL,
    key_hash      TEXT NOT NULL UNIQUE,
    key_encrypted TEXT NOT NULL,
    scopes        TEXT NOT NULL DEFAULT '*',
    created_at    TEXT NOT NULL,
    expires_at    TEXT,
    last_used_at  TEXT,
    revoked_at    TEXT
);

CREATE INDEX IF NOT EXISTS ix_api_keys_project_created
    ON api_keys (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_api_keys_prefix
    ON api_keys (prefix);

-- ── Package plans ───────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS package_plans (
    id                  TEXT PRIMARY KEY,
    project_id          TEXT NOT NULL DEFAULT 'default',
    plan_id             TEXT NOT NULL UNIQUE,
    sandbox_id          TEXT,
    sandbox_name        TEXT NOT NULL DEFAULT '',
    manager             TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'prepared',
    target_json         TEXT NOT NULL DEFAULT '{}',
    packages_json       TEXT NOT NULL DEFAULT '[]',
    artifacts_json      TEXT NOT NULL DEFAULT '[]',
    bundle_path         TEXT,
    bundle_sha256       TEXT NOT NULL DEFAULT '',
    bundle_size_bytes   INTEGER NOT NULL DEFAULT 0,
    approval_token_hash TEXT,
    require_approval    INTEGER NOT NULL DEFAULT 1,
    transferred_parts   INTEGER NOT NULL DEFAULT 0,
    installed_at        TEXT,
    last_error          TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_package_plans_project_created
    ON package_plans (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_package_plans_status
    ON package_plans (status);
CREATE INDEX IF NOT EXISTS ix_package_plans_sandbox_id
    ON package_plans (sandbox_id);
