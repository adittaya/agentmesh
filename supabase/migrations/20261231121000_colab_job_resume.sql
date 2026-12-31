-- AgentMesh: resumable async Colab jobs.
--
-- Google Colab runs calls to one session one at a time, and a long execute_code
-- call can be cut off while the code keeps running in the session. The worker
-- repeats the identical call (same session + executionId) to reattach.
--
-- The claim function now skips jobs whose session is already active in the
-- same worker invocation, so parallel slots do not queue on one session.

DROP FUNCTION IF EXISTS public.agentmesh_claim_colab_job(text);

CREATE OR REPLACE FUNCTION public.agentmesh_claim_colab_job(
    p_status text DEFAULT 'pending',
    p_exclude_sessions text[] DEFAULT '{}'::text[]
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
           AND NOT (
             COALESCE(arguments->>'session', '') <> ''
             AND (arguments->>'session') = ANY(COALESCE(p_exclude_sessions, '{}'::text[]))
           )
         ORDER BY created_at
         LIMIT 1
         FOR UPDATE SKIP LOCKED
     )
     RETURNING j.*;
$$;

REVOKE ALL ON FUNCTION public.agentmesh_claim_colab_job(text, text[]) FROM PUBLIC;
