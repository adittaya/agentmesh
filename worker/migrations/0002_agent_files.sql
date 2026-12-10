-- AgentMesh D1 schema: artifact metadata (`agent_files`).
--
-- The live edge worker (`cloudflare/pages/_worker.js`) already creates a
-- reduced `agent_files` table lazily with `CREATE TABLE IF NOT EXISTS`:
--
--   token, project_id, original_name, stored_name, content_type,
--   size_bytes, sha256, expires_at, created_at
--
-- This migration keeps that exact base shape so the edge keeps working, then
-- adds the columns it does not currently use. That makes the file safe for:
--
--   * a fresh D1 database (base table is created, then extended), and
--   * an existing database where the edge created the base table already
--     (`CREATE TABLE IF NOT EXISTS` is a no-op, the ALTERs add the extras).
--
-- Wrangler only runs each migration once, so the non-idempotent ALTER
-- statements are safe. Do not re-run this file manually.

CREATE TABLE IF NOT EXISTS agent_files (
    token         TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL DEFAULT 'default',
    original_name TEXT NOT NULL,
    stored_name   TEXT NOT NULL,
    content_type  TEXT NOT NULL,
    size_bytes    INTEGER NOT NULL DEFAULT 0,
    sha256        TEXT NOT NULL DEFAULT '',
    expires_at    TEXT,
    created_at    TEXT NOT NULL
);

-- Extras that the Postgres model carries and the edge does not require yet.
ALTER TABLE agent_files ADD COLUMN id TEXT;
ALTER TABLE agent_files ADD COLUMN download_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE agent_files ADD COLUMN last_downloaded_at TEXT;

CREATE INDEX IF NOT EXISTS ix_agent_files_project_expires
    ON agent_files (project_id, expires_at);
CREATE INDEX IF NOT EXISTS ix_agent_files_expires_at
    ON agent_files (expires_at);
CREATE INDEX IF NOT EXISTS ix_agent_files_created_at
    ON agent_files (created_at);
