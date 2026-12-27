-- AgentMesh: Intelligent API Key Rotation, TPM Tracking & Quota Management
-- Additive, idempotent migration for Supabase / Postgres.
-- Safe to run multiple times; preserves all existing rows and configurations.

ALTER TABLE public.ai_credential_model_quotas
    ADD COLUMN IF NOT EXISTS tpm_limit INTEGER,
    ADD COLUMN IF NOT EXISTS concurrency_limit INTEGER,
    ADD COLUMN IF NOT EXISTS quota_mode VARCHAR(20) NOT NULL DEFAULT 'manual',
    ADD COLUMN IF NOT EXISTS quota_scope VARCHAR(20) NOT NULL DEFAULT 'key',
    ADD COLUMN IF NOT EXISTS tpm_usage INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS tpm_reserved INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS active_concurrency INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS tpm_window_start TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS adaptive_rpm_limit INTEGER,
    ADD COLUMN IF NOT EXISTS adaptive_tpm_limit INTEGER,
    ADD COLUMN IF NOT EXISTS header_limits_json TEXT NOT NULL DEFAULT '{}';

ALTER TABLE public.ai_provider_credentials
    ADD COLUMN IF NOT EXISTS last_success_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS ix_ai_quota_lookup
    ON public.ai_credential_model_quotas (credential_id, model_id, enabled);

CREATE INDEX IF NOT EXISTS ix_ai_quota_scope
    ON public.ai_credential_model_quotas (project_id, provider_key, model_id, quota_scope);
