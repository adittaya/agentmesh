-- Phase 4: Worker-native auth sessions (D1).
--
-- Sessions are opaque random tokens stored only as SHA-256 hashes. A single
-- session can carry one pending Google OAuth state so the callback can verify
-- it without a second cookie. Provider credentials and OAuth client secrets
-- are encrypted by the edge with AUTH_SECRET (AES-256-GCM, `v1:` prefix).

CREATE TABLE IF NOT EXISTS edge_sessions (
    id              TEXT PRIMARY KEY,           -- sha256 hex of the cookie token
    user_id         TEXT NOT NULL,
    project_id      TEXT NOT NULL DEFAULT 'default',
    oauth_state     TEXT,
    oauth_project   TEXT,
    oauth_intent    TEXT,
    oauth_state_at  TEXT,
    user_agent      TEXT,
    created_at      TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    expires_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_edge_sessions_user ON edge_sessions (user_id);
CREATE INDEX IF NOT EXISTS ix_edge_sessions_expires ON edge_sessions (expires_at);
