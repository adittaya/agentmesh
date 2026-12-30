-- AgentMesh: AI core schema baseline
--
-- Historically the AI tables were created lazily by SQLAlchemy
-- ``Base.metadata.create_all`` while later migrations altered or indexed them.
-- That made a fresh migration-only install impossible (20261227000000 assumes
-- ai_provider_credentials / ai_credential_model_quotas already exist).
--
-- This migration is the explicit Postgres source of truth for the base AI
-- tables. It is additive and idempotent: CREATE TABLE IF NOT EXISTS and
-- CREATE INDEX IF NOT EXISTS leave existing Supabase deployments untouched,
-- while later migrations continue to add their incremental columns/indexes.
-- Keep it in sync with app/ai/models.py when adding a new AI table.

-- ── Provider configuration and custom providers ──────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_provider_configs (
    id              VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    provider_key    VARCHAR(40) NOT NULL,
    enabled         BOOLEAN NOT NULL DEFAULT true,
    base_url        VARCHAR(500) NOT NULL DEFAULT '',
    discovery_url   VARCHAR(500) NOT NULL DEFAULT '',
    notes           TEXT NOT NULL DEFAULT '',
    config_json     TEXT NOT NULL DEFAULT '{}',
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_provider_project_key UNIQUE (project_id, provider_key)
);
CREATE INDEX IF NOT EXISTS ix_ai_provider_configs_provider_key
    ON public.ai_provider_configs (provider_key);

CREATE TABLE IF NOT EXISTS public.ai_custom_providers (
    id                        VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id                VARCHAR(64) NOT NULL DEFAULT 'default',
    provider_key              VARCHAR(40) NOT NULL,
    name                      VARCHAR(120) NOT NULL,
    adapter                   VARCHAR(30) NOT NULL DEFAULT 'openai_compatible',
    base_url                  VARCHAR(500) NOT NULL,
    models_path               VARCHAR(200) NOT NULL DEFAULT '/models',
    auth_header               VARCHAR(80) NOT NULL DEFAULT 'Authorization',
    auth_scheme               VARCHAR(30) NOT NULL DEFAULT 'Bearer',
    extra_headers_json        TEXT NOT NULL DEFAULT '{}',
    operations_json           TEXT NOT NULL DEFAULT '[]',
    default_capabilities_json TEXT NOT NULL DEFAULT '[]',
    streaming                 BOOLEAN NOT NULL DEFAULT true,
    enabled                   BOOLEAN NOT NULL DEFAULT true,
    notes                     TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_custom_provider_key UNIQUE (project_id, provider_key)
);
CREATE INDEX IF NOT EXISTS ix_ai_custom_providers_provider_key
    ON public.ai_custom_providers (provider_key);

-- ── Provider credentials and model catalog ──────────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_provider_credentials (
    id                     VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id             VARCHAR(64) NOT NULL DEFAULT 'default',
    provider_key           VARCHAR(40) NOT NULL,
    label                  VARCHAR(120) NOT NULL DEFAULT '',
    key_fingerprint        VARCHAR(16) NOT NULL,
    secret_encrypted       TEXT NOT NULL,
    provider_project_id    VARCHAR(64),
    priority               INTEGER NOT NULL DEFAULT 100,
    enabled                BOOLEAN NOT NULL DEFAULT true,
    status                 VARCHAR(20) NOT NULL DEFAULT 'healthy',
    cooldown_until         TIMESTAMPTZ,
    unavailable_reason     VARCHAR(40) NOT NULL DEFAULT '',
    quota_reset_at         TIMESTAMPTZ,
    consecutive_failures   INTEGER NOT NULL DEFAULT 0,
    success_count          INTEGER NOT NULL DEFAULT 0,
    failure_count          INTEGER NOT NULL DEFAULT 0,
    request_count          INTEGER NOT NULL DEFAULT 0,
    last_used_at           TIMESTAMPTZ,
    last_success_at        TIMESTAMPTZ,
    last_error             TEXT,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_credential_fingerprint
        UNIQUE (project_id, provider_key, key_fingerprint)
);
CREATE INDEX IF NOT EXISTS ix_ai_provider_credentials_provider_key
    ON public.ai_provider_credentials (provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_provider_credentials_status
    ON public.ai_provider_credentials (status);
CREATE INDEX IF NOT EXISTS ix_ai_credential_rotation
    ON public.ai_provider_credentials (project_id, provider_key, enabled, status);
CREATE INDEX IF NOT EXISTS ix_ai_credential_provider_project
    ON public.ai_provider_credentials (provider_project_id)
    WHERE provider_project_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS public.ai_models (
    id                         VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id                 VARCHAR(64) NOT NULL DEFAULT 'default',
    provider_key               VARCHAR(40) NOT NULL,
    provider_model_id          VARCHAR(255) NOT NULL,
    display_name               VARCHAR(255) NOT NULL DEFAULT '',
    capabilities_json          TEXT NOT NULL DEFAULT '[]',
    capability_overrides_json  TEXT NOT NULL DEFAULT '{}',
    capability_states_json     TEXT NOT NULL DEFAULT '{}',
    metadata_json              TEXT NOT NULL DEFAULT '{}',
    variants_json              TEXT NOT NULL DEFAULT '[]',
    input_modalities_json      TEXT NOT NULL DEFAULT '[]',
    output_modalities_json     TEXT NOT NULL DEFAULT '[]',
    endpoints_json             TEXT NOT NULL DEFAULT '[]',
    reasoning_json             TEXT NOT NULL DEFAULT '{}',
    parameters_json            TEXT NOT NULL DEFAULT '[]',
    context_window             INTEGER,
    max_output_tokens          INTEGER,
    rpm_limit                  INTEGER,
    rpd_limit                  INTEGER,
    tpm_limit                  INTEGER,
    family                     VARCHAR(255) NOT NULL DEFAULT '',
    routing_suffix             VARCHAR(80) NOT NULL DEFAULT '',
    input_cost_per_million     DOUBLE PRECISION,
    output_cost_per_million    DOUBLE PRECISION,
    enabled                    BOOLEAN NOT NULL DEFAULT true,
    source                     VARCHAR(20) NOT NULL DEFAULT 'discovered',
    discovered_at              TIMESTAMPTZ,
    created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_model_provider_id
        UNIQUE (project_id, provider_key, provider_model_id)
);
CREATE INDEX IF NOT EXISTS ix_ai_model_catalog
    ON public.ai_models (project_id, provider_key, enabled);
CREATE INDEX IF NOT EXISTS ix_ai_models_provider_key
    ON public.ai_models (provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_models_family
    ON public.ai_models (family);

-- ── Per-(credential, model) quota state ─────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_credential_model_quotas (
    id                   VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    provider_key         VARCHAR(40) NOT NULL,
    credential_id        VARCHAR(36) NOT NULL
                            REFERENCES public.ai_provider_credentials(id) ON DELETE CASCADE,
    model_id             VARCHAR(36) NOT NULL
                            REFERENCES public.ai_models(id) ON DELETE CASCADE,
    rpm_limit            INTEGER,
    rpd_limit            INTEGER,
    tpm_limit            INTEGER,
    concurrency_limit    INTEGER,
    quota_mode           VARCHAR(20) NOT NULL DEFAULT 'manual',
    quota_scope          VARCHAR(20) NOT NULL DEFAULT 'key',
    rpm_usage            INTEGER NOT NULL DEFAULT 0,
    rpd_usage            INTEGER NOT NULL DEFAULT 0,
    tpm_usage            INTEGER NOT NULL DEFAULT 0,
    tpm_reserved         INTEGER NOT NULL DEFAULT 0,
    active_concurrency   INTEGER NOT NULL DEFAULT 0,
    rpm_window_start     TIMESTAMPTZ,
    rpd_window_start     TIMESTAMPTZ,
    tpm_window_start     TIMESTAMPTZ,
    enabled              BOOLEAN NOT NULL DEFAULT true,
    adaptive_rpm_limit   INTEGER,
    adaptive_tpm_limit   INTEGER,
    header_limits_json   TEXT NOT NULL DEFAULT '{}',
    advisory             BOOLEAN NOT NULL DEFAULT false,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_credential_model_quota UNIQUE (credential_id, model_id)
);
CREATE INDEX IF NOT EXISTS ix_ai_credential_model_quotas_provider_key
    ON public.ai_credential_model_quotas (provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_quota_provider
    ON public.ai_credential_model_quotas (project_id, provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_quota_lookup
    ON public.ai_credential_model_quotas (credential_id, model_id, enabled);
CREATE INDEX IF NOT EXISTS ix_ai_quota_scope
    ON public.ai_credential_model_quotas (project_id, provider_key, model_id, quota_scope);
CREATE INDEX IF NOT EXISTS ix_ai_quota_model_enabled_project
    ON public.ai_credential_model_quotas (model_id, enabled, project_id);

-- ── Discovery, capabilities and MCP instances ───────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_discovery_runs (
    id                 VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id         VARCHAR(64) NOT NULL DEFAULT 'default',
    provider_key       VARCHAR(40) NOT NULL,
    mode               VARCHAR(20) NOT NULL DEFAULT 'full',
    status             VARCHAR(20) NOT NULL DEFAULT 'running',
    credential_label   VARCHAR(120) NOT NULL DEFAULT '',
    models_found       INTEGER NOT NULL DEFAULT 0,
    models_added       INTEGER NOT NULL DEFAULT 0,
    models_updated     INTEGER NOT NULL DEFAULT 0,
    models_unchanged   INTEGER NOT NULL DEFAULT 0,
    errors_json        TEXT NOT NULL DEFAULT '[]',
    stages_json        TEXT NOT NULL DEFAULT '{}',
    started_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS ix_ai_discovery_run_provider
    ON public.ai_discovery_runs (project_id, provider_key, started_at);
CREATE INDEX IF NOT EXISTS ix_ai_discovery_run_started
    ON public.ai_discovery_runs (started_at);
CREATE INDEX IF NOT EXISTS ix_ai_discovery_runs_provider_key
    ON public.ai_discovery_runs (provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_discovery_runs_status
    ON public.ai_discovery_runs (status);

CREATE TABLE IF NOT EXISTS public.ai_capability_definitions (
    id               VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    capability_key   VARCHAR(120) NOT NULL,
    category         VARCHAR(40) NOT NULL DEFAULT 'advanced',
    label            VARCHAR(160) NOT NULL DEFAULT '',
    description      TEXT NOT NULL DEFAULT '',
    source_provider  VARCHAR(40) NOT NULL DEFAULT '',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_capability_project_key UNIQUE (project_id, capability_key)
);

CREATE TABLE IF NOT EXISTS public.ai_mcp_instances (
    id                 VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id         VARCHAR(64) NOT NULL DEFAULT 'default',
    slug               VARCHAR(80) NOT NULL,
    name               VARCHAR(120) NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    instance_type      VARCHAR(20) NOT NULL,
    provider_key       VARCHAR(40),
    provider_keys_json TEXT NOT NULL DEFAULT '[]',
    enabled            BOOLEAN NOT NULL DEFAULT true,
    routing_policy     VARCHAR(30) NOT NULL DEFAULT 'priority',
    round_robin_cursor INTEGER NOT NULL DEFAULT 0,
    config_json        TEXT NOT NULL DEFAULT '{}',
    health_status      VARCHAR(20) NOT NULL DEFAULT 'unknown',
    last_checked_at    TIMESTAMPTZ,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_instance_project_slug UNIQUE (project_id, slug)
);
CREATE INDEX IF NOT EXISTS ix_ai_mcp_instances_slug
    ON public.ai_mcp_instances (slug);
CREATE INDEX IF NOT EXISTS ix_ai_mcp_instances_instance_type
    ON public.ai_mcp_instances (instance_type);
CREATE INDEX IF NOT EXISTS ix_ai_mcp_instances_provider_key
    ON public.ai_mcp_instances (provider_key);

CREATE TABLE IF NOT EXISTS public.ai_mcp_instance_models (
    id                          VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id                  VARCHAR(64) NOT NULL DEFAULT 'default',
    instance_id                 VARCHAR(36) NOT NULL
                                    REFERENCES public.ai_mcp_instances(id) ON DELETE CASCADE,
    model_id                    VARCHAR(36) NOT NULL
                                    REFERENCES public.ai_models(id) ON DELETE CASCADE,
    enabled                     BOOLEAN NOT NULL DEFAULT true,
    priority                    INTEGER NOT NULL DEFAULT 100,
    alias                       VARCHAR(120) NOT NULL DEFAULT '',
    required_capabilities_json  TEXT NOT NULL DEFAULT '[]',
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_instance_model UNIQUE (instance_id, model_id)
);
CREATE INDEX IF NOT EXISTS ix_ai_mcp_instance_models_project_id
    ON public.ai_mcp_instance_models (project_id);
CREATE INDEX IF NOT EXISTS ix_ai_mcp_instance_models_model_id
    ON public.ai_mcp_instance_models (model_id);

-- ── Profiles, tokens and instance links ─────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_model_profiles (
    id                   VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id           VARCHAR(64) NOT NULL DEFAULT 'default',
    provider_key         VARCHAR(40),
    slug                 VARCHAR(80) NOT NULL,
    name                 VARCHAR(120) NOT NULL,
    model_id             VARCHAR(36)
                             REFERENCES public.ai_models(id) ON DELETE CASCADE,
    source_profile_id    VARCHAR(36)
                             REFERENCES public.ai_model_profiles(id) ON DELETE SET NULL,
    credential_id        VARCHAR(36)
                             REFERENCES public.ai_provider_credentials(id) ON DELETE SET NULL,
    credential_rotation  VARCHAR(30) NOT NULL DEFAULT 'round_robin',
    variant              VARCHAR(120) NOT NULL DEFAULT '',
    use_case             VARCHAR(40) NOT NULL DEFAULT 'general',
    context_mode         VARCHAR(20) NOT NULL DEFAULT 'flexible',
    context_window       INTEGER,
    base_url_override    VARCHAR(500) NOT NULL DEFAULT '',
    priority             INTEGER NOT NULL DEFAULT 100,
    enabled              BOOLEAN NOT NULL DEFAULT true,
    config_json          TEXT NOT NULL DEFAULT '{}',
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_profile_project_slug UNIQUE (project_id, slug)
);
CREATE INDEX IF NOT EXISTS ix_ai_model_profiles_provider_key
    ON public.ai_model_profiles (provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_model_profiles_slug
    ON public.ai_model_profiles (slug);
CREATE INDEX IF NOT EXISTS ix_ai_model_profiles_model_id
    ON public.ai_model_profiles (model_id);
CREATE INDEX IF NOT EXISTS ix_ai_model_profiles_source_profile_id
    ON public.ai_model_profiles (source_profile_id);
CREATE INDEX IF NOT EXISTS ix_ai_model_profiles_credential_id
    ON public.ai_model_profiles (credential_id);

CREATE TABLE IF NOT EXISTS public.ai_profile_tokens (
    id            VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id    VARCHAR(64) NOT NULL DEFAULT 'default',
    profile_id    VARCHAR(36) NOT NULL
                      REFERENCES public.ai_model_profiles(id) ON DELETE CASCADE,
    name          VARCHAR(120) NOT NULL DEFAULT '',
    prefix        VARCHAR(24) NOT NULL,
    key_hash      VARCHAR(64) NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_ai_profile_tokens_key_hash
    ON public.ai_profile_tokens (key_hash);
CREATE INDEX IF NOT EXISTS ix_ai_profile_token_profile
    ON public.ai_profile_tokens (project_id, profile_id);
CREATE INDEX IF NOT EXISTS ix_ai_profile_tokens_profile_id
    ON public.ai_profile_tokens (profile_id);

CREATE TABLE IF NOT EXISTS public.ai_instance_profiles (
    id           VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id   VARCHAR(64) NOT NULL DEFAULT 'default',
    instance_id  VARCHAR(36) NOT NULL
                     REFERENCES public.ai_mcp_instances(id) ON DELETE CASCADE,
    profile_id   VARCHAR(36) NOT NULL
                     REFERENCES public.ai_model_profiles(id) ON DELETE CASCADE,
    enabled      BOOLEAN NOT NULL DEFAULT true,
    alias        VARCHAR(120) NOT NULL DEFAULT '',
    priority     INTEGER NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_instance_profile UNIQUE (instance_id, profile_id)
);
CREATE INDEX IF NOT EXISTS ix_ai_instance_profiles_project_id
    ON public.ai_instance_profiles (project_id);
CREATE INDEX IF NOT EXISTS ix_ai_instance_profiles_profile_id
    ON public.ai_instance_profiles (profile_id);

-- ── Universal aliases ────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_universal_aliases (
    id           VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id   VARCHAR(64) NOT NULL DEFAULT 'default',
    alias        VARCHAR(120) NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_universal_alias UNIQUE (project_id, alias)
);
CREATE INDEX IF NOT EXISTS ix_ai_universal_aliases_alias
    ON public.ai_universal_aliases (alias);

CREATE TABLE IF NOT EXISTS public.ai_universal_implementations (
    id                          VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id                  VARCHAR(64) NOT NULL DEFAULT 'default',
    alias_id                    VARCHAR(36) NOT NULL
                                    REFERENCES public.ai_universal_aliases(id) ON DELETE CASCADE,
    model_id                    VARCHAR(36) NOT NULL
                                    REFERENCES public.ai_models(id) ON DELETE CASCADE,
    enabled                     BOOLEAN NOT NULL DEFAULT true,
    priority                    INTEGER NOT NULL DEFAULT 100,
    required_capabilities_json  TEXT NOT NULL DEFAULT '[]',
    note                        TEXT NOT NULL DEFAULT '',
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_alias_implementation UNIQUE (alias_id, model_id)
);
CREATE INDEX IF NOT EXISTS ix_ai_universal_implementations_project_id
    ON public.ai_universal_implementations (project_id);
CREATE INDEX IF NOT EXISTS ix_ai_universal_implementations_model_id
    ON public.ai_universal_implementations (model_id);

-- ── Usage, errors and diagnostics ───────────────────────────────────────────

CREATE TABLE IF NOT EXISTS public.ai_usage_records (
    id               VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id       VARCHAR(64) NOT NULL DEFAULT 'default',
    instance_id      VARCHAR(36),
    provider_key     VARCHAR(40) NOT NULL,
    credential_id    VARCHAR(36),
    model_id         VARCHAR(36),
    requested_model  VARCHAR(120) NOT NULL DEFAULT '',
    operation        VARCHAR(30) NOT NULL,
    capability       VARCHAR(60) NOT NULL DEFAULT '',
    status           VARCHAR(20) NOT NULL DEFAULT 'success',
    latency_ms       INTEGER,
    error_code       VARCHAR(80),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_ai_usage_project_created
    ON public.ai_usage_records (project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_usage_project_model_latency
    ON public.ai_usage_records (project_id, model_id, latency_ms);
CREATE INDEX IF NOT EXISTS ix_ai_usage_records_instance_id
    ON public.ai_usage_records (instance_id);
CREATE INDEX IF NOT EXISTS ix_ai_usage_records_provider_key
    ON public.ai_usage_records (provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_usage_records_status
    ON public.ai_usage_records (status);
CREATE INDEX IF NOT EXISTS ix_ai_usage_records_created_at
    ON public.ai_usage_records (created_at);

CREATE TABLE IF NOT EXISTS public.ai_error_logs (
    id            VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id    VARCHAR(64) NOT NULL DEFAULT 'default',
    instance_id   VARCHAR(36),
    provider_key  VARCHAR(40) NOT NULL DEFAULT '',
    credential_id VARCHAR(36),
    model_id      VARCHAR(36),
    stage         VARCHAR(30) NOT NULL DEFAULT 'execution',
    code          VARCHAR(80) NOT NULL DEFAULT 'unknown',
    message       TEXT NOT NULL DEFAULT '',
    status_code   INTEGER,
    occurrences   INTEGER NOT NULL DEFAULT 1,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_ai_error_project_created
    ON public.ai_error_logs (project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_error_logs_instance_id
    ON public.ai_error_logs (instance_id);
CREATE INDEX IF NOT EXISTS ix_ai_error_logs_provider_key
    ON public.ai_error_logs (provider_key);
CREATE INDEX IF NOT EXISTS ix_ai_error_logs_created_at
    ON public.ai_error_logs (created_at);

CREATE TABLE IF NOT EXISTS public.ai_thought_signatures (
    call_id       VARCHAR(128) PRIMARY KEY,
    signature     TEXT NOT NULL,
    provider_key  VARCHAR(40) NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_ai_thought_signatures_created_at
    ON public.ai_thought_signatures (created_at);

-- ── Gateway affinity, context checkpoints and ACR history ───────────────────

CREATE TABLE IF NOT EXISTS public.ai_gateway_affinities (
    id             VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id     VARCHAR(64) NOT NULL DEFAULT 'default',
    session_key    VARCHAR(128) NOT NULL,
    provider_key   VARCHAR(40) NOT NULL DEFAULT '',
    model_id       VARCHAR(36) NOT NULL DEFAULT '',
    credential_id  VARCHAR(36) NOT NULL DEFAULT '',
    expires_at     TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_gateway_affinity_project_session UNIQUE (project_id, session_key)
);
CREATE INDEX IF NOT EXISTS ix_ai_gateway_affinities_session_key
    ON public.ai_gateway_affinities (session_key);
CREATE INDEX IF NOT EXISTS ix_ai_gateway_affinities_model_id
    ON public.ai_gateway_affinities (model_id);
CREATE INDEX IF NOT EXISTS ix_ai_gateway_affinities_credential_id
    ON public.ai_gateway_affinities (credential_id);
CREATE INDEX IF NOT EXISTS ix_ai_gateway_affinities_expires_at
    ON public.ai_gateway_affinities (expires_at);
CREATE INDEX IF NOT EXISTS ix_ai_gateway_affinities_created_at
    ON public.ai_gateway_affinities (created_at);

CREATE TABLE IF NOT EXISTS public.ai_context_checkpoints (
    id              VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    conv_key        VARCHAR(64) NOT NULL,
    model_id        VARCHAR(36) NOT NULL,
    provider_key    VARCHAR(40) NOT NULL DEFAULT '',
    tokens_before   INTEGER NOT NULL DEFAULT 0,
    tokens_after    INTEGER NOT NULL DEFAULT 0,
    summary_digest  TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_context_checkpoint_conv_model UNIQUE (conv_key, model_id)
);
CREATE INDEX IF NOT EXISTS ix_ai_context_checkpoints_model_id
    ON public.ai_context_checkpoints (model_id);
CREATE INDEX IF NOT EXISTS ix_ai_context_checkpoints_created_at
    ON public.ai_context_checkpoints (created_at);

CREATE TABLE IF NOT EXISTS public.ai_prompt_history (
    id              VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    conversation_id VARCHAR(128) NOT NULL,
    turn_id         VARCHAR(128),
    prompt_text     TEXT NOT NULL,
    sanitized_text  TEXT NOT NULL DEFAULT '',
    prompt_index    INTEGER NOT NULL DEFAULT 0,
    prompt_hash     VARCHAR(64) NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_ai_prompt_history_project_created
    ON public.ai_prompt_history (project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_prompt_history_conversation
    ON public.ai_prompt_history (conversation_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_prompt_history_turn_id
    ON public.ai_prompt_history (turn_id);
CREATE INDEX IF NOT EXISTS ix_ai_prompt_history_prompt_hash
    ON public.ai_prompt_history (prompt_hash);
CREATE INDEX IF NOT EXISTS ix_ai_prompt_history_created_at
    ON public.ai_prompt_history (created_at);

CREATE TABLE IF NOT EXISTS public.ai_activity_history (
    id              VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id      VARCHAR(64) NOT NULL DEFAULT 'default',
    conversation_id VARCHAR(128) NOT NULL,
    turn_id         VARCHAR(128),
    activity_type   VARCHAR(30) NOT NULL,
    activity_name   VARCHAR(80) NOT NULL,
    detail          TEXT NOT NULL DEFAULT '',
    metadata_json   TEXT NOT NULL DEFAULT '{}',
    outcome         VARCHAR(20) NOT NULL DEFAULT 'unknown',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_ai_activity_project_created
    ON public.ai_activity_history (project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_activity_conversation
    ON public.ai_activity_history (conversation_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_activity_type_created
    ON public.ai_activity_history (activity_type, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_activity_history_activity_name
    ON public.ai_activity_history (activity_name);
CREATE INDEX IF NOT EXISTS ix_ai_activity_history_turn_id
    ON public.ai_activity_history (turn_id);
CREATE INDEX IF NOT EXISTS ix_ai_activity_history_created_at
    ON public.ai_activity_history (created_at);

CREATE TABLE IF NOT EXISTS public.ai_credential_vault (
    id                VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    project_id        VARCHAR(64) NOT NULL DEFAULT 'default',
    scope             VARCHAR(20) NOT NULL DEFAULT 'session',
    scope_id          VARCHAR(128) NOT NULL,
    secret_name       VARCHAR(120) NOT NULL,
    secret_encrypted  TEXT NOT NULL,
    state             VARCHAR(20) NOT NULL DEFAULT 'saved',
    owner_type        VARCHAR(30) NOT NULL DEFAULT 'user',
    owner_id          VARCHAR(128) NOT NULL,
    expires_at        TIMESTAMPTZ,
    last_used_at      TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_ai_credential_vault_project_scope
        UNIQUE (project_id, scope, scope_id, secret_name)
);
CREATE INDEX IF NOT EXISTS ix_ai_credential_vault_owner
    ON public.ai_credential_vault (owner_type, owner_id);
CREATE INDEX IF NOT EXISTS ix_ai_credential_vault_scope_id
    ON public.ai_credential_vault (scope_id);
CREATE INDEX IF NOT EXISTS ix_ai_credential_vault_owner_id
    ON public.ai_credential_vault (owner_id);
CREATE INDEX IF NOT EXISTS ix_ai_credential_vault_state
    ON public.ai_credential_vault (state);
CREATE INDEX IF NOT EXISTS ix_ai_credential_vault_expires_at
    ON public.ai_credential_vault (expires_at);
CREATE INDEX IF NOT EXISTS ix_ai_credential_vault_created_at
    ON public.ai_credential_vault (created_at);
