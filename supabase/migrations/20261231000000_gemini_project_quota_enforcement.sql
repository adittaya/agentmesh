-- AgentMesh: Centralized Google Gemini Project-Level Quota Enforcement
--
-- Additive, idempotent migration. Preserves all existing rows and
-- configurations. No credentials or quota rows are deleted or modified.
--
-- New table: ai_project_model_quota
--   Tracks RPM/RPD/TPM quota state per (Google AI Studio project, model)
--   so that all credentials from the same Google project share one budget.
--   This is the single source of truth for project-level quota exhaustion.
--   Both the Python backend and Cloudflare Workers consult it before
--   dispatching any upstream request.
--
-- Columns mirror ai_credential_model_quotas but are keyed by
-- (google_project_id, model_id) instead of (credential_id, model_id).
-- project_quota_exhausted_at / project_quota_reset_at persist the
-- exhaustion window so all Worker instances agree on when the project
-- becomes eligible again.

CREATE TABLE IF NOT EXISTS public.ai_project_model_quota (
    id                         VARCHAR(36) PRIMARY KEY,
    project_id                 VARCHAR(64) NOT NULL DEFAULT 'default',
    google_project_id          VARCHAR(64) NOT NULL,
    provider_key               VARCHAR(40) NOT NULL DEFAULT 'gemini',
    model_id                   VARCHAR(36) NOT NULL,
    -- Project-level limits (NULL = unknown / not configured).
    project_rpm_limit          INTEGER,
    project_rpd_limit          INTEGER,
    project_tpm_limit          INTEGER,
    -- Live usage within current windows.
    project_rpm_usage          INTEGER NOT NULL DEFAULT 0,
    project_rpd_usage          INTEGER NOT NULL DEFAULT 0,
    project_tpm_usage          INTEGER NOT NULL DEFAULT 0,
    project_tpm_reserved       INTEGER NOT NULL DEFAULT 0,
    -- Window anchors (fixed 60s for RPM/TPM, rolling 24h for RPD).
    project_rpm_window_start   TIMESTAMPTZ,
    project_rpd_window_start   TIMESTAMPTZ,
    project_tpm_window_start   TIMESTAMPTZ,
    -- Exhaustion tracking: when the project hit a limit and when it resets.
    project_quota_exhausted_at TIMESTAMPTZ,
    project_quota_reset_at     TIMESTAMPTZ,
    enabled                    BOOLEAN NOT NULL DEFAULT true,
    advisory                   BOOLEAN NOT NULL DEFAULT false,
    created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE(google_project_id, model_id)
);

CREATE INDEX IF NOT EXISTS ix_ai_project_quota_lookup
    ON public.ai_project_model_quota (google_project_id, model_id, enabled);
CREATE INDEX IF NOT EXISTS ix_ai_project_quota_exhausted
    ON public.ai_project_model_quota (project_quota_exhausted_at, project_quota_reset_at)
    WHERE project_quota_exhausted_at IS NOT NULL;

-- No DROP, no DELETE, no data modification of existing tables.
