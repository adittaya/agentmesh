# AgentMesh

AgentMesh is a unified, extensible MCP bridge platform for AI agents, MCP servers, APIs, cloud computing, and automation. It evolves the existing control plane into a modular integration platform while preserving current sandbox and deployment capabilities.

It combines a FastAPI control plane, an async database layer, a local Node.js bridge, a server-rendered website/dashboard, website-managed connection capabilities, modular MCP/integration tooling, parallel orchestration, automatic wake-up, and a configurable-retention file dropzone.

```
Browser / agent
      │  HTTP (bearer token / basic auth)
      ▼
FastAPI control plane ──────────────► SQLite (WAL)
      │  httpx + X-Bridge-Secret
      ▼
Node bridge (127.0.0.1:8787) ──────► @codesandbox/sdk ──► CodeSandbox devboxes
      │
      └── session cache / auto-resume / command capture
```

The CodeSandbox API key is encrypted with Fernet (derived from `SECRET_KEY`) and never returned by the API or rendered by the dashboard.

For the complete story, architecture, and full feature catalogue, see the [**AgentMesh documentary**](docs/DOCUMENTARY.md).

## Live app

**https://agentmesh-aoq.pages.dev**

A Cloudflare Pages project is the public front door. It proxies every request to the
private Render origin, so the dashboard, API, MCP manifests, uploads, and
downloads all use the Cloudflare host. The Render hostname is not linked from the
UI or generated URLs. The older workers.dev URL remains available as a fallback.

Cloudflare's workers.dev routes always use
`<worker-name>.<account-subdomain>.workers.dev`, so the single-label
`sandbox-commander.workers.dev` cannot be assigned. Attach a custom domain to the
Worker if you need a shorter production hostname. The old Firebase static preview
has been deleted; Cloudflare is now the only public app.

The static exporter in `scripts/export_static.py` remains available for a local
preview, but there is no hosted Firebase site.

## Cloudflare front door

The Worker source is in [`cloudflare/`](cloudflare/). It preserves methods,
headers, cookies, redirects, and streamed request/response bodies. It also
rewrites generated absolute URLs and strips hosting-provider response headers so
the backend origin does not leak. The Render origin is stored as the
`BACKEND_ORIGIN` Worker secret, not in the repository.

```bash
export CLOUDFLARE_API_TOKEN='...'
export CLOUDFLARE_ACCOUNT_ID='...'

npx wrangler deploy --config cloudflare/wrangler.toml
printf '%s' 'https://<service>.onrender.com' | \
  npx wrangler secret put BACKEND_ORIGIN --config cloudflare/wrangler.toml
```

Set the backend's `PUBLIC_BASE_URL` to the Cloudflare URL when possible. The
Worker rewrites known backend and legacy Firebase origins in HTML, JSON, text,
and `Location` headers even if the backend still generates an old URL. A
50 MB upload and download through the Worker were verified with matching
SHA-256; see [`docs/HOSTING.md`](docs/HOSTING.md).

### D1 metadata (Phase 3)

Artifact metadata is dual-written to Cloudflare D1 (`agentmesh-db`) and the
Tigris `__agentmesh_meta/` object, and read D1-first with an S3 fallback. The
schema and migration tooling live in [`worker/`](worker/README.md):

```bash
make d1-migrations          # apply worker/migrations/*.sql to remote D1
make d1-export              # export Postgres metadata to build/d1-export.sql
make d1-migrate             # export + apply to remote D1 (needs DATABASE_URL)
```

The Pages project `agentmesh` and the Worker both bind D1 as `DB`. Secrets are
managed with `wrangler pages secret put` and are never committed.

### Edge control plane (`/console`, Phase 4/5)

The owner account, Google OAuth application config and Google connections are
managed at **https://agentmesh-aoq.pages.dev/console**, backed by Cloudflare D1
and edge-native sessions. The console stores the OAuth client secret encrypted
with `AUTH_SECRET` (AES-256-GCM) and never returns it to the browser.

One-time setup and the Google redirect URI are documented in
[`docs/HOSTING.md`](docs/HOSTING.md#edge-control-plane-d1--phase-45). After
signing in, paste the Google client ID/secret, save, and click **Connect
Google**. The migrated Python/Fernet provider tokens must be reconnected once
because the edge cannot decrypt them.

Legacy `/signup`, `/login`, `/connections` and the dashboard still proxy to
Render while it exists; `/console` is additive and safe to use now.

## Permanent HTTPS on Render (free, no card)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/adittaya/agentmesh)

Render runs the real backend on a stable `https://<service>.onrender.com` origin,
not a tunnel from your laptop. The included `Dockerfile` runs FastAPI **and** the
Node bridge in one free container; `render.yaml` is a one-click blueprint.

The production origin is private behind the Cloudflare Worker above. Open the
Cloudflare URL and create the owner account at `/signup` (sign-up closes after
the first account). Then use **Connections** to add Google Colab accounts and
GitHub tokens, and **MCP Connections** to add one profile per CodeSandbox
account. All provider secrets are encrypted in the database and never stored in
the repository or the blueprint.

1. Create a free Render account with GitHub (no payment details).
2. Click the button above, or **New → Blueprint** and connect this repository.
3. Set `DATABASE_URL` (Supabase/Neon session pooler) and the `SUPABASE_*`
   storage variables when prompted. Without them the service falls back to
   ephemeral SQLite and local files.
4. Copy `CONTROL_API_TOKEN` from the Render Environment tab. Provider credentials
   do not belong in environment variables.
5. Open the Cloudflare URL above, create the owner account, add connections, and
   use the API.

```bash
export SC_BASE='https://agentmesh-aoq.pages.dev'
export SC_TOKEN='the Render-generated API token'

curl -s "$SC_BASE/api/v1/sandboxes" -H "Authorization: Bearer $SC_TOKEN"
```

Free-tier behaviour: sleeps after 15 minutes idle (~1 minute cold start), 750
instance-hours/month, ephemeral filesystem. Profiles and uploads survive restarts
because they live in Supabase Postgres and a private Supabase Storage bucket. See
[`docs/HOSTING.md`](docs/HOSTING.md) for the full provider comparison and limits.

## Local HTTPS tunnel (no account, laptop must stay on)

`make https` starts the real FastAPI + Node bridge and exposes them through a free
Cloudflare quick tunnel. No Cloudflare account or payment details are needed, but
the process must keep running.

```bash
make https
```

It prints a public `https://*.trycloudflare.com` URL, a bearer token, and dashboard
credentials. The tunnel exists only while the process runs, and the URL changes on
each restart. Call it from curl:

```bash
export SC_BASE='https://your-tunnel.trycloudflare.com'
export SC_TOKEN='the-printed-token'

# Add a profile
curl -s -X POST "$SC_BASE/api/v1/sandboxes" \
  -H "Authorization: Bearer $SC_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"mybox","csb_sandbox_id":"gl24xk","csb_api_key":"csb_v1_..."}'

# List profiles
curl -s "$SC_BASE/api/v1/sandboxes" -H "Authorization: Bearer $SC_TOKEN"

# Run a command (use the profile id from the create/list response)
curl -s -X POST "$SC_BASE/api/v1/sandbox/PROFILE_ID/run" \
  -H "Authorization: Bearer $SC_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"command":"echo hello"}'
```

Python works the same way:

```python
import requests

base = "https://your-tunnel.trycloudflare.com"
headers = {"Authorization": "Bearer YOUR_TOKEN"}
print(requests.get(f"{base}/api/v1/sandboxes", headers=headers).json())
```

The script sets strong random secrets, enables API bearer auth, and protects the
dashboard with Basic auth. For a stable hostname, use a named Cloudflare tunnel or
any VPS; the app itself is unchanged.


## Features

- **Mobile-first dashboard** — a self-contained app shell with bottom navigation, fleet controls, live task polling, Fluent/Material-inspired light and dark themes with a saved theme toggle, and no Tailwind/HTMX/Alpine CDN dependency.
- **API keys & MCP** — generate scoped keys with 1-day, 1-week, 1-month, or never expiry; copy a tokenized `/agent.md` manifest URL; revoke instantly. Keys are stored as SHA-256 hashes plus an encrypted copy for URL regeneration.
- **Agent API** — list profiles, run shell/Python, read/write files, collect specs, check status, resume, hibernate.
- **Parallel orchestration** — round-robin or least-loaded scheduling across active sandboxes with `asyncio.gather` and bounded concurrency.
- **Auto-wake** — bridge reconnects hibernated sessions and retries once; FastAPI adds a second resume/retry layer.
- **File dropzone** — dashboard upload with 1-day, 1-week, 1-month, or never expiry; public link plus a copy-ready `curl` command; streamed uploads with a hard size cap, SHA-256, atomic move, hourly cleanup, and lazy expiry checks.
- **Website-managed authorization** — single-owner sign-up/login, multiple encrypted Colab and GitHub provider connections with an active selection, per-tool access toggles, hashed API keys, optional bearer auth, CSRF tokens, strict same-origin CSP/security headers, trusted proxy handling, and bridge shared secret.
- **Universal Package Downloader** — a modular plugin with `download_package`, `install_package`, `resolve_dependencies` and `get_package_status`. Detects APT/RPM/APK/pip/uv/npm/pnpm/Cargo targets, resolves dependencies, builds SHA-256-verified offline bundles, transfers them through the bridge in chunks, and requires explicit approval before privileged installation.
- **Project workspaces** — each project has its own connected accounts, active/default account, tool permissions, integration settings, API keys, sandboxes and files. Switch projects from the header, or address a workspace directly with URLs such as `/{project_id}/Collab/MCP` and `/{project_id}/GitHub/MCP`. Unprefixed MCP/API URLs keep using the `default` project.
- **Public friendly MCP URLs** — no bearer token required. Dedicated endpoints (`/{project_id}/Collab/MCP`, `/{project_id}/Sandbox/MCP`, `/{project_id}/Package/MCP`, `/{project_id}/GitHub/MCP`, `/{project_id}/UniversalAPI/MCP`) plus an all-in-one `/{project_id}/MCP` (alias `/{project_id}/UniversalMCP`) that routes every tool to its owning integration. Each call uses that project's active provider connection and is gated by integration and per-tool toggles; `tools/list` only shows enabled tools.
- **GitHub full control** — all official GitHub MCP tools plus REST-backed release, release asset, Actions artifact, repository archive and GitHub Package tools. Toolsets, read-only/lockdown/insiders headers and per-tool access are managed on the website; see `docs/GITHUB_CONTROL_REFERENCE.md`.
- **MCP-style guide** — `/agent.md` can be fetched with a generated token, and `/agent-guide` provides copy-paste prompts, tool schemas, and endpoint examples.

## Requirements

- Python 3.11+
- Node.js 20+
- A CodeSandbox account and API token (for real mode)
- SQLite (bundled with Python)

## Quickstart (mock mode, no CodeSandbox account)

```bash
cd /path/to/sandbox-commander
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

cd bridge
npm install
cd ..

cp .env.example .env
# Edit .env: set SECRET_KEY and BRIDGE_SHARED_SECRET.
# For a no-credentials demo, set MOCK_CODESANDBOX=true.
```

Generate secrets:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Start both processes (two terminals):

```bash
# Terminal 1 — Node bridge
cd bridge && npm start

# Terminal 2 — FastAPI
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

Open <http://127.0.0.1:8000/>. Add a sandbox with any display name, any sandbox ID, and any API key; in mock mode the bridge does not validate credentials.

For a one-command dev start:

```bash
make dev
```

## Production setup

1. Copy `.env.example` to `.env`.
2. Set a strong `SECRET_KEY`, `CONTROL_API_TOKEN`, and `BRIDGE_SHARED_SECRET`. Dashboard credentials are optional legacy fallback only.
3. Set `ENVIRONMENT=production`. The app refuses to start in production with weak/default secrets or a missing API token.
4. Set `PUBLIC_BASE_URL` to the external HTTPS URL and `COOKIE_SECURE=true`.
5. Set `MOCK_CODESANDBOX=false` and `BRIDGE_SHARED_SECRET` to the same value used by FastAPI.
6. Start the bridge and API behind a reverse proxy.

```bash
cd bridge
npm ci --omit=dev

cd ..
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers
```

Example systemd units and Nginx configuration are not bundled; add them under
[`deploy/`](deploy/) for your host. The repository ships the Cloudflare Worker
config in [`cloudflare/`](cloudflare/) and the static exporter.

### CodeSandbox IDs

The dashboard URL slug (`fast-water-gl24xk`) is **not** the API sandbox ID. Use the
short ID (`gl24xk`) returned by `GET /v1/sandboxes` through the SDK; the long slug
returns `sandbox_not_found` from CodeSandbox.


## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | dev value | Session signing, CSRF, Fernet key derivation |
| `CONTROL_API_TOKEN` | blank | Agent API bearer token; required in production |
| `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD` | blank | Optional legacy dashboard HTTP Basic fallback; provider credentials are managed in the website |
| `PUBLIC_BASE_URL` | blank | External URL used in generated links |
| `COOKIE_SECURE` | `false` | Secure session cookie |
| `TRUST_PROXY_HEADERS` | `true` | Honor `X-Forwarded-*` from trusted peers |
| `TRUSTED_PROXY_HOSTS` | `127.0.0.1,::1` | Comma-separated trusted proxy addresses |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/sandbox_commander.db` | Async SQLAlchemy URL (Supabase/Neon session pooler on port 5432) |
| `STORAGE_DIR` | `./storage/drops` | Local uploaded-artifact storage (ignored when Supabase is configured) |
| `SUPABASE_URL` | blank | Supabase project URL, e.g. `https://<ref>.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | blank | Server-only key; enables private Supabase Storage uploads |
| `SUPABASE_STORAGE_BUCKET` | `agent-files` | Private bucket created automatically at startup |
| `MAX_UPLOAD_BYTES` | `2147483648` | Per-file upload cap (set `52428800` on Supabase free) |
| `FILE_TTL_DAYS` | `7` | Artifact retention |
| `CLEANUP_ENABLED` | `true` | Run the in-process cleanup worker |
| `CLEANUP_INTERVAL_SECONDS` | `3600` | Cleanup frequency |
| `BRIDGE_URL` | `http://127.0.0.1:8787` | Node bridge base URL |
| `BRIDGE_SHARED_SECRET` | dev value | Shared secret for `X-Bridge-Secret` |
| `BRIDGE_TIMEOUT_SECONDS` | `180` | Default bridge read timeout |
| `BRIDGE_HOST` / `BRIDGE_PORT` | `127.0.0.1` / `8787` | Bridge bind address |
| `MOCK_CODESANDBOX` | `false` | Simulate CodeSandbox locally |
| `BRIDGE_SESSION_IDLE_MS` | `600000` | Evict idle SDK sessions |
| `BRIDGE_MAX_SESSIONS` | `50` | SDK session cache limit |
| `BRIDGE_JSON_LIMIT` | `32mb` | Express JSON body cap |
| `BRIDGE_MAX_OUTPUT_BYTES` | `4194304` | Captured stdout/stderr cap per stream |

## Using the API

See [`AGENT.md`](AGENT.md) for the complete guide, MCP tool definitions, and examples. The short version:

```bash
export SC_BASE=http://127.0.0.1:8000
export SC_TOKEN=your-control-api-token

curl -s "$SC_BASE/api/v1/sandboxes" -H "Authorization: Bearer $SC_TOKEN"

curl -s -X POST "$SC_BASE/api/v1/sandbox/PROFILE_ID/run" \
  -H "Authorization: Bearer $SC_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"command":"python3 -c \"print(42)\"","cwd":"/project/sandbox"}'
```

## Dashboard

- `/` — fleet controls, system status, live task stream, and quick actions.
- `/keys` — generate, copy, and revoke API keys with an expiry.
- `/mcp` — generate a tokenized `/agent.md` URL, or rebuild one from an existing key.
- `/files` — upload a file, choose retention, copy the public link or `curl` command.
- `/agent-guide` — human-readable playbook with copy buttons.
- `/agent.md` — machine-readable markdown guide; add `?token=<key>` to embed a generated key.
- `/docs` — OpenAPI/Swagger UI.
- `/healthz` — public readiness (database + bridge).

## File dropzone

```bash
curl -s -X POST "$SC_BASE/api/v1/agent/upload" \
  -H "Authorization: Bearer $SC_TOKEN" \
  -F "file=@./output.zip" \
  -F "expires_in=7d"
```

The optional `expires_in` field accepts `1d`, `7d`, `30d`, or `never` (default: the configured `FILE_TTL_DAYS`). The response contains `download_url`, `sha256`, `expires_at`, and `expires_in_days` (`null` for never). Downloads are public and require no auth. The cleanup worker removes expired files hourly; `scripts/cleanup.py` runs the same cleanup on demand.

## Tests

```bash
make test    # 269 pytest tests (temp SQLite + fake bridge)
make lint    # Ruff
make e2e     # real Node bridge in mock mode, 20 API checks
make mcp-e2e # live production MCP artifact E2E (direct Tigris PUT/GET, SHA-256)
make https   # real API on a public HTTPS URL (free Cloudflare quick tunnel)
```

The pytest suite uses a temporary SQLite database and a fake bridge, so it does not
need CodeSandbox credentials or a running Node process. CI
([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs Ruff, pytest, and a
Node syntax check on every push and pull request.

### Real production test

`scripts/production_test.py` exercises the full stack against a live CodeSandbox.
Credentials are read from the environment only and are never written to disk or
printed:

```bash
CSB_API_KEY=... CSB_SANDBOX_ID=gl24xk \
  PROD_BRIDGE_SECRET=... .venv/bin/python scripts/production_test.py
```

Result on 2026-11-10: authentication, sandbox discovery, profile creation, status,
and error mapping all worked against the real API. VM start/execute/write/specs
were refused by CodeSandbox with `Your workspace has been frozen. Please upgrade
or increase your spending limit.` — an account-side limit, not an application
failure. Unfreeze/upgrade the CodeSandbox workspace and re-run the command.

## Project layout

```
app/
  main.py                 FastAPI app, lifespan, health, error handlers
  config.py               Environment settings + production validation
  database.py             Async engine, WAL pragmas, sessions
  models.py               SandboxProfile, AgentFile, ApiKey, TaskRun, PackagePlan
  schemas.py              Pydantic request/response models
  features/packages/      Universal Package Downloader plugin (detection, bundles, transfer, service)
  security.py             Fernet, hashed keys, bearer/basic auth, CSRF
  middleware.py           Trusted proxy headers
  agent_prompt.py         Copy-paste prompt generator
  templating.py           Jinja environment, filters, flash messages
  routers/
    api.py                Sandbox execution API
    orchestrate.py        Parallel fan-out
    agent_files.py        Upload/list/delete/public download
    dashboard.py          UI, CRUD, keys, MCP URL, files, /agent.md
    integrations.py       Integration registry, tools, Colab/API/GitHub/package APIs
    mcp_public.py         Public JSON-RPC MCP endpoints (dedicated + all-in-one /MCP)
  features/packages/
    router.py             Package tool endpoints (/api/v1/packages)
  services/
    api_keys.py           Key generation, expiry, revocation, MCP URLs
    bridge.py             httpx bridge client + auto-wake
    execution.py          Task tracking + shared execution wrapper
    files.py              Streaming storage, links, expiry, cleanup
  templates/              Mobile app shell, keys, MCP, files, guide
  static/                 Local CSS and JS (no CDN dependency)
bridge/
  src/server.js           Express bridge, auth, error mapping
  src/codesandbox.js      SDK sessions, commands, fs, specs, auto-resume
  src/mock.js             In-memory simulator
  src/config.js           Bridge env config
  src/errors.js           Error classification
deploy/hosting/demo.js   Client-side shim for the static Firebase preview
scripts/                  Dev start, cleanup, E2E smoke, static export, HTTPS tunnel, production test, Postgres->D1 migration, production MCP E2E
tests/                    Pytest suite (269 tests)
worker/                   Cloudflare Worker scaffold + D1 migrations + migration docs
firebase.json             Firebase Hosting config (public: dist/)
render.yaml               Render free Docker blueprint (single container)
Dockerfile                FastAPI + Node bridge production image
docs/DOCUMENTARY.md       Full project documentary and feature catalogue
docs/HOSTING.md           Free-provider research and limits
dist/                     Generated static demo (gitignored)
AGENT.md                  Full agent/MCP guide
```

## Security notes

- Never expose the bridge port publicly. It is an internal credential-bearing service.
- Use HTTPS in production and set `COOKIE_SECURE=true`.
- Rotate `CONTROL_API_TOKEN` and `BRIDGE_SHARED_SECRET` like any other secret.
- Rotating `SECRET_KEY` makes existing encrypted CodeSandbox keys unreadable. Re-enter them from the dashboard.
- Public download links are bearer capabilities. Do not post them in public channels unless that is intended.
- The dashboard renders commands and outputs; do not run untrusted prompts against a production control plane without review.

## License

Private project. Add a license before distributing.
