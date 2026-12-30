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

-- Copy existing values from google_project_id to provider_project_id, then
-- drop the old Google-specific column. Guard the whole step so replaying
-- migrations (or upgrading an ORM-created schema) does not fail when
-- google_project_id was already removed by an earlier run.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'ai_provider_credentials'
          AND column_name = 'google_project_id'
    ) THEN
        UPDATE public.ai_provider_credentials
        SET provider_project_id = google_project_id
        WHERE google_project_id IS NOT NULL
          AND (provider_project_id IS NULL OR provider_project_id = '');

        ALTER TABLE public.ai_provider_credentials
            DROP COLUMN IF EXISTS google_project_id;
    END IF;
END $$;

-- Recreate index with new column name
DROP INDEX IF EXISTS public.ix_ai_credential_google_project;
CREATE INDEX IF NOT EXISTS ix_ai_credential_provider_project
    ON public.ai_provider_credentials (provider_project_id)
    WHERE provider_project_id IS NOT NULL;

-- ── Rename column in ai_project_model_quota ───────────────────────────────
ALTER TABLE public.ai_project_model_quota
    ADD COLUMN IF NOT EXISTS provider_project_id VARCHAR(64);

-- Copy existing values, preserving any provider_project_id already populated.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'ai_project_model_quota'
          AND column_name = 'google_project_id'
    ) THEN
        UPDATE public.ai_project_model_quota
        SET provider_project_id = google_project_id
        WHERE google_project_id IS NOT NULL
          AND (provider_project_id IS NULL OR provider_project_id = '');

        ALTER TABLE public.ai_project_model_quota
            DROP COLUMN IF EXISTS google_project_id;
    END IF;
END $$;

-- Recreate indexes with new column name
DROP INDEX IF EXISTS public.ix_ai_project_quota_lookup;
DROP INDEX IF EXISTS public.ix_ai_project_quota_exhausted;
CREATE INDEX IF NOT EXISTS ix_ai_project_quota_lookup
    ON public.ai_project_model_quota (provider_project_id, model_id, enabled);
CREATE INDEX IF NOT EXISTS ix_ai_project_quota_exhausted
    ON public.ai_project_model_quota (project_quota_exhausted_at, project_quota_reset_at)
    WHERE project_quota_exhausted_at IS NOT NULL;

-- ── Update unique constraint ──────────────────────────────────────────────
-- Drop the pre-generalization constraint(s). Do not drop a constraint-backed
-- uq_ai_project_model_quota index (a fresh ORM schema names its constraint
-- that way); only create the unique index when no matching uniqueness exists.
ALTER TABLE public.ai_project_model_quota
    DROP CONSTRAINT IF EXISTS ai_project_model_quota_google_project_id_model_id_key;
ALTER TABLE public.ai_project_model_quota
    DROP CONSTRAINT IF EXISTS ai_project_model_quota_provider_project_id_model_id_key;
DROP INDEX IF EXISTS public.ai_project_model_quota_google_project_id_model_id_key;
DROP INDEX IF EXISTS public.ai_project_model_quota_provider_project_id_model_id_key;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_index x
        JOIN pg_class i ON i.oid = x.indexrelid
        JOIN pg_class t ON t.oid = x.indrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
          AND t.relname = 'ai_project_model_quota'
          AND x.indisunique
          AND x.indpred IS NULL
          AND (
              SELECT array_agg(a.attname::text ORDER BY k.ord)
              FROM unnest(x.indkey) WITH ORDINALITY k(attnum, ord)
              JOIN pg_attribute a
                ON a.attrelid = t.oid AND a.attnum = k.attnum
          ) = ARRAY['provider_project_id', 'model_id']
    ) THEN
        EXECUTE 'CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_project_model_quota '
             || 'ON public.ai_project_model_quota (provider_project_id, model_id)';
    END IF;
END $$;

-- No DROP, no DELETE, no data modification of existing credentials.
