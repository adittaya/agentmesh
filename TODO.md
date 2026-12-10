# AgentMesh TODO (migration)

## Now (stabilize + unblock Gemini/Colab)
- [x] Inspect codebase and confirm bottleneck (Render/Worker/Supabase file-byte path).
- [x] Make agent file endpoints public (no API token) for MCP/agent flow.
- [x] Add S3-compatible (Tigris-ready) presigned init/complete/download-url artifact endpoints.
- [x] Push memory/docs updates to GitHub.
- [x] Deploy latest `main` so live `agentmesh-aoq.pages.dev` serves public upload fix.
- [x] Set Tigris S3 env vars in Cloudflare deployment (no secrets in git).
- [x] End-to-end test: Colab Python direct PUT to presigned URL, complete, download, 2MB+. (Verified live: `MCP_ARTIFACT_E2E_OK=True`)

## Phase 1 - Direct transfer (current Python backend, no rewrite)
- [x] Generic S3 config/client/presign support.
- [x] Artifact presign init/complete/download-url routes.
- [x] Add S3 multipart presign (create/upload_part/complete/abort) for >1GB/resumable.
- [x] Make MCP/Colab tool outputs compact (artifact refs + preview only; no inline large/base64 for large downloads; dropzone default when DB context).
- [x] Add artifact-aware MCP tools for Gemini orchestration (no Gemini curl): `artifact_upload_init`, `artifact_upload_complete`, `artifact_get_download_url` exposed on public `/Collab/MCP` (and universal MCP) with schemas.
- [x] Colab downloads default to compact artifact ref + small preview when DB context exists (no large inline MCP payloads).
- [x] Add tests for presign routes (mocked S3).
- [x] Add edge Worker artifact handlers (`artifact_list`, `artifact_delete`, `artifact_cleanup_expired`, `artifact_storage_stats`, `artifact_update_expiry`).

## Phase 2 - Cloudflare Worker backend (strangler)
- [x] Scaffold `worker/` (TypeScript + Hono + MCP SDK + D1 binding).
- [x] Implement `/Collab/MCP` MCP SDK handler with compact artifact tools.
- [x] Implement presign endpoints in Worker (Tigris S3) without proxying bytes.
- [x] Route only MCP/artifact paths to Worker; keep existing UI on Render.
- [x] Verify Gemini custom MCP compatibility.

## Phase 3 - D1 migration (complete, live)
- [x] Design D1 schema for projects/connections/tool permissions/api keys/artifacts/tasks.
  - `worker/migrations/0001_init.sql` (projects, users, oauth config, provider connections, tool permissions, integrations, sandbox profiles, task runs, api keys, package plans).
  - `worker/migrations/0002_agent_files.sql` (artifact metadata; edge-compatible base + additive columns).
- [x] Migration script from Supabase Postgres -> D1 (`scripts/migrate_supabase_to_d1.py`, dry-run/export/apply, idempotent upserts, `make d1-export` / `make d1-migrate`).
- [x] Dual-read/write for artifacts metadata; cutover.
  - D1-first read with S3 metadata fallback; upsert preserves D1-only columns.
  - Applied both migrations to remote D1 `agentmesh-db`.
  - Added the `DB` D1 binding to the Pages project and deployed it.
  - Verified live: MCP upload writes the artifact row to D1 (token, project, size, sha256).
- [x] Tests: `tests/test_d1_migration.py` (19 cases) + full suite green.

## Phase 4 - Auth (next)
- [ ] Integrate Better Auth + Google OAuth in Worker.
- [ ] Migrate owner/session model; preserve encrypted provider tokens.
- [ ] Remove custom session auth after parity.

## Phase 5 - Frontend
- [ ] Keep existing Pages/UI working during cutover.
- [ ] Move API base to Worker; static assets on Pages.
- [ ] Port only necessary UI pieces (avoid blind rewrite).

## Phase 6 - Cleanup / cutover
- [ ] Remove Render/Supabase dependencies after verification.
- [x] Update docs (`README`, `AGENT.md`, `MEMORY_CONTEXT`) and env examples for the D1/edge flow.
- [ ] Final E2E: Gemini MCP -> Colab execute -> direct Tigris upload -> compact artifact ref download.

## Production verification (2026-12-10)
- [x] Remote D1 `agentmesh-db` migrated with `0001_init.sql` + `0002_agent_files.sql`.
- [x] Pages project `agentmesh` bound to D1 (`DB`) and redeployed.
- [x] Live MCP artifact E2E: `initialize` -> `artifact_upload_init` -> direct PUT to Tigris -> `artifact_upload_complete` -> `artifact_get_download_url` -> direct GET; 2 MiB SHA-256 match (`MCP_ARTIFACT_E2E_OK=True`).
- [x] D1 dual-write confirmed for the live artifact token (project, filename, size, sha256).
- [ ] Remaining final E2E: Gemini -> Colab `execute_code` -> direct Tigris upload -> compact artifact ref download (relies on the production Google/Colab connection; Phases 4-6).
