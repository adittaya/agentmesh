-- AgentMesh: Google Gemini Project Isolation
--
-- Additive, idempotent migration. Preserves all existing rows and
-- configurations. No credentials are deleted or restricted.
--
-- Adds google_project_id to ai_provider_credentials so each API key can be
-- attributed to the Google AI Studio project it belongs to. Existing keys
-- without this value continue to work (backward compatible) but are treated
-- as "unspecified Google project" and are not matched by active-project
-- filtering; they remain usable only when no active project is set.

ALTER TABLE public.ai_provider_credentials
    ADD COLUMN IF NOT EXISTS google_project_id VARCHAR(64);

CREATE INDEX IF NOT EXISTS ix_ai_credential_google_project
    ON public.ai_provider_credentials (google_project_id)
    WHERE google_project_id IS NOT NULL;

-- Store the active Google project per profile in config_json (backward
-- compatible: no schema change needed for ai_model_profiles). Profile
-- config_json may contain {"active_google_project_id": "..."}.

-- No DROP, no DELETE, no data modification.
