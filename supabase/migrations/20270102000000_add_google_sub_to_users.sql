-- Add google_sub column to agentmesh_users table
-- Supports Google OAuth login using deployment-wide shared client credentials.
-- The column stores Google's stable subject identifier for account matching.

ALTER TABLE public.agentmesh_users
    ADD COLUMN IF NOT EXISTS google_sub VARCHAR(255);

CREATE INDEX IF NOT EXISTS ix_agentmesh_users_google_sub
    ON public.agentmesh_users (google_sub);
