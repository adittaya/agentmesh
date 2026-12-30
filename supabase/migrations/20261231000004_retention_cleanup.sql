-- AgentMesh: bounded retention cleanup for append-only telemetry tables
--
-- Additive + idempotent migration for Supabase/Postgres. Creates a single
-- database-owned cleanup function so scheduled jobs (pg_cron, Supabase
-- scheduler, or scripts/cleanup_database.py) use the same retention rules.
--
-- Rows are deleted in bounded batches per table to avoid long locks and WAL
-- spikes on free-tier databases. A run stops after p_max_batches per table;
-- call it again if a backlog remains.
--
-- Defaults (all caller-overridable):
--   ai_usage_records          90 days
--   ai_error_logs             30 days
--   ai_generations            30 days
--   ai_routing_events         14 days
--   ai_supervisor_events      30 days
--   ai_supervisor_requests    30 days
--   ai_prompt_history         90 days
--   ai_activity_history       30 days
--   ai_gateway_affinities     expired + 24 hour grace
--
-- The function is SECURITY INVOKER and is not executable by PUBLIC/anon/
-- authenticated; only the database owner (and Supabase service_role when the
-- role exists) can invoke it.

CREATE OR REPLACE FUNCTION public.agentmesh_cleanup_history(
    p_usage_days integer DEFAULT 90,
    p_error_days integer DEFAULT 30,
    p_generation_days integer DEFAULT 30,
    p_routing_days integer DEFAULT 14,
    p_supervisor_days integer DEFAULT 30,
    p_prompt_days integer DEFAULT 90,
    p_activity_days integer DEFAULT 30,
    p_affinity_grace_hours integer DEFAULT 24,
    p_batch_size integer DEFAULT 5000,
    p_max_batches integer DEFAULT 100
)
RETURNS TABLE (target_table text, rows_deleted bigint)
LANGUAGE plpgsql
SECURITY INVOKER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_batch integer := GREATEST(COALESCE(p_batch_size, 5000), 1);
    v_max_batches integer := GREATEST(COALESCE(p_max_batches, 100), 1);
    v_target record;
    v_total bigint;
    v_deleted bigint;
    v_batches integer;
BEGIN
    FOR v_target IN
        SELECT *
        FROM (VALUES
            (
                'ai_usage_records'::text,
                'created_at'::text,
                now() - make_interval(days => GREATEST(COALESCE(p_usage_days, 90), 0))
            ),
            (
                'ai_error_logs',
                'created_at',
                now() - make_interval(days => GREATEST(COALESCE(p_error_days, 30), 0))
            ),
            (
                'ai_generations',
                'created_at',
                now() - make_interval(days => GREATEST(COALESCE(p_generation_days, 30), 0))
            ),
            (
                'ai_routing_events',
                'created_at',
                now() - make_interval(days => GREATEST(COALESCE(p_routing_days, 14), 0))
            ),
            (
                'ai_supervisor_events',
                'created_at',
                now() - make_interval(days => GREATEST(COALESCE(p_supervisor_days, 30), 0))
            ),
            (
                'ai_supervisor_requests',
                'created_at',
                now() - make_interval(days => GREATEST(COALESCE(p_supervisor_days, 30), 0))
            ),
            (
                'ai_prompt_history',
                'created_at',
                now() - make_interval(days => GREATEST(COALESCE(p_prompt_days, 90), 0))
            ),
            (
                'ai_activity_history',
                'created_at',
                now() - make_interval(days => GREATEST(COALESCE(p_activity_days, 30), 0))
            ),
            (
                'ai_gateway_affinities',
                'expires_at',
                now() - make_interval(
                    hours => GREATEST(COALESCE(p_affinity_grace_hours, 24), 0)
                )
            )
        ) AS targets(tbl, ts_col, cutoff)
    LOOP
        v_total := 0;
        v_batches := 0;
        LOOP
            EXECUTE format(
                'DELETE FROM public.%I '
                'WHERE ctid IN ('
                '    SELECT ctid FROM public.%I WHERE %I < $1 LIMIT %s'
                ')',
                v_target.tbl,
                v_target.tbl,
                v_target.ts_col,
                v_batch
            )
            USING v_target.cutoff;
            GET DIAGNOSTICS v_deleted = ROW_COUNT;
            EXIT WHEN v_deleted = 0;
            v_total := v_total + v_deleted;
            v_batches := v_batches + 1;
            EXIT WHEN v_batches >= v_max_batches;
        END LOOP;
        RETURN QUERY SELECT v_target.tbl::text, v_total;
    END LOOP;
END;
$$;

REVOKE ALL ON FUNCTION public.agentmesh_cleanup_history(
    integer, integer, integer, integer, integer,
    integer, integer, integer, integer, integer
) FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        GRANT EXECUTE ON FUNCTION public.agentmesh_cleanup_history(
            integer, integer, integer, integer, integer,
            integer, integer, integer, integer, integer
        ) TO service_role;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE ALL ON FUNCTION public.agentmesh_cleanup_history('
             || 'integer, integer, integer, integer, integer, '
             || 'integer, integer, integer, integer, integer) FROM anon';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        EXECUTE 'REVOKE ALL ON FUNCTION public.agentmesh_cleanup_history('
             || 'integer, integer, integer, integer, integer, '
             || 'integer, integer, integer, integer, integer) FROM authenticated';
    END IF;
END $$;

-- Example schedule (Supabase pg_cron; optional, run outside a transaction):
--   SELECT cron.schedule(
--       'agentmesh-retention-daily',
--       '15 3 * * *',
--       $$SELECT * FROM public.agentmesh_cleanup_history();$$
--   );
--
-- Manual preview/run:
--   SELECT * FROM public.agentmesh_cleanup_history();
--   -- or: python3 scripts/cleanup_database.py [--apply]
