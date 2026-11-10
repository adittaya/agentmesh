# Sandbox Commander — Memory Context

## Project Overview

Sandbox Commander is a production-ready FastAPI application that manages multiple CodeSandbox devboxes for AI agents. It provides a mobile-first dashboard, Node.js bridge, parallel orchestration, auto-wake, generated API keys, tokenized MCP manifests, and a configurable-retention public file dropzone.

The project is now **complete** with all core features implemented, tested, and deployed to a private GitHub repository.

## Current state snapshot (2026-11-10)

- **UI/UX:** Mobile-first dark app shell with bottom navigation, local CSS/JS, and no
  Tailwind/HTMX/Alpine CDN dependency. Includes `/keys`, `/mcp`, `/files`, and
  `/agent-guide` screens. Screenshots in `screenshots/` may predate the rebuild; a fresh
  390px visual audit has not been run since the new shell landed.
- **Permanent HTTPS (no billing):** Live at <https://sandbox-commander.onrender.com>.
  Render free Docker blueprint (`render.yaml` + `Dockerfile`) runs FastAPI and the
  Node bridge in one container. No card required; sleeps after 15 min idle.
  Previously verified live: health, Supabase DB, profile create/list/delete, and
  upload/download/delete. The new API-key, MCP, and mobile UI work is verified locally
  only; it has not been redeployed.
- **Local HTTPS fallback:** `make https` uses a Cloudflare quick tunnel; requires the
  laptop to stay on. Verified create/run/specs/delete over the public URL.
- **Persistence:** Supabase Postgres via the IPv4 session pooler (`DATABASE_URL`,
  asyncpg normalisation) and private Supabase Storage (`agent-files` bucket) for
  uploads. The bucket is created on startup; downloads use short-lived signed URLs.
  No `SEED_CSB_*` variables are configured; accounts are added via the website/API.
- **Hosted demo:** <https://sandbox-commander-9f3a.web.app> — Firebase Hosting
  (Spark/free tier), static snapshot only. The real backend is Render.
- **Tests:** 37 pytest tests (`tests/`), all passing. 20/20 Node-bridge E2E checks
  (`scripts/e2e_smoke.py`), Ruff clean.
- **CI:** `.github/workflows/ci.yml` runs Ruff, pytest, and bridge syntax checks.
- **Production test:** `scripts/production_test.py` reached the real CodeSandbox API.
  Auth, sandbox listing, profile creation, status, and error mapping passed.
  VM start was blocked upstream by CodeSandbox:
  `Your workspace has been frozen. Please upgrade or increase your spending limit.`
  That is an account limit; unfreeze/upgrade and re-run.
- **Sandbox ID gotcha:** the dashboard slug is not the API ID; use the proper ID format.
- **Security fix:** production now rejects placeholder `SECRET_KEY` and
  `BRIDGE_SHARED_SECRET` values (`change-me`, `dev-insecure`, `example-secret`).

---

## What Has Been Done (as of 2026-11-10)

### Core Application
- ✅ **FastAPI app** (`app/main.py`) — lifespan, middleware, health checks, exception handlers, router registration
- ✅ **Configuration** (`app/config.py`) — environment settings, production validation, security warnings, trusted proxy handling
- ✅ **SQLAlchemy models** (`app/models.py`) — `SandboxProfile`, `AgentFile`, `ApiKey`, `TaskRun` with async support and WAL mode
- ✅ **Async SQLite engine** (`app/database.py`) — connection pooling, WAL pragmas, session management

### API Routes
- ✅ **Sandbox execution API** (`app/routers/api.py`) — run/fs/write/fs/read/specs/status/resume/hibernate endpoints
- ✅ **Generated API keys** — dashboard-created keys with 1d/7d/30d/never expiry,
  SHA-256 auth, encrypted URL recovery, and revocation (`app/services/api_keys.py`)
- ✅ **Tokenized `/agent.md`** — generated MCP manifest URL embeds the key; invalid,
  expired, or revoked tokens return 401
- ✅ **Parallel orchestration** (`app/routers/orchestrate.py`) — `asyncio.gather` with round-robin/least-loaded scheduling
- ✅ **Agent file dropzone** (`app/routers/agent_files.py`) — streamed upload, tokenized public download, 1d/7d/30d/never retention, lazy expiry
- ✅ **Dashboard** (`app/routers/dashboard.py`) — add/edit/delete sandboxes, live polling partials, keys, MCP URL generation, file upload, agent guide, `/agent.md` route
- ✅ **Agent prompt** (`app/agent_prompt.py`) — full copy-paste system prompt with tool definitions

### Bridge (Node.js)
- ✅ **Express bridge** (`bridge/src/server.js`) — `X-Bridge-Secret` auth, error mapping, graceful shutdown
- ✅ **CodeSandbox SDK operations** (`bridge/src/codesandbox.js`) — execute, fs/write, fs/read, specs, status, resume, hibernate, session cache, auto-resume
- ✅ **Mock mode** (`bridge/src/mock.js`) — local testing without CodeSandbox credentials
- ✅ **Error classification** (`bridge/src/errors.js`) — sandbox_suspended, codesandbox_auth_failed, file_not_found, bridge_unavailable

### Templates & Frontend
- ✅ **Base layout** (`templates/base.html`) — mobile app shell, desktop nav, bottom nav, toasts, skip link, local CSS/JS, no CDN
- ✅ **Dashboard UI** (`templates/dashboard.html`) — fleet cards, quick actions, system status, live task stream, add/edit/delete panels
- ✅ **Keys UI** (`templates/keys.html`) — create, copy, expire, and revoke API keys
- ✅ **MCP UI** (`templates/mcp.html`) — create a tokenized URL or rebuild one from an existing token
- ✅ **Files UI** (`templates/files.html`) — upload, choose retention, copy link or `curl` command
- ✅ **Agent guide** (`templates/agent_guide.html`) — full playbook with tool schemas, MCP definitions, copy prompt
- ✅ **Partial templates** — tasks, system-status
- ✅ **SVG icons** (`templates/macros/icons.html`) — reusable icon set
- ✅ **Static assets** — CSS (`static/css/app.css`), dependency-free JS (`static/js/app.js`), favicon

### Security & Operations
- ✅ **Fernet encryption** of CodeSandbox API keys (`app/security.py`)
- ✅ **Bearer auth** for agent API — static `CONTROL_API_TOKEN` or a generated, non-revoked, non-expired DB key (`app/security.py` — `require_api_token`)
- ✅ **Optional dashboard Basic auth** (`app/security.py` — `require_dashboard_auth`)
- ✅ **CSRF protection** with tokens (`app/security.py`)
- ✅ **Trusted proxy middleware** (`app/middleware.py`) — X-Forwarded-Proto/Host/For handling
- ✅ **Security headers** — strict same-origin CSP, X-Content-Type-Options, X-Frame-Options, Referrer-Policy, HSTS when HTTPS
- ✅ **Production validation** — strong SECRET_KEY, CONTROL_API_TOKEN, BRIDGE_SHARED_SECRET required
- ✅ **Cleanup worker** — hourly purge of expired artifacts (configurable 1d/7d/30d/never retention)
- ✅ **CLI cleanup** (`scripts/cleanup.py`) — manual purge trigger

### Documentation
- ✅ **`AGENT.md`** — full MCP-style API guide with tool definitions, endpoint map, error contract, auto-wake semantics, configurable upload retention, and dynamic `{BASE_URL}` placeholders.
- ✅ **`README.md`** — setup instructions, quickstart, production deployment, environment variables, project layout
- ✅ **`Makefile`** — `install`, `dev`, `bridge`, `api`, `test`, `cleanup` targets
- ✅ **`scripts/dev.sh`** — one-command dev start with auto-generated secrets and bridge wait
- ✅ **`scripts/cleanup.py`** — CLI utility for manual file purge
- ✅ **Static site export** (`scripts/export_static.py`) — generates Firebase-compatible dist/ with embedded shim

### Verification
- ✅ All Python modules compile without errors
- ✅ `node --check` passes on all bridge source files
- ✅ Dashboard, keys, MCP, files, and guide render correctly with TestClient
- ✅ `/agent.md` returns the full guide and embeds valid generated tokens; bad tokens return 401
- ✅ Dashboard partials poll via same-origin `fetch` (no HTMX dependency)
- ✅ Bridge mock mode tested and functional
- ✅ All 37 pytest tests pass

---

## Repository Structure

```
sandbox-commander/
├ app/                          # FastAPI control plane
│   ├── main.py                   # App entrypoint
│   ├── config.py                 # Environment + prod validation
│   ├── models.py                 # SQLAlchemy models
│   ├── schemas.py                # Pydantic request/response models
│   ├── security.py               # Auth, encryption, CSRF
│   ├── middleware.py             # Trusted proxy headers
│   ├── agent_prompt.py           # Copy-paste system prompt
│   ├── database.py               # Async engine + WAL
│   ├── templating.py             # Jinja environment + helpers
│   ├── routers/                  # API routes
│   │   ├── api.py                # Sandbox execution
│   │   ├── orchestrate.py        # Parallel fan-out
│   │   ├── agent_files.py        # Upload/list/delete
│   │   └── dashboard.py          # Human UI + CRUD
│   └── services/                 # Business logic
│       ├── api_keys.py           # Key generation, expiry, revocation, MCP URLs
│       ├── bridge.py             # httpx bridge client
│       ├── execution.py          # Task tracking wrapper
│       └── files.py              # Streaming storage + expiry
├ bridge/                       # Node.js CodeSandbox SDK bridge
│   ├── src/                      # server.js, codesandbox.js, mock.js, errors.js, config.js
│   └── package.json + package-lock.json
├ AGENT.md                      # Full MCP-style API guide (dynamic BASE_URL placeholders)
├ README.md                     # Setup + deployment instructions
├ Makefile                      # Build/test/dev targets
├ scripts/                      # dev.sh, cleanup.py, e2e_smoke.py, export_static.py, production_test.py
├ tests/                        # 37 pytest tests + fake bridge fixture
├ .github/workflows/ci.yml      # Ruff + pytest + Node syntax
├ deploy/hosting/demo.js        # Static Firebase demo shim (references Render URL)
├ firebase.json / .firebaserc   # Firebase Hosting config
├ dist/                         # Generated static demo (gitignored)
├ screenshots/                  # Mobile + desktop browser audit captures
├ data/                         # SQLite database (on runtime)
└── storage/                      # Uploaded artifact drops
```

---

## What's Next (Priority Order)

### 1. Production Hardening (critical before any public exposure)
- ✅ Set `SECRET_KEY` to a 48-character random value (already in `.env.example`)
- ✅ Set `CONTROL_API_TOKEN` to a strong token (required in production validation)
- ✅ Set `DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD` or leave blank for dev
- ✅ Set `BRIDGE_SHARED_SECRET` to a 32+ character random value — must match between FastAPI and bridge
- ✅ Set `PUBLIC_BASE_URL` to the external HTTPS domain
- ✅ Set `COOKIE_SECURE=true` when behind HTTPS
- ✅ Set `ENVIRONMENT=production` — app refuses to start with weak defaults
- ⬜ Rotate secrets regularly; note that rotating `SECRET_KEY` invalidates encrypted CodeSandbox keys

### 2. Node Bridge Deployment
- ⬜ Run `npm ci --omit=dev` in `bridge/` for production (no dev dependencies)
- ⬜ Bind bridge to internal interface only (default `127.0.0.1:8787`)
- ⬜ Deploy behind reverse proxy (Nginx) with WebSocket support if needed
- ⬜ Set `MOCK_CODESANDBOX=false` in production

### 3. Reverse Proxy (Nginx/Cloudflare)
- ⬜ Terminate TLS at the proxy
- ⬜ Set `X-Forwarded-Proto` header; add proxy IP to `TRUSTED_PROXY_HOSTS`
- ⬜ Configure rate limiting, timeouts appropriate for long-running commands
- ⬜ Optional: integrate with existing infrastructure auth

### 4. Testing & CI
- ✅ 37 pytest tests with temp SQLite + fake bridge
- ✅ `scripts/e2e_smoke.py` against the real Node bridge in mock mode (20/20)
- ✅ GitHub Actions CI: Ruff, pytest, Node syntax check
- ✅ `scripts/production_test.py` for live CodeSandbox runs
- ⬜ Add pre-commit hooks (ruff, black, pyupgrade)
- ⬜ Add browser E2E to CI (Puppeteer/Playwright)

### 5. Feature Gaps (nice-to-have)
- ⬜ **Docker** + `docker-compose.yml` for full-stack local dev (README no longer claims these exist)
- ⬜ **Systemd** service files for bridge + FastAPI
- ⬜ **Wiki** on GitHub for additional docs
- ⬜ **Discussions** category for agent-community Q&A
- ⬜ **Release pipeline** with Git tags and changelog

### 6. Known Limitations
- Firebase Hosting is a static demo only: Spark/free tier cannot run Cloud Run, and no billing account is linked
- CodeSandbox workspace is currently frozen upstream; real VM commands fail until it is unfrozen
- SQLite does not scale to high-concurrency write patterns; consider PostgreSQL for multi-tenant production
- No built-in user management beyond optional HTTP Basic auth
- Bridge is a single point of failure — consider multiple bridge instances behind a load balancer
- No native MCP stdio/streamable-transport support (MCP-style REST only; see `AGENT.md` for adapter sketch)

---

## Quick Reference Commands

```bash
# Initialize dev environment
cd sandbox-commander
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
cd bridge && npm install

# Start dev (one command)
make dev    # or: bash scripts/dev.sh

# Start components separately
# Terminal 1: cd bridge && npm start
# Terminal 2: .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload

# Test suite
.venv/bin/pytest -v

# Manual cleanup
.venv/bin/python scripts/cleanup.py

# Purge expired artifacts manually
# (handled automatically by cleanup worker, but available CLI)
```

---

## git / GitHub Status

- ✅ Local repo initialized with `git init`; original 2 commits on `main`
- ✅ Remote configured: `https://github.com/adittaya/sandbox-commander`
- ✅ UI, tests, CI, Firebase demo, Render deployment, Supabase persistence/storage committed through `f40f470` and pushed to `main`
- ✅ `.gitignore` excludes `.venv/`, `*.db*`, `data/*`, `storage/drops/*`, `bridge/node_modules/`, `dist/`

- **Recent changes committed:**
  - `AGENT.md` — URLs updated from `example.com` to `https://sandbox-commander.onrender.com`
  - `app/templates/dashboard.html` — Expiration and dropzone notes added
  - `app/schemas.py` — `spec_tier` field added to request models
  - `dist/` — Regenerated static demo with updated templates
  - Firebase deployed to `https://sandbox-commander-9f3a.web.app`

- *Memory context updated 2026-11-10. The backend is live on Render at https://sandbox-commander.onrender.com with Supabase Postgres and Supabase Storage, verified end-to-end. Real CodeSandbox VM start is still blocked by an upstream workspace freeze until the account is unfrozen.*

---

## Update (2026-11-10 — Cloudflare front door)

- **Public app:** `https://sandbox-commander.pages.dev` (Cloudflare Pages, same-origin reverse proxy to Render). Fallback: `https://sandbox-commander.adityazyrogami.workers.dev`.
- **Render origin:** `https://sandbox-commander.onrender.com` is now hidden from UI/generated links; stored only as `BACKEND_ORIGIN` in Cloudflare.
- **Firebase static preview:** project `sandbox-commander-9f3a` scheduled for deletion (`DELETE_REQUESTED`); old URL may still serve until deletion completes. `.firebaserc` removed.
- **Cloudflare cleanup:** old Pages projects `droidnova-user` and `droidnova-admin` deleted; only `sandbox-commander` Pages project and `sandbox-commander` Worker remain.
- **Dashboard login:** username `commander`, password from `DASHBOARD_PASSWORD` in `.env.render`.
- **Known limitation:** Render origin is still directly reachable if its hostname is known; Cloudflare is a proxy, not a network firewall.
- **Memory/context files and code are updated locally but not yet committed or pushed.**

## Update (2026-11-10 — API-key-only sandbox profiles)

- Sandbox profiles can now be created with only a CodeSandbox API key.
- The CodeSandbox sandbox ID is auto-created by the bridge when omitted.
- Dashboard and `/api/v1/sandboxes` both support omitting `csb_sandbox_id`.
- Bridge gained `POST /v1/sandboxes` and `createSandbox()` using `sdk.sandboxes.create()`.
- All 37 tests pass.

## Update (2026-11-10 — machine selection and creation diagnostics)

- Sandbox creation now supports a CodeSandbox **VM tier**: Pico, Nano, Micro,
  Small, Medium, Large, XLarge. Default is **Micro** (4 CPU / 8 GiB RAM).
- Dashboard add/edit forms show the tier and its specs; the bridge passes
  `vmTier` to `sdk.sandboxes.create()`.
- `/api/v1/sandboxes` accepts optional `vm_tier` and normalises the value.
- Creation failures now surface the real bridge error plus a hint to enable all
  API-token scopes (including `sandbox:create`) and use a workspace token.
- Command timeout limit raised from 900 s to 1800 s (30 min) to match the bridge.
- Parallel orchestration already exists in `app/routers/orchestrate.py` and is
  unchanged; auto-created profiles use it automatically.
- 40 tests pass.
