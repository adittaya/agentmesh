-- AgentMesh: targeted performance indexes for Worker query paths
--
-- Additive, idempotent migration. Safe to run multiple times.
-- Model-backed indexes are owned by:
--   * 20261121000000_ai_core_schema.sql (base AI tables)
--   * 20261227000001_stateful_conversation_routing.sql (conversation tables)
--   * 20261231000003_schema_parity_and_cleanup.sql (model/migration parity)
--
-- This file only adds indexes for tables that are not part of the SQLAlchemy
-- models (supervisor ledger) plus the Dashboard's updated_at ordering.

-- Dashboard system-status / supervisor histories filter by project_id and order
-- by created_at DESC (see cloudflare/workers/dashboard/src/index.js).
CREATE INDEX IF NOT EXISTS ix_ai_supervisor_project_created
    ON public.ai_supervisor_requests (project_id, created_at DESC);

-- Retention cleanup (20261231000004_retention_cleanup.sql) ages out the
-- supervisor ledger by created_at across all projects; these standalone
-- timestamp indexes keep that batched delete index-backed.
CREATE INDEX IF NOT EXISTS ix_ai_supervisor_requests_created_at
    ON public.ai_supervisor_requests (created_at);
CREATE INDEX IF NOT EXISTS ix_ai_supervisor_events_created_at
    ON public.ai_supervisor_events (created_at);

-- Dashboard AI snapshot filters ai_error_logs by project_id and orders by
-- updated_at DESC (errors are coalesced/updated in place); the ascending
-- composite index is scanned backward and stays in model parity.
CREATE INDEX IF NOT EXISTS ix_ai_error_project_updated
    ON public.ai_error_logs (project_id, updated_at);

-- Verification:
-- SELECT tablename, indexname, indexdef
-- FROM pg_indexes
-- WHERE schemaname = 'public'
--   AND tablename IN ('ai_supervisor_requests', 'ai_supervisor_events', 'ai_error_logs')
--   AND indexname IN (
--     'ix_ai_supervisor_project_created',
--     'ix_ai_supervisor_requests_created_at',
--     'ix_ai_supervisor_events_created_at',
--     'ix_ai_error_project_updated'
--   )
-- ORDER BY tablename, indexname;
