-- AgentMesh project workspaces.
--
-- Every account, permission, integration setting, key, sandbox, task and file
-- belongs to a project. Legacy rows are backfilled to the `default` project so
-- unprefixed URLs keep working. Apply this in the Supabase SQL editor (or with
-- the Supabase CLI) after the owner/connections migration.
--
-- The statements are intentionally idempotent: tables and columns are created
-- only when missing, and old global constraints are dropped before the new
-- project-scoped ones are created.

-- ── Workspace registry ───────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.agentmesh_projects (
    id           varchar(64) PRIMARY KEY,
    name         varchar(120) NOT NULL,
    description  varchar(255) NOT NULL DEFAULT '',
    is_default   boolean NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);

INSERT INTO public.agentmesh_projects (id, name, description, is_default)
VALUES ('default', 'Default', 'The original AgentMesh workspace.', true)
ON CONFLICT (id) DO NOTHING;

CREATE UNIQUE INDEX IF NOT EXISTS uq_agentmesh_projects_default
    ON public.agentmesh_projects (is_default) WHERE is_default;

-- ── Tables created by the app, declared here for explicit review ────────────

CREATE TABLE IF NOT EXISTS public.integrations (
    id                  varchar(36) PRIMARY KEY,
    project_id          varchar(64) NOT NULL DEFAULT 'default',
    key                 varchar(80) NOT NULL,
    name                varchar(120) NOT NULL,
    type                varchar(40) NOT NULL,
    description         text NOT NULL DEFAULT '',
    endpoint            varchar(500) NOT NULL DEFAULT '',
    enabled             integer NOT NULL DEFAULT 1,
    status              varchar(20) NOT NULL DEFAULT 'disconnected',
    config_encrypted    text,
    permissions_json    text NOT NULL DEFAULT '{}',
    health_json         text NOT NULL DEFAULT '{}',
    last_error          text,
    last_checked_at     timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.package_plans (
    id                   varchar(36) PRIMARY KEY,
    project_id           varchar(64) NOT NULL DEFAULT 'default',
    plan_id              varchar(64) NOT NULL UNIQUE,
    sandbox_id           varchar(36),
    sandbox_name         varchar(120) NOT NULL DEFAULT '',
    manager              varchar(20) NOT NULL,
    status               varchar(20) NOT NULL DEFAULT 'prepared',
    target_json          text NOT NULL DEFAULT '{}',
    packages_json        text NOT NULL DEFAULT '[]',
    artifacts_json       text NOT NULL DEFAULT '[]',
    bundle_path          text,
    bundle_sha256        varchar(64) NOT NULL DEFAULT '',
    bundle_size_bytes    bigint NOT NULL DEFAULT 0,
    approval_token_hash  varchar(64),
    require_approval     integer NOT NULL DEFAULT 1,
    transferred_parts    integer NOT NULL DEFAULT 0,
    installed_at         timestamptz,
    last_error           text,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.api_keys (
    id              varchar(36) PRIMARY KEY,
    project_id      varchar(64) NOT NULL DEFAULT 'default',
    name            varchar(120) NOT NULL,
    prefix          varchar(16) NOT NULL,
    key_hash        varchar(64) NOT NULL UNIQUE,
    key_encrypted   text NOT NULL,
    scopes          varchar(500) NOT NULL DEFAULT '*',
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz,
    last_used_at    timestamptz,
    revoked_at      timestamptz
);

CREATE TABLE IF NOT EXISTS public.sandbox_profiles (
    id            varchar(36) PRIMARY KEY,
    project_id    varchar(64) NOT NULL DEFAULT 'default',
    name          varchar(120) NOT NULL,
    csb_api_key   text NOT NULL,
    csb_sandbox_id varchar(160) NOT NULL,
    status        varchar(20) NOT NULL DEFAULT 'active',
    last_error    text,
    last_seen_at  timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.task_runs (
    id               varchar(36) PRIMARY KEY,
    project_id       varchar(64) NOT NULL DEFAULT 'default',
    sandbox_id       varchar(36) REFERENCES public.sandbox_profiles(id) ON DELETE SET NULL,
    sandbox_name     varchar(120) NOT NULL,
    kind             varchar(30) NOT NULL,
    summary          text NOT NULL DEFAULT '',
    status           varchar(20) NOT NULL DEFAULT 'running',
    exit_code        integer,
    duration_ms      integer,
    output_preview   text,
    error_message    text,
    orchestration_id varchar(36),
    created_at       timestamptz NOT NULL DEFAULT now(),
    started_at       timestamptz,
    finished_at      timestamptz
);

CREATE TABLE IF NOT EXISTS public.agent_files (
    id                 varchar(36) PRIMARY KEY,
    project_id         varchar(64) NOT NULL DEFAULT 'default',
    token              varchar(128) NOT NULL UNIQUE,
    original_name      varchar(255) NOT NULL,
    stored_name        varchar(255) NOT NULL UNIQUE,
    content_type       varchar(160) NOT NULL,
    size_bytes         bigint NOT NULL,
    sha256             varchar(64) NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    expires_at         timestamptz NOT NULL,
    download_count     integer NOT NULL DEFAULT 0,
    last_downloaded_at timestamptz
);

-- ── Project columns on every scoped table ───────────────────────────────────
-- ADD COLUMN IF NOT EXISTS is a no-op for the tables created above. It adds the
-- column to older tables created before projects existed.

ALTER TABLE public.oauth_client_configs
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.provider_connections
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.tool_permissions
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.integrations
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.package_plans
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.api_keys
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.sandbox_profiles
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.task_runs
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';
ALTER TABLE public.agent_files
    ADD COLUMN IF NOT EXISTS project_id varchar(64) NOT NULL DEFAULT 'default';

-- ── Replace global uniqueness with project-scoped uniqueness ────────────────

ALTER TABLE public.tool_permissions
    DROP CONSTRAINT IF EXISTS uq_tool_permissions_key_tool;
DROP INDEX IF EXISTS public.uq_tool_permissions_key_tool;
DROP INDEX IF EXISTS public.ix_tool_permissions_key_tool;

ALTER TABLE public.integrations
    DROP CONSTRAINT IF EXISTS integrations_key_key;
DROP INDEX IF EXISTS public.integrations_key_key;
DROP INDEX IF EXISTS public.ix_integrations_key;

ALTER TABLE public.oauth_client_configs
    DROP CONSTRAINT IF EXISTS uq_oauth_clients_project;
DROP INDEX IF EXISTS public.uq_oauth_clients_project;

CREATE UNIQUE INDEX IF NOT EXISTS uq_tool_permissions_project_key_tool
    ON public.tool_permissions (project_id, integration_key, tool_name);
CREATE UNIQUE INDEX IF NOT EXISTS uq_integrations_project_key
    ON public.integrations (project_id, key);
CREATE UNIQUE INDEX IF NOT EXISTS uq_oauth_clients_project
    ON public.oauth_client_configs (project_id);

-- Ensure a project has at most one active credential per provider. Clean any
-- legacy duplicates first, keeping the most recently created connection.
UPDATE public.provider_connections pc
SET is_active = false
WHERE pc.is_active
  AND pc.id <> (
      SELECT keep.id
      FROM public.provider_connections keep
      WHERE keep.project_id = pc.project_id
        AND keep.provider = pc.provider
        AND keep.is_active
      ORDER BY keep.created_at DESC, keep.id DESC
      LIMIT 1
  );

CREATE UNIQUE INDEX IF NOT EXISTS uq_provider_connections_active
    ON public.provider_connections (project_id, provider) WHERE is_active;

-- ── Lookup indexes ──────────────────────────────────────────────────────────

CREATE INDEX IF NOT EXISTS ix_provider_connections_project_provider
    ON public.provider_connections (project_id, provider);
CREATE INDEX IF NOT EXISTS ix_provider_connections_project_status
    ON public.provider_connections (project_id, status);
CREATE INDEX IF NOT EXISTS ix_api_keys_project_created
    ON public.api_keys (project_id, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_sandbox_profiles_project_name
    ON public.sandbox_profiles (project_id, name);
CREATE INDEX IF NOT EXISTS ix_task_runs_project_status_created
    ON public.task_runs (project_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS ix_agent_files_project_expires
    ON public.agent_files (project_id, expires_at);
CREATE INDEX IF NOT EXISTS ix_package_plans_project_created
    ON public.package_plans (project_id, created_at DESC);

-- ── Verification ────────────────────────────────────────────────────────────
-- Run these queries after applying the migration. The first returns nine rows
-- (one per scoped table); the second returns the project-scoped unique indexes;
-- the third returns the default project row.

-- SELECT table_name, column_name, data_type, column_default
-- FROM information_schema.columns
-- WHERE table_schema = 'public'
--   AND table_name IN (
--     'oauth_client_configs', 'provider_connections', 'tool_permissions',
--     'integrations', 'package_plans', 'api_keys', 'sandbox_profiles',
--     'task_runs', 'agent_files'
--   )
--   AND column_name = 'project_id'
-- ORDER BY table_name;

-- SELECT indexname, indexdef
-- FROM pg_indexes
-- WHERE schemaname = 'public'
--   AND indexname IN (
--     'uq_agentmesh_projects_default', 'uq_oauth_clients_project',
--     'uq_integrations_project_key', 'uq_tool_permissions_project_key_tool',
--     'uq_provider_connections_active'
--   )
-- ORDER BY indexname;

-- SELECT id, name, is_default FROM public.agentmesh_projects ORDER BY name;
