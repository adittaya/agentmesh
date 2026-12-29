-- AgentMesh: Generalize project isolation to all providers (D1)
--
-- Renames google_project_id to provider_project_id in ai_provider_credentials.

ALTER TABLE ai_provider_credentials ADD COLUMN provider_project_id VARCHAR(64);

UPDATE ai_provider_credentials
SET provider_project_id = google_project_id
WHERE google_project_id IS NOT NULL;

ALTER TABLE ai_provider_credentials DROP COLUMN google_project_id;

CREATE INDEX IF NOT EXISTS ix_ai_credential_provider_project
    ON ai_provider_credentials (provider_project_id)
    WHERE provider_project_id IS NOT NULL;
