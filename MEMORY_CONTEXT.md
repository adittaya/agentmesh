# AgentMesh Memory Context (clean)

## What this is
AgentMesh is an MCP bridge/control plane for AI agents. Core use case: Gemini custom MCP (network-restricted, cannot run `curl`) uses Google Colab for execution; results/files must be moved reliably.

- Repo: `adittaya/agentmesh` (main)
- Live: `https://agentmesh-aoq.pages.dev` (Cloudflare front door) -> Render FastAPI backend (`BACKEND_ORIGIN`)
- Branch status: local fixes pushed; live deploy may lag.

## Current architecture (as of 2026-12-10)
- Frontend/UI: FastAPI + Jinja templates (`app/templates`, `app/static`) served by backend; Cloudflare Worker (`cloudflare/pages/_worker.js`) proxies to Render.
- Backend: FastAPI (`app/main.py`, `app/routers/*`, `app/services/*`), SQLAlchemy async (`app/database.py`, `app/models.py`).
- DB: Supabase Postgres in prod (`DATABASE_URL`), SQLite default locally. D1 `agentmesh-db` (id `156e2193-0e09-4144-b9bc-663bd78426fc`) created/bound in `cloudflare/wrangler.toml` but not used by app yet.
- Auth: custom owner session cookie + CSRF; Google OAuth credentials stored encrypted for provider connections (Colab/GitHub/Drive). Not Supabase Auth.
- MCP: custom JSON-RPC 2.0 public endpoints (`app/routers/mcp_public.py`): `/MCP`, `/Collab/MCP`, `/GitHub/MCP`, `/Sandbox/MCP`, `/Package/MCP`, `/UniversalAPI/MCP` (+ project-prefixed).
- Execution: Google Colab via official Colab MCP (`app/services/colab.py`).
- Files/artifacts: `app/services/files.py`, `app/routers/agent_files.py`. Metadata in DB; bytes in Supabase Storage (legacy) or S3-compatible/R2 when configured.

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
- Gemini custom MCP: must remain compatible; Gemini sandbox cannot run `curl`.
- All execution/file movement for jobs must happen in Google Colab (Python `requests`/SDK), not Gemini shell.
- Cloudflare R2 bucket creation blocked by account billing activation (`10042`); cannot enable via API. Use Tigris S3-compatible (no-billing target) via env vars.
- Do not commit secrets. `.env` is local only.
- Prefer no-big-bang rewrite; strangler migration.

## Target architecture
- Frontend: Cloudflare Pages (keep existing UI).
- Backend: Cloudflare Workers + TypeScript + Hono + MCP SDK.
- DB: Cloudflare D1.
- Auth: Better Auth + Google OAuth.
- Storage: Tigris S3-compatible object storage.
- Execution: Google Colab (keep).
- Large transfers: direct presigned/multipart upload-download Colab <-> Tigris; bytes never pass backend/DB.
- MCP outputs: compact previews + artifact references only (no large/base64 payloads).

## S3/Tigris env (set in deployment, not committed)
`S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET`, `S3_REGION=auto`, `S3_PUBLIC_URL` (optional), `S3_FORCE_PATH_STYLE=true`.

## Verification
- `python3 -m py_compile` passed on changed Python files.
- Local TestClient: public upload 201; download 307 signed URL; content matched; 1MB matched; range/chunk download 206+206 reassembled matched.
- R2 blocked by account (10042). D1 created/bound.
