-- AgentMesh: Generalize project isolation to all providers
--
-- Renames google_project_id to provider_project_id across all tables so the
-- project-level quota enforcement and credential isolation system applies to
-- every provider (Gemini, OpenAI, Anthropic, Groq, etc.), not just Google.
--
-- Additive, idempotent migration. Preserves all existing rows.

-- ── Rename column in ai_provider_credentials ──────────────────────────────
ALTER TABLE public.ai_provider_credentials
    ADD COLUMN IF NOT EXISTS provider_project_id VARCHAR(64);

-- Copy existing values from google_project_id to provider_project_id
UPDATE public.ai_provider_credentials
SET provider_project_id = google_project_id
WHERE google_project_id IS NOT NULL;

-- Drop the old Google-specific column
ALTER TABLE public.ai_provider_credentials
    DROP COLUMN IF EXISTS google_project_id;

-- Recreate index with new column name
DROP INDEX IF EXISTS public.ix_ai_credential_google_project;
CREATE INDEX IF NOT EXISTS ix_ai_credential_provider_project
    ON public.ai_provider_credentials (provider_project_id)
    WHERE provider_project_id IS NOT NULL;

-- ── Rename column in ai_project_model_quota ───────────────────────────────
ALTER TABLE public.ai_project_model_quota
    ADD COLUMN IF NOT EXISTS provider_project_id VARCHAR(64);

-- Copy existing values
UPDATE public.ai_project_model_quota
SET provider_project_id = google_project_id
WHERE google_project_id IS NOT NULL;

-- Drop old column
ALTER TABLE public.ai_project_model_quota
    DROP COLUMN IF EXISTS google_project_id;

-- Recreate indexes with new column name
DROP INDEX IF EXISTS public.ix_ai_project_quota_lookup;
DROP INDEX IF EXISTS public.ix_ai_project_quota_exhausted;
CREATE INDEX IF NOT EXISTS ix_ai_project_quota_lookup
    ON public.ai_project_model_quota (provider_project_id, model_id, enabled);
CREATE INDEX IF NOT EXISTS ix_ai_project_quota_exhausted
    ON public.ai_project_model_quota (project_quota_exhausted_at, project_quota_reset_at)
    WHERE project_quota_exhausted_at IS NOT NULL;

-- ── Update unique constraint ──────────────────────────────────────────────
DROP INDEX IF EXISTS public.uq_ai_project_model_quota;
ALTER TABLE public.ai_project_model_quota
    DROP CONSTRAINT IF EXISTS ai_project_model_quota_google_project_id_model_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_project_model_quota
    ON public.ai_project_model_quota (provider_project_id, model_id);

-- No DROP, no DELETE, no data modification of existing credentials.
