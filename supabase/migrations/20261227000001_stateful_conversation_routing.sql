-- AgentMesh: Stateful Conversation Routing & Intelligent Quota-Aware Load Balancing
-- Additive, idempotent migration for Supabase / Postgres.
-- Safe to run multiple times; preserves all existing rows and configurations.
--
-- New tables (Phase 3-8):
--   ai_conversations           — one end-user conversation (stable client id)
--   ai_conversation_turns      — one logical user task incl. its tool-call cycle
--   ai_generations             — one individual provider generation request
--   ai_tool_execution_ledger   — durable tool-call intent/outcome (no auto-replay)
--   ai_routing_events          — routing/failover/quota decisions (observability)
--
-- All tables are project-scoped, matching the rest of AgentMesh. No API keys or
-- secrets are stored here; credentials are referenced by id only.

CREATE TABLE IF NOT EXISTS public.ai_conversations (
    id VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id VARCHAR(128) NOT NULL,
    project_id VARCHAR(64) NOT NULL DEFAULT 'default',
    requested_model VARCHAR(255) NOT NULL DEFAULT '',
    served_model_id VARCHAR(255),
    provider_key VARCHAR(40) NOT NULL DEFAULT '',
    title VARCHAR(200) NOT NULL DEFAULT '',
    state VARCHAR(20) NOT NULL DEFAULT 'open',
    affinity_credential_id VARCHAR(36),
    affinity_expires_at TIMESTAMPTZ,
    last_turn_id VARCHAR(128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.ai_conversation_turns (
    id VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid(),
    turn_id VARCHAR(128) NOT NULL,
    conversation_id VARCHAR(128) NOT NULL,
    project_id VARCHAR(64) NOT NULL DEFAULT 'default',
    requested_model VARCHAR(255) NOT NULL DEFAULT '',
    served_model_id VARCHAR(255),
    provider_key VARCHAR(40) NOT NULL DEFAULT '',
    affinity_mode VARCHAR(20) NOT NULL DEFAULT 'sticky',
    affinity_credential_id VARCHAR(36),
    state VARCHAR(20) NOT NULL DEFAULT 'pending',
    generation_count INTEGER NOT NULL DEFAULT 0,
    failover_count INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    provider_metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.ai_generations (
    id VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid(),
    generation_id VARCHAR(128) NOT NULL,
    turn_id VARCHAR(128) NOT NULL,
    conversation_id VARCHAR(128) NOT NULL,
    project_id VARCHAR(64) NOT NULL DEFAULT 'default',
    credential_id VARCHAR(36),
    model_id VARCHAR(36),
    requested_model VARCHAR(255) NOT NULL DEFAULT '',
    provider_key VARCHAR(40) NOT NULL DEFAULT '',
    state VARCHAR(30) NOT NULL DEFAULT 'pending',
    operation VARCHAR(30) NOT NULL DEFAULT 'chat',
    provider_request_id VARCHAR(255),
    input_tokens_est INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    delivered_chars INTEGER NOT NULL DEFAULT 0,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    interrupted BOOLEAN NOT NULL DEFAULT FALSE,
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public.ai_tool_execution_ledger (
    id VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid(),
    turn_id VARCHAR(128) NOT NULL,
    generation_id VARCHAR(128),
    conversation_id VARCHAR(128) NOT NULL,
    project_id VARCHAR(64) NOT NULL DEFAULT 'default',
    tool_call_id VARCHAR(128) NOT NULL,
    tool_name VARCHAR(200) NOT NULL DEFAULT '',
    execution_status VARCHAR(20) NOT NULL DEFAULT 'pending',
    result_reference VARCHAR(500),
    idempotency_key VARCHAR(128),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS public.ai_routing_events (
    id VARCHAR(36) PRIMARY KEY DEFAULT gen_random_uuid(),
    turn_id VARCHAR(128),
    conversation_id VARCHAR(128),
    project_id VARCHAR(64) NOT NULL DEFAULT 'default',
    credential_id VARCHAR(36),
    model_id VARCHAR(36),
    event_type VARCHAR(30) NOT NULL,
    category VARCHAR(30) NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Indexes for hot lookup paths.
CREATE INDEX IF NOT EXISTS ix_ai_conversation_project_updated
    ON public.ai_conversations (project_id, updated_at);
CREATE INDEX IF NOT EXISTS ix_ai_conversation_conversation_id
    ON public.ai_conversations (conversation_id);
CREATE INDEX IF NOT EXISTS ix_ai_turn_conversation
    ON public.ai_conversation_turns (conversation_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_turn_project
    ON public.ai_conversation_turns (project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_turn_turn_id
    ON public.ai_conversation_turns (turn_id);
CREATE INDEX IF NOT EXISTS ix_ai_generation_turn
    ON public.ai_generations (turn_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_generation_generation_id
    ON public.ai_generations (generation_id);
CREATE INDEX IF NOT EXISTS ix_ai_generation_credential
    ON public.ai_generations (credential_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_ledger_turn
    ON public.ai_tool_execution_ledger (turn_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_ledger_tool_call
    ON public.ai_tool_execution_ledger (tool_call_id);
CREATE INDEX IF NOT EXISTS ix_ai_ledger_idempotency
    ON public.ai_tool_execution_ledger (idempotency_key);
CREATE INDEX IF NOT EXISTS ix_ai_routing_event_project_created
    ON public.ai_routing_events (project_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ai_routing_event_turn
    ON public.ai_routing_events (turn_id, created_at);

-- Unique constraints.
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_conversation_project_conversation_id
    ON public.ai_conversations (project_id, conversation_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_turn_project_turn_id
    ON public.ai_conversation_turns (project_id, turn_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_generation_project_generation_id
    ON public.ai_generations (project_id, generation_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_ledger_turn_tool_call
    ON public.ai_tool_execution_ledger (turn_id, tool_call_id);
