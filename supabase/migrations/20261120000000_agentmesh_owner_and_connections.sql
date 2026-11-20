-- AgentMesh website-managed authorization schema.
-- Apply in the Supabase SQL editor (or via the Supabase CLI) when the app's
-- automatic `create_all` is not sufficient / for explicit schema review.
--
-- The owner table is deliberately namespaced: a bare `public.users` table is
-- common in Supabase projects and can collide with application models.

CREATE TABLE IF NOT EXISTS public.agentmesh_users (
    id             varchar(36) PRIMARY KEY,
    email          varchar(255) NOT NULL UNIQUE,
    password_hash  text NOT NULL,
    is_owner       boolean NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    last_login_at  timestamptz
);

CREATE INDEX IF NOT EXISTS ix_agentmesh_users_email
    ON public.agentmesh_users (email);

CREATE TABLE IF NOT EXISTS public.oauth_client_configs (
    id                     varchar(40) PRIMARY KEY,
    client_id              varchar(255) NOT NULL DEFAULT '',
    client_secret_encrypted text,
    redirect_uri           varchar(500) NOT NULL DEFAULT '',
    scopes                 text NOT NULL DEFAULT '',
    updated_at             timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.provider_connections (
    id                   varchar(36) PRIMARY KEY,
    provider             varchar(30) NOT NULL,
    label                varchar(120) NOT NULL DEFAULT '',
    account              varchar(255) NOT NULL DEFAULT '',
    credential_encrypted text NOT NULL,
    is_active            boolean NOT NULL DEFAULT false,
    is_enabled           boolean NOT NULL DEFAULT true,
    status               varchar(20) NOT NULL DEFAULT 'connected',
    expires_at           timestamptz,
    last_used_at         timestamptz,
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_provider_connections_provider
    ON public.provider_connections (provider);

CREATE INDEX IF NOT EXISTS ix_provider_connections_status
    ON public.provider_connections (status);

CREATE TABLE IF NOT EXISTS public.tool_permissions (
    id              varchar(36) PRIMARY KEY,
    integration_key varchar(80) NOT NULL,
    tool_name       varchar(120) NOT NULL,
    enabled         boolean NOT NULL DEFAULT true,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_tool_permissions_key_tool UNIQUE (integration_key, tool_name)
);

CREATE INDEX IF NOT EXISTS ix_tool_permissions_key_tool
    ON public.tool_permissions (integration_key, tool_name);

-- Verify with:
-- SELECT table_name FROM information_schema.tables
-- WHERE table_schema = 'public'
--   AND table_name IN ('agentmesh_users', 'oauth_client_configs',
--                      'provider_connections', 'tool_permissions');
