-- Owner tracking: profiles "own" the credentials they explicitly select.
-- This enables clean cascade delete: when the owning profile is deleted,
-- the credential is also deleted, while shared/duplicate profiles can be
-- removed without affecting the credential.

-- Add owner_profile_id column (nullable: credentials without an owner can be
-- used by any profile in "automatic" mode)
ALTER TABLE ai_provider_credentials ADD COLUMN IF NOT EXISTS owner_profile_id VARCHAR(36);

-- Create index for fast owner lookup during deletes
CREATE INDEX IF NOT EXISTS ix_ai_credential_owner
    ON ai_provider_credentials (owner_profile_id);

-- Backfill: set owner for credentials that already have an associated profile
-- This is a best-effort fill; existing profiles using these credentials will
-- now correctly be treated as "duplicates" if a new profile is created.
UPDATE ai_provider_credentials SET owner_profile_id = 
    (SELECT p.id FROM ai_model_profiles p WHERE p.credential_id = ai_provider_credentials.id
     AND p.credential_id IS NOT NULL LIMIT 1)
WHERE owner_profile_id IS NULL
AND credential_id IS NOT NULL;