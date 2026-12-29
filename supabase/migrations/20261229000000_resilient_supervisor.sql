-- AgentMesh: Resilient Supervisor Fallback — Request Ledger & Recovery Records
-- Additive, idempotent migration for Supabase / Postgres (free-tier friendly).
--
-- Responsibilities:
--   - Long-term completed/failed/unknown request records
--   - Usage history, latency (TTFT / total), supervisor backend telemetry
--   - Audit logs & recovery attempts
--   - Never used for per-token writes or millisecond-level locking (that lives
--     in SQLite-backed Cloudflare Durable Objects).

CREATE TABLE IF NOT EXISTS public.ai_supervisor_requests (
    request_id VARCHAR(128) PRIMARY KEY,
    project_id VARCHAR(64) NOT NULL DEFAULT 'default',
    idempotency_key VARCHAR(255),
    supervisor_backend VARCHAR(32) NOT NULL DEFAULT 'durable_object',
    execution_mode VARCHAR(24) NOT NULL DEFAULT 'live_stream',
    protocol VARCHAR(32) NOT NULL DEFAULT 'openai_chat',
    requested_model VARCHAR(255) NOT NULL DEFAULT '',
    served_model VARCHAR(255),
    provider_key VARCHAR(40) NOT NULL DEFAULT '',
    credential_ref VARCHAR(32),
    -- Separate lifecycle statuses (never conflated):
    provider_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    persistence_status VARCHAR(32) NOT NULL DEFAULT 'none',
    delivery_status VARCHAR(32) NOT NULL DEFAULT 'pending',
    -- Ownership / fencing snapshot:
    owner_worker_id VARCHAR(128),
    fencing_token BIGINT NOT NULL DEFAULT 0,
    lease_expires_at TIMESTAMPTZ,
    -- Result / durability reference:
    result_text TEXT,
    result_json TEXT,
    result_ref VARCHAR(255),
    finish_reason VARCHAR(64),
    last_seq INTEGER NOT NULL DEFAULT 0,
    -- Usage & latency:
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    ttft_ms INTEGER,
    total_ms INTEGER,
    -- Failure & recovery telemetry:
    disconnect_reason VARCHAR(128),
    error_code VARCHAR(64),
    error_message TEXT,
    recovery_attempts INTEGER NOT NULL DEFAULT 0,
    duplicate_prevented BOOLEAN NOT NULL DEFAULT FALSE,
    worker_cpu_ms DOUBLE PRECISION,
    kv_error_count INTEGER NOT NULL DEFAULT 0,
    do_error_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    provider_completed_at TIMESTAMPTZ,
    persisted_at TIMESTAMPTZ,
    delivered_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_supervisor_requests_idem
    ON public.ai_supervisor_requests (project_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_ai_supervisor_requests_status
    ON public.ai_supervisor_requests (provider_status, persistence_status, updated_at DESC);

CREATE TABLE IF NOT EXISTS public.ai_supervisor_events (
    id VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid()::text,
    request_id VARCHAR(128) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    supervisor_backend VARCHAR(32),
    fencing_token BIGINT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_ai_supervisor_events_req
    ON public.ai_supervisor_events (request_id, created_at DESC);
