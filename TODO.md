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
- [x] Add edge `system_fix_guide` MCP tool (alias `agentmesh_system_fix_guide`) with safe live diagnostics and targeted repair steps for MCP/Colab/storage/quota/deployment problems.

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

## Phase 4 - Auth (edge console, live)
- [x] Worker-native owner auth + Google OAuth (implemented as a small D1-backed edge module instead of Better Auth; same outcomes, no extra dependency).
  - `worker/migrations/0003_edge_auth.sql` (`edge_sessions`), `cloudflare/pages/lib/edge_crypto.js`, `edge_auth.js`, `edge_console.js`.
  - PBKDF2-SHA256 (100k, Worker cap), opaque hashed session cookies, AES-256-GCM secrets (`v1:`) keyed by `AUTH_SECRET`.
  - Legacy 240k Python hashes verify through the still-online backend once, then re-hash at 100k in D1.
- [x] Migrate owner/session model; preserve encrypted provider tokens.
  - Owner row and provider connections now read from D1. Migrated Fernet credentials cannot be decrypted at the edge, so the owner re-enters the Google client secret and reconnects Google once in `/console` (required anyway for the new OAuth client).
- [ ] Remove custom session auth after parity (deferred: the legacy FastAPI UI still needs it until Render is retired).
- [x] Verify live: `/console`, `/api/console/state`, login/session/logout, OAuth config save, OAuth start/callback state check, CSRF rejection (see `cloudflare/pages/test/edge_auth.test.mjs`).

## Phase 5 - Frontend
- [x] Keep existing Pages/UI working during cutover (backend proxy unchanged; edge console is additive).
- [x] Move the new control-plane API base to Worker; static console assets served from Pages.
  - `/console` + `/console/app.css` + `/console/app.js` + `/api/console/*` are edge-native.
  - Legacy dashboard API still proxies to Render while it exists (no breaking cutover).
- [x] Port only necessary UI pieces (owner login, Google OAuth client + redirect URI, Google connections, MCP endpoint URLs).

## Phase 6 - Cleanup / cutover
- [ ] Remove Render/Supabase dependencies after verification (blocked: the Python app needs Postgres and the CodeSandbox bridge needs long-lived WebSockets; see `docs/HOSTING.md`).
- [x] Update docs (`README`, `AGENT.md`, `MEMORY_CONTEXT`) and env examples for the D1/edge flow.
- [x] Final E2E: MCP -> Colab `execute_code` -> direct Tigris upload -> compact artifact ref download.
  - Verified live 2026-12-10: 1 MiB random payload generated in Colab, direct PUT to Tigris, `artifact_upload_complete`, presigned download, SHA-256 match (`MCP_COLAB_E2E_OK = True`).
- [ ] Optional follow-up: edge-native Colab execution (canonical Colab MCP over HTTPS) to remove the Render dependency from the MCP data path.

## Audit fixes (2026-12-12)
- [x] Worker artifact tools keep the project context (`/<project>/Collab/MCP`, `/<project>/MCP`).
- [x] Console Google OAuth uses `edge=1`; legacy dashboard `/auth/google/start` and callbacks are no longer intercepted.
- [x] Console project selector mirrors the website catalogue via `/api/v1/projects` (D1 fallback).
- [x] Project deletion removes stored file bytes; dashboard file delete is project-scoped.
- [x] MCP `notifications/*` + `ping` answered; artifact download-url is project-scoped.
- [x] Bridge `/console` to the website store while the cutover is pending: edge session accepted by the backend (`/api/console/whoami`), console reads/writes website Google OAuth config + connections, project catalogue mirrored into D1.
- [ ] Finish the cutover (edge-first D1) so the bridge is no longer needed; delete D1 project/artifact rows when a website project is removed.
- [ ] Gate or remove the public artifact listing (`GET /api/v1/agent/files` leaks tokens/download URLs of the default project).
- [x] Retire CodeSandbox UI: `/sandboxes` and `/orchestration` redirect to Colab, nav/dashboard/project endpoint links updated.
- [x] Self-heal `http://`-prefixed OAuth client ids (normalize on save/read, one-time repair in Postgres startup and D1).

## Production verification (2026-12-10)
- [x] Remote D1 `agentmesh-db` migrated with `0001_init.sql` + `0002_agent_files.sql`.
- [x] Pages project `agentmesh` bound to D1 (`DB`) and redeployed.
- [x] Supabase -> D1 metadata copy applied and verified: `agentmesh_projects` 6, `agentmesh_users` 1, `oauth_client_configs` 6, `provider_connections` 14, `tool_permissions` 984, `integrations` 48, `api_keys` 4.
- [x] Live MCP artifact E2E: `initialize` -> `artifact_upload_init` -> direct PUT to Tigris -> `artifact_upload_complete` -> `artifact_get_download_url` -> direct GET; 2 MiB SHA-256 match (`MCP_ARTIFACT_E2E_OK=True`).
- [x] D1 dual-write confirmed for the live artifact token (project, filename, size, sha256).
- [x] Edge auth migration applied (`0003_edge_auth.sql`) and `AUTH_SECRET` set on the Pages project.
- [x] Edge console deployed and verified live: unauthenticated state, owner login/session/logout, per-project OAuth config (edge-encrypted secret), Google start redirect, forged-state rejection, cross-origin rejection.
- [x] Final production E2E: Colab `execute_code` -> direct Tigris PUT -> `artifact_upload_complete` -> presigned GET; 1 MiB SHA-256 match (`MCP_COLAB_E2E_OK = True`). Runtime stopped afterwards.
