# Sandbox Commander

A production-oriented control plane for managing multiple CodeSandbox devboxes on behalf of AI agents.

It combines a FastAPI control plane, an async SQLite database, a local Node.js bridge built on `@codesandbox/sdk`, a server-rendered dashboard, parallel orchestration, automatic wake-up of hibernated sandboxes, and a tokenized 7-day file dropzone.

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

## Live demo (no billing required)

**https://sandbox-commander-9f3a.web.app**

Firebase Hosting's free Spark tier serves a static, fully styled snapshot of the real
Jinja templates. It is interactive (modals, simulated add/edit/delete) but has no
backend: the real FastAPI + Node bridge still run locally via `make dev`. Cloud Run,
Cloud Functions, and Cloud Build all require a Firebase billing account, so the
hosted copy is intentionally static. Rebuild and redeploy with:

```bash
make demo             # render dist/ from the real templates
make deploy-hosting   # firebase deploy --only hosting
```

## Permanent HTTPS on Render (free, no card)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/adittaya/sandbox-commander)

Render runs the real backend on a stable `https://<service>.onrender.com` URL,
not a tunnel from your laptop. The included `Dockerfile` runs FastAPI **and** the
Node bridge in one free container; `render.yaml` is a one-click blueprint.

The production instance is **<https://sandbox-commander.onrender.com>**. Sign in
with `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD`, then add one profile per
CodeSandbox account from the dashboard. CodeSandbox API keys are encrypted in the
database and never stored in the repository or the blueprint.

1. Create a free Render account with GitHub (no payment details).
2. Click the button above, or **New → Blueprint** and connect this repository.
3. Set `DATABASE_URL` (Supabase/Neon session pooler) and the `SUPABASE_*`
   storage variables when prompted. Without them the service falls back to
   ephemeral SQLite and local files.
4. Copy `CONTROL_API_TOKEN` and `DASHBOARD_PASSWORD` from the Render Environment tab.
5. Open the service URL, add a sandbox account, and use the API.

```bash
export SC_BASE='https://sandbox-commander.onrender.com'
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

- **Dashboard** — add, edit, delete, refresh, wake, and hibernate sandbox profiles; live task stream via HTMX; artifact list; copy-to-clipboard agent prompt.
- **Agent API** — list profiles, run shell/Python, read/write files, collect specs, check status, resume, hibernate.
- **Parallel orchestration** — round-robin or least-loaded scheduling across active sandboxes with `asyncio.gather` and bounded concurrency.
- **Auto-wake** — bridge reconnects hibernated sessions and retries once; FastAPI adds a second resume/retry layer.
- **File dropzone** — streamed uploads with a hard size cap, SHA-256, atomic move, unguessable public links, 7-day TTL, hourly cleanup worker, lazy expiry checks.
- **Security** — encrypted credentials, optional bearer auth, optional dashboard Basic auth, CSRF tokens, CSP/security headers, trusted proxy handling, bridge shared secret.
- **MCP-style guide** — `/agent.md` and `/agent-guide` provide copy-paste prompts, tool schemas, and endpoint examples.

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
2. Set a strong `SECRET_KEY`, `CONTROL_API_TOKEN`, `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD`, and `BRIDGE_SHARED_SECRET`.
3. Set `ENVIRONMENT=production`. The app refuses to start in production with weak/default secrets or missing auth.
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
[`deploy/`](deploy/) for your host. The repository ships the Firebase Hosting demo
config ([`firebase.json`](firebase.json)) and the static exporter.

### CodeSandbox IDs

The dashboard URL slug (`fast-water-gl24xk`) is **not** the API sandbox ID. Use the
short ID (`gl24xk`) returned by `GET /v1/sandboxes` through the SDK; the long slug
returns `sandbox_not_found` from CodeSandbox.


## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | dev value | Session signing, CSRF, Fernet key derivation |
| `CONTROL_API_TOKEN` | blank | Agent API bearer token; required in production |
| `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD` | blank | Optional dashboard HTTP Basic auth |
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

- `/` — fleet, live tasks, dropzone, copy agent prompt.
- `/agent-guide` — full human-readable playbook with copy buttons.
- `/agent.md` — machine-readable markdown guide.
- `/docs` — OpenAPI/Swagger UI.
- `/healthz` — public readiness (database + bridge).

## File dropzone

```bash
curl -s -X POST "$SC_BASE/api/v1/agent/upload" \
  -H "Authorization: Bearer $SC_TOKEN" \
  -F "file=@./output.zip"
```

The response contains `download_url`, `sha256`, and `expires_at`. Downloads are public and require no auth. The cleanup worker removes expired files hourly; `scripts/cleanup.py` runs the same cleanup on demand.

## Tests

```bash
make test    # 29 pytest tests (temp SQLite + fake bridge)
make lint    # Ruff
make e2e     # real Node bridge in mock mode, 20 API checks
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
  models.py               SandboxProfile, AgentFile, TaskRun
  schemas.py              Pydantic request/response models
  security.py             Fernet, bearer/basic auth, CSRF
  middleware.py           Trusted proxy headers
  agent_prompt.py         Copy-paste prompt generator
  templating.py           Jinja environment, filters, flash messages
  routers/
    api.py                Sandbox execution API
    orchestrate.py        Parallel fan-out
    agent_files.py        Upload/list/delete/public download
    dashboard.py          Human UI, CRUD, HTMX partials, /agent.md
  services/
    bridge.py             httpx bridge client + auto-wake
    execution.py          Task tracking + shared execution wrapper
    files.py              Streaming storage, links, TTL cleanup
  templates/              Jinja2 dashboard and guide
  static/                 CSS, JS, favicon
bridge/
  src/server.js           Express bridge, auth, error mapping
  src/codesandbox.js      SDK sessions, commands, fs, specs, auto-resume
  src/mock.js             In-memory simulator
  src/config.js           Bridge env config
  src/errors.js           Error classification
deploy/hosting/demo.js   Client-side shim for the static Firebase preview
scripts/                  Dev start, cleanup, E2E smoke, static export, HTTPS tunnel, production test
tests/                    Pytest suite (29 tests)
firebase.json             Firebase Hosting config (public: dist/)
render.yaml               Render free Docker blueprint (single container)
Dockerfile                FastAPI + Node bridge production image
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
