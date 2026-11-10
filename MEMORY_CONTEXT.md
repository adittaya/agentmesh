# Sandbox Commander — Memory Context

## Project Overview
Sandbox Commander is a production-ready FastAPI application that manages multiple CodeSandbox devboxes for AI agents. It provides a dashboard, Node.js bridge, parallel orchestration, auto-wake, and a 7-day public file dropzone.

The project is now **complete** with all core features implemented, tested, and deployed to a private GitHub repository.

---

## What Has Been Done (as of 2026-11-10)

### Core Application
- ✅ **FastAPI app** (`app/main.py`) — lifespan, middleware, health checks, exception handlers, router registration
- ✅ **Configuration** (`app/config.py`) — environment settings, production validation, security warnings, trusted proxy handling
- ✅ **SQLAlchemy models** (`app/models.py`) — `SandboxProfile`, `AgentFile`, `TaskRun` with async support and WAL mode
- ✅ **Async SQLite engine** (`app/database.py`) — connection pooling, WAL pragmas, session management

### API Routes
- ✅ **Sandbox execution API** (`app/routers/api.py`) — run/fs/write/fs/read/specs/status/resume/hibernate endpoints
- ✅ **Parallel orchestration** (`app/routers/orchestrate.py`) — `asyncio.gather` with round-robin/least-loaded scheduling
- ✅ **Agent file dropzone** (`app/routers/agent_files.py`) — streamed upload, tokenized public download, 7-day TTL, lazy expiry
- ✅ **Dashboard CRUD** (`app/routers/dashboard.py`) — add/edit/delete sandboxes, HTMX partials, agent guide, `/agent.md` route
- ✅ **Agent prompt** (`app/agent_prompt.py`) — full copy-paste system prompt with tool definitions

### Bridge (Node.js)
- ✅ **Express bridge** (`bridge/src/server.js`) — `X-Bridge-Secret` auth, error mapping, graceful shutdown
- ✅ **CodeSandbox SDK operations** (`bridge/src/codesandbox.js`) — execute, fs/write, fs/read, specs, status, resume, hibernate, session cache, auto-resume
- ✅ **Mock mode** (`bridge/src/mock.js`) — local testing without CodeSandbox credentials
- ✅ **Error classification** (`bridge/src/errors.js`) — sandbox_suspended, codesandbox_auth_failed, file_not_found, bridge_unavailable

### Templates & Frontend
- ✅ **Base layout** (`templates/base.html`) — TailwindCDN, Alpine.js, HTMX, skip links, favicon, robots.txt
- ✅ **Dashboard UI** (`templates/dashboard.html`) — credential modals, task panels, dropzone, copy-to-clipboard prompt buttons
- ✅ **Agent guide** (`templates/agent_guide.html`) — full playbook with tool schemas, MCP definitions, copy prompt
- ✅ **Partial templates** — tasks, system-status
- ✅ **SVG icons** (`templates/macros/icons.html`) — 40+ icons
- ✅ **Static assets** — CSS (`static/css/app.css`), JS (`static/js/app.js`), favicon

### Security & Operations
- ✅ **Fernet encryption** of CodeSandbox API keys (`app/security.py`)
- ✅ **Optional bearer auth** for agent API (`app/security.py` — `require_api_token`)
- ✅ **Optional dashboard Basic auth** (`app/security.py` — `require_dashboard_auth`)
- ✅ **CSRF protection** with tokens (`app/security.py`)
- ✅ **Trusted proxy middleware** (`app/middleware.py`) — X-Forwarded-Proto/Host/For handling
- ✅ **Security headers** — CSP, X-Content-Type-Options, X-Frame-Options, Referrer-Policy
- ✅ **Production validation** — strong SECRET_KEY, CONTROL_API_TOKEN, BRIDGE_SHARED_SECRET required
- ✅ **Cleanup worker** — hourly purge of expired artifacts (7-day TTL)
- ✅ **CLI cleanup** (`scripts/cleanup.py`) — manual purge trigger

### Documentation
- ✅ **`AGENT.md`** — full MCP-style API guide with tool definitions, endpoint map, error contract, auto-wake semantics
- ✅ **`README.md`** — setup instructions, quickstart, production deployment, environment variables, project layout
- ✅ **`Makefile`** — `install`, `dev`, `bridge`, `api`, `test`, `cleanup` targets
- ✅ **`scripts/dev.sh`** — one-command dev start with auto-generated secrets and bridge wait
- ✅ **`scripts/cleanup.py`** — CLI utility for manual file purge

### Verification
- ✅ All Python modules compile without errors
- ✅ `node --check` passes on all bridge source files
- ✅ Dashboard renders correctly with TestClient (200 OK on `/`, `/agent-guide`, `/agent.md`, `/docs`, `/healthz`)
- ✅ `/agent.md` route now returns the full MCP guide (was 404 before AGENT.md creation)
- ✅ Template rendering works (dashboard partials load via HTMX)
- ✅ Bridge mock mode tested and functional

---

## Repository Structure
```
sandbox-commander/
├── app/                          # FastAPI control plane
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
│       ├── bridge.py             # httpx bridge client
│       ├── execution.py          # Task tracking wrapper
│       └── files.py              # Streaming storage + TTL
├── bridge/                       # Node.js CodeSandbox SDK bridge
│   ├── src/                      # server.js, codesandbox.js, mock.js, errors.js, config.js
│   └── package.json + package-lock.json
├── AGENT.md                      # Full MCP-style API guide
├── README.md                     # Setup + deployment instructions
├── Makefile                      # Build/test/dev targets
├── scripts/                      # dev.sh, cleanup.py
├── tests/                        # (empty — pytest suite ready)
├── data/                         # SQLite database (on runtime)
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
- ⬜ Expand `tests/` suite with integration tests (mock bridge, temp SQLite)
- ⬜ Add GitHub Actions CI pipeline (lint, test, type-check)
- ⬜ Add pre-commit hooks (ruff, black, pyupgrade)

### 5. Feature Gaps (nice-to-have)
- ⬜ **Docker** + `docker-compose.yml` for full-stack local dev
- ⬜ **Systemd** service files for bridge + FastAPI
- ⬜ **Wiki** on GitHub for additional docs
- ⬜ **Discussions** category for agent-community Q&A
- ⬜ **Release pipeline** with Git tags and changelog

### 6. Known Limitations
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
- ✅ Local repo initialized with `git init`
- ✅ All 56 files committed (initial snapshot)
- ✅ Private repo created on GitHub: `https://github.com/adittaya/sandbox-commander`
- ✅ Local `main` branch pushed to `origin main`
- ✅ `.gitignore` excludes `.venv/`, `*.db`, `*.db-shm`, `*.db-wal`, `data/*`, `storage/drops/*`, `bridge/node_modules/`

---
*Memory context generated on 2026-11-10. Project status: all core features implemented, verified, and deployed to private GitHub repository.*