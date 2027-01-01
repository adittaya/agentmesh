-- Add provider column to api_keys table
-- The API Key model has a provider field (nullable String(40)) that was added
-- after this table was originally created. This migration adds the column
-- so that SQLAlchemy queries including provider don't fail on PostgreSQL.

ALTER TABLE public.api_keys
    ADD COLUMN IF NOT EXISTS provider VARCHAR(40);
