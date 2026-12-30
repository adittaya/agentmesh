# Supabase / Postgres migrations

This directory owns the production Postgres schema for AgentMesh (Supabase).
Every schema change must be added as a new ordered file in `migrations/`;
the runtime only runs best-effort `ALTER` compatibility statements for local
SQLite databases (and legacy bootstrapping), never for hosted Postgres.

The canonical schema is the SQLAlchemy metadata in `app/models.py` and
`app/ai/models.py`. The migrations materialise that metadata and keep existing
deployments in parity:

| Migration | Purpose |
| --- | --- |
| `20261120000000_agentmesh_owner_and_connections.sql` | Base owner/project/connection tables and constraints |
| `20261120110000_agentmesh_project_workspaces.sql` | Project-scoped workspace tables and the default project seed |
| `20261121000000_ai_core_schema.sql` | Complete 22-table AI core schema for fresh installs (idempotent) |
| `20261227000000_intelligent_quota_management.sql` | Quota profiles, per-(credential, model) quotas, adaptive settings |
| `20261227000001_stateful_conversation_routing.sql` | Stateful conversations, generations, routing/ledger tables and retention indexes |
| `20261229000000_resilient_supervisor.sql` | Durable-worker supervisor request/event tables (migration-owned, not in ORM models) |
| `20261230000000_gemini_project_isolation.sql` | Provider-project columns and isolation indexes |
| `20261231000000_gemini_project_quota_enforcement.sql` | Project-level quota table and enforcement helpers (replay-safe) |
| `20261231000001_generalize_provider_project.sql` | Generalises provider-project columns across all providers (replay-safe) |
| `20261231000002_add_performance_indexes.sql` | Targeted query and retention indexes |
| `20261231000003_schema_parity_and_cleanup.sql` | Column/index/constraint parity for legacy ORM-created databases; drops obsolete indexes |
| `20261231000004_retention_cleanup.sql` | Bounded `public.agentmesh_cleanup_history(...)` function and grants |

Migrations are additive and replay-safe: fresh installs, legacy databases
originally created by SQLAlchemy `create_all`, and re-runs of the full chain
should all converge to the same schema. `ai_supervisor_events` and
`ai_supervisor_requests` are intentionally migration-owned, and the legacy
hosted-only `render_keepalive` heartbeat table is preserved for external ping
jobs; all three are allowlisted by the parity checker.

## Apply migrations

With the Supabase CLI (linked project):

```bash
supabase db push
```

Or apply the ordered SQL files directly with `psql` (use a transaction per
file; every migration is idempotent):

```bash
for f in supabase/migrations/*.sql; do
  psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f "$f"
done
```

Never edit an already-applied migration in production; add a new ordered file
and update the SQLAlchemy models in the same change.

## Verify schema parity

Compare a live database against the ORM models and migration-owned tables:

```bash
DATABASE_URL=postgresql://... python3 scripts/verify_schema_parity.py
# or
make db-parity
```

The check verifies tables, columns, column types and nullability, model
indexes (name, columns, uniqueness, partial predicate), and UNIQUE constraints.
It fails on missing or unexpected objects and exits non-zero, making it suitable
for CI or a post-deploy check. `--json` emits machine-readable output;
`--allow-extra-table TABLE` extends the built-in migration-owned allowlist.

## Retention cleanup

Telemetry tables grow forever unless trimmed. Migration
`20261231000004_retention_cleanup.sql` creates a database-owned, bounded
cleanup function so scheduled jobs and scripts share the same rules. Defaults:

| Table | Column | Retention |
| --- | --- | --- |
| `ai_usage_records` | `created_at` | 90 days |
| `ai_error_logs` | `created_at` | 30 days |
| `ai_generations` | `created_at` | 30 days |
| `ai_routing_events` | `created_at` | 14 days |
| `ai_supervisor_events` | `created_at` | 30 days |
| `ai_supervisor_requests` | `created_at` | 30 days |
| `ai_prompt_history` | `created_at` | 90 days |
| `ai_activity_history` | `created_at` | 30 days |
| `ai_gateway_affinities` | `expires_at` | expired + 24 hours |

Preview expired rows (default; deletes nothing) and apply:

```bash
DATABASE_URL=postgresql://... python3 scripts/cleanup_database.py
DATABASE_URL=postgresql://... python3 scripts/cleanup_database.py --apply
# Make targets:
make db-cleanup
make db-cleanup-apply
```

All retention windows, `--affinity-grace-hours`, `--batch-size` (default 5000)
and `--max-batches` (default 100 per table) are configurable. Deletes happen in
bounded batches to avoid long locks/WAL spikes on free-tier databases; re-run
if a large backlog remains. `--json` emits a report without printing the DSN.

The function is `SECURITY INVOKER`, has a fixed `search_path`, is revoked from
`PUBLIC`/`anon`/`authenticated`, and is granted to `service_role` when that role
exists. It only deletes expired telemetry/affinity rows and never touches
provider configs, credentials, quotas, profiles or projects.

Optional Supabase `pg_cron` schedule (run outside a transaction):

```sql
SELECT cron.schedule(
  'agentmesh-retention-daily',
  '15 3 * * *',
  $$SELECT * FROM public.agentmesh_cleanup_history();$$
);
```

## Database layers

- **Supabase/Postgres** (`supabase/migrations/`): primary metadata, AI catalog,
  profiles, credentials/quotas, conversations and telemetry.
- **Cloudflare D1** (`worker/migrations/`): edge auth/artifact metadata;
  applied with `make d1-migrations`.
- **Durable Object SQLite**: gateway supervisor state, created by the gateway
  Worker itself.

Keep these layers separate: D1 has its own migrations and is not covered by
`verify_schema_parity.py`.
