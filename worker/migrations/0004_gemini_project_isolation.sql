-- AgentMesh: Google Gemini Project Isolation (D1)
-- Additive migration: adds google_project_id to ai_provider_credentials.

ALTER TABLE ai_provider_credentials ADD COLUMN google_project_id VARCHAR(64);

CREATE INDEX IF NOT EXISTS ix_ai_credential_google_project
    ON ai_provider_credentials (google_project_id)
    WHERE google_project_id IS NOT NULL;
