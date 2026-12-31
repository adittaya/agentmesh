-- AgentMesh: durable asynchronous Colab jobs (Cloudflare Workers + Supabase)
--
-- Long-running Colab MCP tool calls (for example colab_execute_code with a
-- long timeout) can be submitted as background jobs. The Cloudflare Dashboard
-- Worker stores the job here, returns a job id immediately, and a scheduled
-- Cloudflare Worker claims and runs pending jobs. Clients poll the job status.
--
-- Additive and idempotent. Access is service_role only (RLS enabled; no anon
-- or authenticated policies).

CREATE TABLE IF NOT EXISTS public.colab_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id text NOT NULL DEFAULT 'default',
    tool_name text NOT NULL,
    arguments jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'completed', 'failed', 'cancelled')),
    progress integer NOT NULL DEFAULT 0,
    progress_message text,
    result jsonb,
    error text,
    error_code text,
    attempts integer NOT NULL DEFAULT 0,
    claimed_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_colab_jobs_status_created
    ON public.colab_jobs (status, created_at);
CREATE INDEX IF NOT EXISTS idx_colab_jobs_project_created
    ON public.colab_jobs (project_id, created_at DESC);

ALTER TABLE public.colab_jobs ENABLE ROW LEVEL SECURITY;

-- Atomically claim the oldest pending job. Returns zero rows when the queue
-- is empty. SECURITY DEFINER so the worker only needs REST execute access
-- through the service role.
CREATE OR REPLACE FUNCTION public.agentmesh_claim_colab_job(
    p_status text DEFAULT 'pending'
)
RETURNS SETOF public.colab_jobs
LANGUAGE sql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
    UPDATE public.colab_jobs j
       SET status = 'running',
           attempts = j.attempts + 1,
           claimed_at = now(),
           started_at = now(),
           updated_at = now()
     WHERE j.id = (
        SELECT id
          FROM public.colab_jobs
         WHERE status = p_status
         ORDER BY created_at
         LIMIT 1
         FOR UPDATE SKIP LOCKED
     )
     RETURNING j.*;
$$;

REVOKE ALL ON FUNCTION public.agentmesh_claim_colab_job(text) FROM PUBLIC;

-- Fail jobs stuck in "running" past the lease (for example a stopped Worker
-- invocation). Called by the Cloudflare cron runner and safe to call anytime.
CREATE OR REPLACE FUNCTION public.agentmesh_reap_stale_colab_jobs(
    p_lease_seconds integer DEFAULT 900
)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_count integer := 0;
    v_lease integer := GREATEST(COALESCE(p_lease_seconds, 900), 60);
BEGIN
    UPDATE public.colab_jobs
       SET status = 'failed',
           error = 'Job timed out or the worker stopped before finishing.',
           error_code = 'job_timeout',
           finished_at = now(),
           updated_at = now()
     WHERE status = 'running'
       AND claimed_at IS NOT NULL
       AND claimed_at < now() - make_interval(secs => v_lease);
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END;
$$;

REVOKE ALL ON FUNCTION public.agentmesh_reap_stale_colab_jobs(integer) FROM PUBLIC;
