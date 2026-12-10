# AgentMesh Memory Context (clean)

## What this is
AgentMesh is an MCP bridge/control plane for AI agents. Core use case: Gemini custom MCP (network-restricted, cannot run `curl`) uses Google Colab for execution; results/files must be moved reliably.

- Repo: `adittaya/agentmesh` (main)
- Live: `https://agentmesh-aoq.pages.dev` (Cloudflare Pages front door) -> Cloudflare Worker edge + Render FastAPI backend (fallback)
- Branch status: latest `main` (`b2ce60c`) pushed; live deploy in progress/env being set.

## Current architecture (as of 2026-12-12)
- Frontend/UI: Cloudflare Pages (`agentmesh-aoq.pages.dev`) serves the Worker edge proxy + UI.
- Backend/Edge: Cloudflare Worker (`cloudflare/pages/_worker.js`) handles artifact presign/init/complete/download-url routes **at the edge**; these paths proxy **no bytes** — direct presigned URLs go Colab <-> Tigris/S3. Remaining app routes proxy to Render FastAPI origin (`BACKEND_ORIGIN`).
- Backend: FastAPI (`app/main.py`, `app/routers/*`, `app/services/*`), SQLAlchemy async (`app/database.py`, `app/models.py`). Still on Render; handles legacy routes and MCP JSON-RPC tool calls.
- DB: Supabase Postgres in prod (`DATABASE_URL`) for legacy routes; Cloudflare D1 `agentmesh-db` (`156e2193-0e09-4144-b9bc-663bd78426fc`) used by Worker edge for artifact metadata. Tigris S3-compatible is the active storage.
- Auth: custom owner session cookie + CSRF on backend; Google OAuth credentials stored encrypted for provider connections (Colab/GitHub/Drive). Not Supabase Auth. Worker edge has no auth requirements for artifact endpoints.
- MCP: custom JSON-RPC 2.0 public endpoints (`app/routers/mcp_public.py`): `/MCP`, `/Collab/MCP`, `/GitHub/MCP`, `/Sandbox/MCP`, `/Package/MCP`, `/UniversalAPI/MCP` (+ project-prefixed). New artifact tools exposed:
  - `artifact_upload_init`, `artifact_upload_complete`, `artifact_get_download_url` (via MCP tool schemas + catalog)
  - `artifact_list`, `artifact_delete`, `artifact_cleanup_expired`, `artifact_storage_stats`, `artifact_update_expiry`
- Execution: Google Colab via official Colab MCP (`app/services/colab.py`).
- Files/artifacts: Metadata stored as small JSON objects in Tigris (S3-compatible) via Worker edge; optionally replicated to D1. Bytes never through backend/DB — direct Colab <-> Tigris via presigned URLs.

## Real bottleneck (confirmed)
File bytes were proxied through Cloudflare Worker -> Render -> Supabase Storage. Limits/failures come from Render bandwidth/sleep/timeouts, Supabase free limits (50MB upload cap / 1GB stored / 5GB egress), and Worker proxying bodies. DB is metadata-only (not byte bottleneck). App supports streamed uploads up to 2 GiB (`max_upload_bytes`).

## Fixes pushed (this session)
- `c72106c`: made agent file endpoints public (no API token) for upload/list/delete; hardened storage routing.
- `879c6a4`: prefer R2 when configured, with safe fallback.
- `098bf77`: bound D1 `agentmesh-db` in `cloudflare/wrangler.toml`.
- `d85f21f`: added Tigris/S3-compatible direct presigned artifact flow:
  - `POST /api/v1/agent/uploads/init` -> presigned PUT + artifact token (small JSON)
  - `POST /api/v1/agent/uploads/complete` -> finalize metadata
  - `GET /api/v1/agent/files/{token}/download-url` -> direct download URL/ref
  - Existing `/api/v1/agent/upload` + `/api/v1/agent/download/{token}` kept.
- `8ecaff5`: cleaned old memory MDs (`whatever.md` removed), added `TODO.md`, scaffolded `worker/` (TS + Hono + MCP SDK + D1 binding).
- `02b3e49`: added presign route tests (mocked S3).
- `b290422`: added multipart presigned routes for large/resumable uploads (`/api/v1/agent/uploads/multipart/init|complete|abort`) and S3 env vars in `.env.example`.
- `cde9e12`: added `env.sh`/`env.example.sh` (Tigris S3 + core vars) and made Colab download-to-dropzone return compact artifact ref + small preview (no large inline payload when DB context exists).

- `d60a.../this session`: added public MCP artifact tools (`artifact_upload_init/complete/get_download_url`) to `/Collab/MCP` + universal MCP, with input schemas and integration catalog entries. This lets Gemini orchestrate upload lifecycle (small JSON) while Colab does actual HTTP PUT/GET to presigned Tigris/S3 URLs (no Gemini curl, no backend byte proxy). Colab download defaults to compact artifact ref+preview when DB context exists. Added `env.sh` and `env.example.sh`. Tests pass (pytest). 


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
- Auth: Better Auth + Google OAuth (Phase 3+).
- Storage: Tigris S3-compatible object storage (primary); S3 env vars configured on Cloudflare deployment.
- Execution: Google Colab (keep).
- Large transfers: **direct presigned/multipart upload-download Colab <-> Tigris; bytes never pass backend/DB.** This is the key fix.
- MCP outputs: compact previews + artifact references only (no large/base64 payloads).

## S3/Tigris env (set in deployment, not committed)
`S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET`, `S3_REGION=auto`, `S3_PUBLIC_URL` (optional), `S3_FORCE_PATH_STYLE=true`.

## Verification (as of this session)
- `python3 -m py_compile` passed on changed Python files.
- pytest passed (55+ tests including presign/mock S3).
- Live E2E 2 MiB upload/download via presigned Tigris URLs: `MCP_ARTIFACT_E2E_OK=True` (verified against `https://agentmesh-aoq.pages.dev`).
- Cloudflare Worker/pages deployed and serving public artifact endpoints.
- `finish_setup.sh` one-shot script added and committed for future reuse.
- Cloudflare auth UA fix applied; `cf auth login` / `cf auth whoami` working.
