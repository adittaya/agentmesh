# AgentMesh Worker (Cloudflare edge)

This directory holds the TypeScript/Hono Worker scaffold used for the strangler
migration. The currently deployed edge proxy lives in
[`../cloudflare/pages/_worker.js`](../cloudflare/pages/_worker.js); this Worker
will take over routes incrementally as D1 and auth reach parity with the Render
backend.

## D1 schema (Phase 3)

The D1 database `agentmesh-db` is the edge metadata store. Its schema lives in
[`migrations/`](migrations/):

| Migration | Tables |
| --- | --- |
| `0001_init.sql` | `agentmesh_projects`, `agentmesh_users`, `oauth_client_configs`, `provider_connections`, `tool_permissions`, `integrations`, `sandbox_profiles`, `task_runs`, `api_keys`, `package_plans` |
| `0002_agent_files.sql` | `agent_files` (artifact metadata; base columns kept compatible with the live edge, extras added via `ALTER TABLE`) |

Conventions: `TEXT` ids, `INTEGER` 0/1 booleans, ISO-8601 UTC timestamps as
`TEXT`, and JSON kept as `TEXT`. Every scoped table has `project_id` defaulting
to `default`.

### Apply the schema

```bash
npx --yes wrangler@4 d1 migrations apply agentmesh-db --remote \
  --config worker/wrangler.toml
```

`0002` is written to be safe against an existing database where the live edge
already created the reduced `agent_files` table: `CREATE TABLE IF NOT EXISTS` is
a no-op and the `ALTER TABLE` statements add the remaining columns. Wrangler
tracks applied migrations, so do not re-run a file manually.

### Copy data from Supabase Postgres

```bash
# Count rows only (no writes).
DATABASE_URL='postgresql://...' \
  python3 scripts/migrate_supabase_to_d1.py --dry-run

# Review the generated SQL.
DATABASE_URL='postgresql://...' \
  python3 scripts/migrate_supabase_to_d1.py --out build/d1-export.sql

# Export per-table files and apply them to remote D1.
DATABASE_URL='postgresql://...' \
  python3 scripts/migrate_supabase_to_d1.py --apply --remote
```

The exporter only interpolates known identifier-safe table/column names, quotes
all values with SQLite escaping, converts booleans to 0/1, timestamps to
ISO-8601, and JSON to compact text. It upserts (`ON CONFLICT`) so a second run
is idempotent. The DSN is never printed or written to disk.

Tables whose source shape is newer than the target are handled by dropping
missing optional columns (`agent_files.id`, `download_count`,
`last_downloaded_at`) while still requiring the identity columns.

## Artifact metadata: dual-read/write

`agent_files` is written to both D1 and the Tigris `__agentmesh_meta/` JSON
object and read D1-first with an S3 fallback. The upsert in `_worker.js`
preserves D1-only columns during a metadata patch. This is the Phase 3
dual-read/write path; cutting the S3 metadata copy can happen after D1 is
verified in production.

## Secrets

Set Worker secrets with Wrangler; never commit them.

```bash
npx --yes wrangler@4 secret put S3_ACCESS_KEY_ID --config worker/wrangler.toml
npx --yes wrangler@4 secret put S3_SECRET_ACCESS_KEY --config worker/wrangler.toml
```
