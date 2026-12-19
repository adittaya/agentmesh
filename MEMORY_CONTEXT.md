# AgentMesh Memory Context (clean)

## What this is
AgentMesh is an MCP bridge/control plane for AI agents. Core use case: Gemini custom MCP (network-restricted, cannot run `curl`) uses Google Colab for execution; results/files must be moved reliably.

- Repo: `adittaya/agentmesh` (main)
- Live: `https://agentmesh-aoq.pages.dev` (Cloudflare Pages front door) -> Cloudflare Worker edge + Render FastAPI backend (fallback)
- Branch status: Phase 3/4/5 work committed on `main`; D1 holds the migrated production metadata.

## Current architecture (as of 2026-12-10)

### Frontend / Edge
- **Cloudflare Pages** (`agentmesh-aoq.pages.dev`) serves the Worker edge proxy + UI.
- **Cloudflare Worker** (`cloudflare/pages/_worker.js`) runs at the edge and handles **artifact routes only** — these paths proxy **no bytes**: direct presigned URLs go Colab <-> Tigris/S3. Remaining app routes proxy to Render FastAPI origin (`BACKEND_ORIGIN`).
- Public friendly MCP URLs work without bearer token: `/Collab/MCP`, `/Sandbox/MCP`, `/Package/MCP`, `/GitHub/MCP`, `/UniversalAPI/MCP`, plus all-in-one `/MCP` (alias `/UniversalMCP`). Each call uses the active provider connection and is gated by integration/per-tool toggles; `tools/list` only shows enabled tools.

### Backend
- **FastAPI** (`app/main.py`, `app/routers/*`, `app/services/*`), SQLAlchemy async (`app/database.py`, `app/models.py`). Still on Render; handles legacy routes and MCP JSON-RPC tool calls.
- Public agent file routes (`/api/v1/agent/upload`, `/api/v1/agent/files`, `/api/v1/agent/download/{token}`) remain on Render for backward compat.

### DB
- **Supabase Postgres** in prod (`DATABASE_URL`) for legacy routes and app metadata.
- **Cloudflare D1** `agentmesh-db` (`156e2193-0e09-4144-b9bc-663bd78426fc`) carries the full Phase 3 schema (`worker/migrations/0001_init.sql`, `0002_agent_files.sql`, `0003_edge_auth.sql`) and is bound to **both** the Worker and the Pages project (`agentmesh`) as `DB`.
- The live Supabase metadata was copied to D1 with `scripts/migrate_supabase_to_d1.py --apply --remote` and verified by table counts: projects 6, users 1, OAuth configs 6, provider connections 14, tool permissions 984, integrations 48, API keys 4.
- Artifact metadata is dual-written to D1 + Tigris `__agentmesh_meta/`. Tigris S3-compatible is the active storage.

### Auth (Phase 4, live)
- **Edge console** at `/console` is the new control plane: owner sign-in, Google OAuth client ID/secret, redirect URI, Google connections, MCP endpoint URLs.
- `cloudflare/pages/lib/edge_auth.js` + `edge_crypto.js` implement D1-backed sessions (`edge_sessions`), PBKDF2-SHA256 passwords (100k, Cloudflare WebCrypto cap), AES-256-GCM secrets (`v1:` prefix) keyed by `AUTH_SECRET`.
- Session cookies are opaque random tokens stored only as SHA-256 hashes (`agentmesh_edge_session`, HttpOnly/Secure/SameSite=Lax, 12h).
- Google OAuth flow: `/auth/google/start` -> Google -> `/auth/google/callback` (or `/{project}/auth/google/callback`), with session-bound state and offline access. Edge-started callbacks are gated on the edge session cookie so legacy backend OAuth keeps working.
- Existing owner hashes from the Python app use 240k iterations, above the Worker cap. On first edge login the worker verifies once through the legacy backend (while it is online) and transparently re-hashes at 100k in D1. The Python hasher now also uses 100k for new hashes.
- Provider tokens migrated from Python are Fernet-encrypted and unreadable at the edge. The owner must re-enter the Google client secret in `/console` and reconnect Google once. That is expected because the user is recreating the OAuth client anyway.
- Legacy FastAPI session auth remains for the Render UI until Render is retired.

### MCP
- Custom JSON-RPC 2.0 public endpoints (`app/routers/mcp_public.py`): `/MCP`, `/Collab/MCP`, `/GitHub/MCP`, `/Sandbox/MCP`, `/Package/MCP`, `/UniversalAPI/MCP` (+ project-prefixed).
- New artifact tools exposed:
  - `artifact_upload_init`, `artifact_upload_complete`, `artifact_get_download_url` (via MCP tool schemas + catalog)
  - `artifact_list`, `artifact_delete`, `artifact_cleanup_expired`, `artifact_storage_stats`, `artifact_update_expiry`
- Edge repair tool: `system_fix_guide` (alias `agentmesh_system_fix_guide`) returns a full ordered troubleshooting guide, safe non-secret live diagnostics, and symptom-targeted fixes. It works even when the backend or Colab is degraded because it is handled at the edge before backend fallback.
- Gemini (or any client) calls MCP `artifact_upload_init` → gets small JSON with presigned Tigris URL + token
- Colab does **direct HTTP PUT** to that URL (no Gemini `curl`, no backend proxy)
- `artifact_upload_complete` → finalizes metadata in Tigris
- `artifact_get_download_url` → returns direct download URL from Tigris
- Colab does **direct HTTP GET** → SHA256-verified download

### Bottleneck resolved (as of this session)
**Large file bytes no longer pass through Render/Worker/DB.** The new flow:
1. `POST /api/v1/agent/uploads/init` (Worker edge) → returns presigned Tigris S3 PUT URL + small JSON token (MCP artifact ref).
2. Colab does **direct HTTP PUT** to presigned URL (no Gemini `curl`, no backend proxy).
3. `POST /api/v1/agent/uploads/complete` (Worker edge) → finalizes metadata in Tigris.
4. `GET /api/v1/agent/files/{token}/download-url` (Worker edge) → direct download URL from Tigris.
5. Colab does **direct HTTP GET** to download. Bytes go Colab ↔ Tigris only.

This removes Render bandwidth limits, Supabase free caps (50MB/1GB/5GB), and Worker proxy body issues.

## Fixes pushed (this session)

### Presigned artifact flow (Worker edge)
- `POST /api/v1/agent/uploads/init` → presigned PUT + artifact token (small JSON); `POST /api/v1/agent/uploads/complete` → finalize; `GET /api/v1/agent/files/{token}/download-url` → direct download URL. Existing legacy `/api/v1/agent/upload` + `/api/v1/agent/download/{token}` kept.

### MCP artifact tools (live on `/Collab/MCP`)
- `artifact_upload_init`, `artifact_upload_complete`, `artifact_get_download_url` exposed with schemas/catalog wired. Gemini orchestrates small JSON while Colab performs HTTP PUT/GET to presigned Tigris URLs (no Gemini `curl`, no backend byte proxy).
- 5 new MCP tools: `artifact_list`, `artifact_delete`, `artifact_cleanup_expired`, `artifact_storage_stats`, `artifact_update_expiry`.

### Worker edge (`cloudflare/pages/_worker.js`)
- Full artifact handler (presign/init/complete/download-url/metadata).
- SigV4 presign (manual HMAC, no external SDK dependency).
- Tigris metadata JSON (`__agentmesh_meta/`).
- `listMetaObjects`/`getMeta`/`patchMeta`/`putMeta`/`deleteArtifact`.
- MCP `tools/list`/`tools/call` dispatch (including artifact tools and the edge `system_fix_guide` repair guide).

### Tigris access key
- New scoped key created via `tigris access-keys create` and written to local `.env.local.sh` (gitignored).
- Worker secrets set via `wrangler@4 pages secret put` (not committed).

### Cloudflare auth
- Fixed UA issue in `finish_setup.sh`; worker proxy + artifact endpoints functional live on `agentmesh-aoq.pages.dev`.

### S3 env vars on Cloudflare
- `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET`, `S3_REGION=auto`, `S3_FORCE_PATH_STYLE=true` set via `wrangler@4 pages secret put` — loaded locally from `.env.local.sh` at deploy time.

### Deploy
- Cloudflare Worker/pages deployed; backend on Render pending env/set.
- E2E 2 MiB upload/download verified live (`MCP_ARTIFACT_E2E_OK=True`).
- `finish_setup.sh` one-shot script added and committed for future reuse.
- Cloudflare auth UA fix applied; `cf auth login` / `cf auth whoami` working.

## Constraints / decisions
- Gemini custom MCP: must remain compatible; Gemini sandbox cannot run `curl`. All execution/file movement happens in Google Colab (Python `requests`/SDK).
- Target architecture: Cloudflare Workers edge + TypeScript + Hono + MCP SDK scaffold; Tigris S3-compatible storage; D1 for metadata; Better Auth + Google OAuth later (Phase 3+).
- Prefer no-big-bang rewrite; strangler migration.
- Do not commit secrets. `.env.local.sh` is local only (gitignored).
- Cloudflare R2 bucket creation blocked by account billing activation (`10042`); cannot enable via API. Use Tigris S3-compatible (no-billing target) via env vars.

## Target architecture
- Frontend: Cloudflare Pages (`agentmesh-aoq.pages.dev`) + Worker edge.
- Backend: Cloudflare Workers + TypeScript + Hono + MCP SDK (strangler; artifact routes at edge, rest proxy to Render).
- DB: Cloudflare D1 (`agentmesh-db`) for artifact metadata; Supabase Postgres for legacy.
- Auth: Worker-native D1 sessions + Google OAuth at the edge (Phase 4); legacy FastAPI auth remains for the Render UI.
- Storage: Tigris S3-compatible object storage (primary); S3 env vars configured on Cloudflare deployment.
- Execution: Google Colab (keep).
- Large transfers: **direct presigned/multipart upload-download Colab <-> Tigris; bytes never pass backend/DB.** This is the key fix.
- MCP outputs: compact previews + artifact references only (no large/base64 payloads).

## S3/Tigris env (set in deployment, not committed)
`S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET`, `S3_REGION=auto`, `S3_PUBLIC_URL` (optional), `S3_FORCE_PATH_STYLE=true`.

## Verification (as of this session)
- `python3 -m py_compile` passed on changed Python files.
- Full pytest suite passed: **269 tests**, including 19 new D1 migration tests.
- Ruff passed on `app`, `tests` and `scripts`.
- Live E2E 2 MiB upload/download via presigned Tigris URLs: `MCP_ARTIFACT_E2E_OK=True` (verified against `https://agentmesh-aoq.pages.dev`).
- Cloudflare Worker/pages deployed and serving public artifact endpoints.
- `finish_setup.sh` one-shot script added and committed for future reuse.
- Cloudflare auth UA fix applied; `cf auth login` / `cf auth whoami` working.
- Direct PUT/GET to/from Tigris verified with SHA256 match (2 MiB payload).

### Phase 3 (D1) verification
- Remote D1 migrations applied: `0001_init.sql`, `0002_agent_files.sql` (13 tables incl. `d1_migrations`).
- Live `agent_files` columns: `token, project_id, original_name, stored_name, content_type, size_bytes, sha256, expires_at, created_at, id, download_count, last_downloaded_at`.
- Pages project `agentmesh` redeployed with the `DB` D1 binding (secret env vars preserved).
- Production MCP E2E after deploy: `MCP_ARTIFACT_E2E_OK=True`; the same token was then found in D1 with the right project/filename/size/sha256, confirming dual-write.
- Re-run anytime: `make mcp-e2e` (or `python3 scripts/production_mcp_e2e.py`).
- Supabase -> D1 data copy applied and count-verified (projects 6, users 1, OAuth configs 6, provider connections 14, tool permissions 984, integrations 48, API keys 4).

### Phase 4/5 (edge auth/console) verification
- `0003_edge_auth.sql` applied to remote D1; `AUTH_SECRET` set on the Pages project.
- Live checks against `https://agentmesh-aoq.pages.dev`:
  - `/console` 200 (no-store, CSP), `/console/app.css`/`app.js` 200.
  - `/api/console/state` returns `{authenticated:false,has_owner:true}` before login.
  - Throwaway user: login/session/state/logout; per-project OAuth config saved with `v1:` secret; `/auth/google/start` redirects to Google with the project redirect URI and session state; forged callback state rejected; cross-origin POST rejected with 403.
- Node tests: `node --test cloudflare/pages/test/` (10 passing, no dependencies).
- Python: 269 tests passing, `ruff check app tests scripts` clean.

### Final production E2E (2026-12-10)
- `colab_start_runtime` (CPU standard) -> `colab_create_session` -> `colab_execute_code` generated 1 MiB of random bytes in Colab and did a direct HTTP PUT to a presigned Tigris URL -> `artifact_upload_complete` -> `artifact_get_download_url` -> direct GET.
- Result: size 1,048,576 and SHA-256 match (`MCP_COLAB_E2E_OK = True`). Runtime stopped afterwards.

## Open issues / remaining
- Render backend still handles legacy routes and the CodeSandbox bridge; full removal is blocked (Python runtime + long-lived WebSockets are not available in Workers without a container replacement).
- Supabase can only be removed after the FastAPI app no longer needs Postgres or is replaced; D1 is already the source of truth for the edge/artifact/control-plane data.
- Legacy Dashboard API still proxies to Render; `/console` is the edge-native control plane.
- Optional follow-up: move Colab tool execution to the edge (canonical Colab MCP is plain HTTPS) to remove Render from the MCP data path.
- Final E2E is complete: MCP -> Colab `execute_code` -> direct Tigris PUT -> presigned download, 1 MiB SHA-256 match.

## Project-scoped flows audit (2026-12-12)
The default project works because both control planes agree on it; other projects
can diverge because Postgres (FastAPI/Render) and D1 (edge console) are separate
stores with no reverse sync.

Fixed in `f8cda2b`:
- Worker MCP artifact tools hardcoded `project_id: 'default'`; they now take the
  project from `/<project>/Collab/MCP` and `/<project>/MCP`.
- The worker intercepted `/auth/google/start` for every browser, so the legacy
  dashboard's Connect Google button never reached the backend. The console now
  uses `?edge=1`, and callbacks are only claimed when the edge session has the
  matching pending OAuth state.
- The console project selector only read D1, so website-created projects never
  appeared. `/api/v1/projects` (website session auth) is now mirrored into D1 by
  the console with a 1.5s timeout and D1 fallback.
- Project deletion orphaned stored file bytes; it now deletes them first.
- MCP `notifications/*` and `ping` are answered instead of being gated; artifact
  download-url enforces project scope; dashboard file delete is project-scoped.

Bridge (same commits, verified locally against a real backend):
- The edge console login is now accepted by the website backend: the backend
  verifies the edge session cookie at `/api/console/whoami` (60s cache). The
  console therefore opens project JSON APIs without a second login.
- When the backend answers, `/console` reads and writes the website's Google
  OAuth config and connections (the store MCP execution uses): connect goes to
  `/auth/google/start?project=..&next=/console..`, and activate/delete call
  `/{project}/api/v1/console/connections/...`. D1 remains the offline fallback.
- The project selector mirrors the website catalogue into D1 as before.

Still open:
- Edge-side project rows and artifacts are not deleted when a project is
  removed on the website (D1/Tigris cleanup needs its own pass).
- URL-prefixed OAuth client ids are self-healing now: normalized on save and
  read, backend rows repaired at startup, D1 repaired in place (2 rows).
- CodeSandbox pages/nav are redirected to Colab; remaining sandbox-backed
  package-install controls still need a Colab replacement.

## Verified bug: public artifact listing (open)
`GET /api/v1/agent/files` and `GET /api/v1/agent/files/{token}/download-url` are
unauthenticated by design for the agent flow, but the list endpoint returns
every artifact token and download URL for the default project. Anonymous
callers can then download the bytes (tokens are meant to be the capability).
Consider requiring an API scope for listing while keeping by-token download.
