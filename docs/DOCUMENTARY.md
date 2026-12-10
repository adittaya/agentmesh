# AgentMesh — The Full Documentary

> **Connect Agents. Unlock Everything.**

A complete, factual record of **AgentMesh**: the name, the idea, the architecture, every feature, the interface, the deployment, the history, and the road ahead.

| | |
|---|---|
| **Project name** | **AgentMesh** |
| **Repository** | `github.com/adittaya/agentmesh` |
| **Previous name** | Sandbox Commander |
| **Public application** | <https://agentmesh-aoq.pages.dev> |
| **Private origin** | Render (Docker, single container, Oregon) |
| **Started** | 2026-11-10 |
| **Current release** | `f5b7e2f` — HEAD support for uptime monitors |
| **Tests** | 106 collected, all passing |
| **License** | Private project — no public license |

---

## Contents

1. [The Name and the Idea](#1-the-name-and-the-idea)
2. [The Problem](#2-the-problem)
3. [Architecture: The Mesh](#3-architecture-the-mesh)
4. [The Complete Feature Catalogue](#4-the-complete-feature-catalogue)
5. [The Interface](#5-the-interface)
6. [The Security Model](#6-the-security-model)
7. [Deployment and Operations](#7-deployment-and-operations)
8. [Build It Yourself](#8-build-it-yourself)
9. [Testing and Verification](#9-testing-and-verification)
10. [The Story So Far](#10-the-story-so-far)
11. [Known Limits and What Comes Next](#11-known-limits-and-what-comes-next)
12. [Appendix A — Complete Endpoint Map](#appendix-a--complete-endpoint-map)
13. [Appendix B — Configuration Reference](#appendix-b--configuration-reference)
14. [Appendix C — Glossary](#appendix-c--glossary)
15. [Appendix D — Repository Map](#appendix-d--repository-map)

---

## 1. The Name and the Idea

**AgentMesh** is a unified MCP bridge platform and control plane. The name is literal: it is a *mesh* between agents and the things they need — sandboxes, files, GitHub, Colab, external APIs, and package repositories.

The project began as **Sandbox Commander**, a smaller control plane for CodeSandbox devboxes. On 2026-11-20 it was renamed and expanded into AgentMesh. The old name survives in a few compatibility-critical places (`render.yaml` service name, the default SQLite filename `sandbox_commander.db`, and legacy URL aliases) by design — changing those would break live deployments. Everything a human sees carries the AgentMesh name.

The guiding idea: **an agent should never need a provider credential.** The control plane owns CodeSandbox keys, Google OAuth tokens, GitHub personal access tokens, and external API secrets. Agents receive short-lived, scoped, revocable AgentMesh capabilities — or nothing at all, using the public friendly MCP URLs. Credentials are Fernet-encrypted at rest and are never returned by an API or rendered into a dashboard.

Tagline: **Connect Agents. Unlock Everything.**

---

## 2. The Problem

An AI agent that needs to *do* something — run tests, build a release, read a file, install a package, open a pull request — normally faces a wall of disconnected providers:

- each provider has its own credential, expiry, rate limit, and SDK;
- putting raw provider keys in an agent prompt is dangerous and hard to rotate;
- CodeSandbox devboxes hibernate, so a simple command can fail with a `409`;
- MCP clients expect a clean tool list, not a pile of environment-specific URLs;
- generated artifacts need a safe way back to a human without pasting base64 into chat;
- privileged operations (like installing packages) need a human approval gate.

AgentMesh sits in the middle and turns all of that into one stable HTTP surface with one consistent error contract. It provides discovery, execution, file transfer, lifecycle management, integration routing, approval gates, and artifact delivery — with the credentials kept on the server side.

---

## 3. Architecture: The Mesh

```text
  Browser (human)                    AI agent / MCP client
        │  session cookie + CSRF            │  bearer token or public JSON-RPC
        ▼                                   ▼
        └──────────────► FastAPI control plane ◄──────────────┘
                                │
                    ┌───────────┼────────────────┐
                    ▼           ▼                ▼
              SQLAlchemy    Project-scoped    Scoped keys,
              async ORM     tool registry     rate limit, CSP
                    │
                    ▼
        PostgreSQL (Supabase) │ SQLite (local/dev)
        Supabase Storage (private agent-files bucket)
                    │
                    ▼
       Node bridge (127.0.0.1:8787, X-Bridge-Secret)
                    │
                    ▼
       @codesandbox/sdk ──WebSocket──► CodeSandbox devboxes
```

**Public delivery path**

```text
https://agentmesh-aoq.pages.dev        Cloudflare Pages + Worker (public front door)
             │                         rewrites provider URLs, strips render headers
             ▼
https://agentmesh-y4mf.onrender.com     Render origin (private, secret to the Worker)
             │
             ▼
      one Docker container: FastAPI :$PORT + Node bridge :8787
```

The Render hostname exists **only** as the Worker's `BACKEND_ORIGIN` secret. It is never linked from the UI and never appears in generated URLs. The Worker strips `rndr-*` and `x-render-*` response headers and rewrites `Location` headers and text bodies from provider origins to the public Cloudflare origin.

**One container, two processes.** `scripts/serve_prod.sh` starts the bridge, waits up to 30 seconds for `/health`, then starts Uvicorn. Running two always-on Render services would cost roughly 1,460 instance-hours/month instead of ~730, so both processes deliberately share one container.

---

## 4. The Complete Feature Catalogue

This is the full inventory of what AgentMesh can do, grouped by capability.

### 4.1 Sandbox compute

Backed by `app/services/bridge.py`, the Node bridge, and `@codesandbox/sdk`.

| Capability | Detail |
|---|---|
| **Profiles** | Create, list, inspect, and delete sandbox profiles. The API's `sandbox_id` is an AgentMesh UUID, not the raw CodeSandbox ID — so credentials can be rotated without changing agent code. |
| **Run commands** | `POST /api/v1/sandbox/{id}/run` executes shell scripts or Python snippets (temp `.py` file), with optional `cwd`, up to 100 environment variables, and a 1–1800 s timeout. A non-zero exit is **not** an HTTP error — inspect `exit_code`, `stdout`, `stderr`. |
| **Write files** | Text (UTF-8) or base64 binary, with `create_dirs` and `overwrite` controls. Content capped at 25,000,000 characters. |
| **Read files** | Bounded reads up to 5,000,000 bytes with an explicit `truncated` flag; base64 for binary. |
| **Inspect specs** | CPU cores, memory, and disk information from the devbox. |
| **Lifecycle** | `status` (never wakes), `resume` (wakes and waits for the agent session, reporting `bootup_type`), `hibernate` (sleeps while preserving files). |
| **Auto-wake** | Two layers: the bridge caches SDK sessions and resumes/retries on hibernation; FastAPI catches `sandbox_suspended`/`409`, calls `POST /v1/resume`, and retries once more. Responses carry `woke: true`. |
| **Task history** | `TaskRun` records kind, summary, status, exit code, duration, output preview, error, and orchestration ID. The dashboard polls `/dashboard/partials/system-status` every 20 seconds. |

### 4.2 Parallel orchestration

`POST /api/v1/orchestrate/parallel` fans out **1–100 independent tasks** across one or more profiles using `asyncio.gather`.

- Actions: `run`, `fs_write`, `fs_read`, `specs`.
- Strategies: `round_robin` or `least_loaded`.
- Optional profile pool (`sandbox_ids`) and per-task pinning.
- Concurrency limit 1–20; results returned in input order with per-task status, result, error, and duration.
- Dependent steps must **not** be parallelized — a task may only read a file that already exists before the request starts.

### 4.3 Artifact dropzone and file delivery

`app/services/files.py` implements a streamed, capped, atomic upload pipeline.

- Upload via `POST /api/v1/agent/upload` with retention `1d`, `7d`, `30d`, or `never` (default 7 days).
- Response includes an unguessable token, public download URL, filename, size, SHA-256, and expiry.
- Downloads at `GET /api/v1/agent/download/{token}` need **no auth** — the 256-bit token is the capability. Expired → `410 Gone`; unknown → `404`.
- List and delete endpoints; hourly cleanup worker removes expired rows/bytes, orphaned files, and stale temp uploads; lazy deletion on first access of an expired link.
- Max upload 2 GiB by default (50 MB on the hosted free tier due to Supabase Storage limits); private `agent-files` bucket; downloads use short-lived signed URLs.

### 4.4 Project workspaces

Added in commit `1d4d57f`. Projects are isolated workspaces, each with its own provider accounts, active/default account selection, tool permissions, integration configuration, API keys, sandboxes, tasks, and files.

- `Project` model plus nine project-scoped tables; explicit Supabase migration `20261120110000_agentmesh_project_workspaces.sql`.
- The default project is `default`. Unprefixed URLs remain valid aliases for it.
- Non-default workspaces are addressed by prefix: `/{project_id}/api/v1/...`, `/{project_id}/MCP`, `/{project_id}/GitHub/MCP`, and so on.
- `get_db` resolves scope from the URL, then the session for human pages; machine routes always resolve `default` unless prefixed.
- Dashboard-generated keys are project-bound; the static `CONTROL_API_TOKEN` is the cross-project break-glass credential.

### 4.5 Website accounts, connections, and tool access

The website is a **personal, single-owner** application.

- First visit to `/signup` creates the owner; sign-up then closes. `/login` handles later sessions.
- Passwords hashed with PBKDF2-HMAC-SHA256 and a random salt. Session cookie `agentmesh_session`, 12 hours, `SameSite=Lax`, `https_only` in production.
- Legacy `DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD` HTTP Basic remains as a fallback.
- **Connections page** (`/connections`): website-managed Google Web OAuth client (secret Fernet-encrypted; blank field preserves the stored secret), Google Colab account connection with short-lived session `state` validation and automatic token refresh, and one or more GitHub PATs with identity lookup.
- **Active account selection**: one active Colab and one active GitHub connection; inactive credentials remain as standby.
- **MCP tool access**: per-tool enable/disable toggles apply to dedicated MCP paths, all-in-one `/MCP`, and authenticated `/api/v1/*` tool routes. Disabled tools return JSON-RPC `-32003` or HTTP 403.
- The catalog contains **117 GitHub controls**: 4 aliases, 99 official MCP tools, and 14 REST-backed tools.

### 4.6 Integrations

A modular registry (`Integration` model, registry service, encrypted config) discovered at startup for every project.

**Google Colab GPU MCP** — proxies authorized calls to Google's official Colab MCP endpoint. Includes `start-runtime`, `list-runtimes`, `get-runtime`, `check-gpu`, `create-session`, `execute-code`, `get-execution`, `install-packages`, `upload-file`, `download-file`, `list-sessions`, `delete-session`, `stop-runtime`. Runtime creation and GPU availability depend on the user's Colab account — AgentMesh does not simulate GPUs.

**Universal API Bridge** — executes configured external HTTP requests with server-side credentials. `GET /api/v1/integrations/universal-api/endpoints` lists endpoint names (masked); `POST .../call` executes a named endpoint with query/body overrides; `POST .../health` checks it. Arbitrary absolute URLs and private DNS answers are rejected ( hardening tests).

**GitHub full control** — resolves the active website GitHub connection and proxies to GitHub's MCP service, with legacy server-side config as fallback. Covers official MCP tools plus REST tools for releases, release assets, Actions artifacts, repository archives, and GitHub Packages. Website controls can set `X-MCP-Toolsets`, `X-MCP-Tools`, `X-MCP-Exclude-Tools`, read-only, lockdown, insiders, and feature headers. Full inventory in `docs/GITHUB_CONTROL_REFERENCE.md`.

**Universal Package Downloader** — `app/features/packages/` plugin that installs OS and language packages in online or fully offline sandboxes.

| Feature | Detail |
|---|---|
| Managers | APT, RPM, APK, pip, uv, npm, pnpm, Cargo — auto-detected from `/etc/os-release` and `uname -m`, or supplied as an explicit `target`. |
| Four tools | `resolve_dependencies`, `download_package`, `install_package`, `get_package_status`. |
| Offline bundles | Artifacts fetched on the control plane into an `agentmesh-package-bundle` v1 `tar.gz` with `manifest.json` + per-artifact SHA-256, stored in a private 0700 directory, and pushed to the sandbox in 4 MiB base64 chunks through `fs/write`. |
| Human approval | `download_package` returns a `plan_id` and **one-time `approval_token`**. `install_package` re-verifies checksums, verifies the bundle SHA-256 in the sandbox, and runs the manager's **offline-only** install. `require_approval` defaults to `true`. |
| Configuration | `service_endpoint`, `download_tool`, `access_token`/`api_key`, tool allow/deny lists, `allowed_repositories`, `max_bundle_bytes` (256 MiB default), `service_timeout_seconds`. |
| Plans | `GET`/`DELETE /api/v1/packages/plans[/{plan_id}]` for lifecycle and cleanup; plan rows store hashes, not plaintext approval tokens. |
| Stable errors | `incompatible_package_manager`, `download_service_not_configured`, `package_download_failed`, `package_approval_required`, `package_plan_invalid`, `package_bundle_error`, `package_install_failed`, `package_already_installed`. |

### 4.7 Friendly MCP endpoints (no bearer token)

Public JSON-RPC 2.0 endpoints that need **no AgentMesh token**. Access is controlled entirely by website integration toggles, active provider connections, and per-tool toggles.

| Path | Integration | Server-side credentials required |
|---|---|---|
| `/Collab/MCP` | `colab_gpu` | Yes |
| `/Sandbox/MCP` | `codesandbox_compute` | No — toggle only |
| `/Package/MCP` | `package_downloader` | No — toggle only |
| `/GitHub/MCP` | `github_mcp` | Yes |
| `/Drive/MCP` | `google_drive` | Yes |
| `/UniversalAPI/MCP` | `universal_api` | Yes |
| `/MCP` (alias `/UniversalMCP`) | All enabled integrations | Per tool |

- Methods: `initialize`, `tools/list`, `tools/call`. `GET` on any path returns a usage document; `GET /MCP` reports each integration's `enabled`/`configured` flags and dedicated path.
- `tools/list` returns exactly the tools currently enabled on the website.
- Successful calls return MCP content blocks plus `structuredContent` for object results.
- Error codes: `-32700` parse error, `-32600` invalid request, `-32601` method/tool not found, `-32602` invalid params, `-32603` internal, `-32000` application error, `-32001` integration disabled, `-32002` not configured/authorized, `-32003` tool disabled.
- There is no persistent MCP session id — each POST is self-contained. `initialize` reports protocol `2024-11-05`.
- Every path is also available under a project prefix for non-default workspaces.

### 4.8 API keys and scopes

- Dashboard-generated keys are hashed (SHA-256) for authentication and encrypted for rebuilding `/agent.md` URLs; plaintext is shown once.
- Expiry presets: `1d`, `7d`, `30d`, or never. Keys can be revoked.
- Scopes: `sandbox`, `files`, `orchestrate`, `integrations`, `colab`, `universal_api`, `github_mcp`, `packages`, and `admin` (alias for all). `orchestrate` also requires `sandbox`. Unknown scopes are ignored; a key with no recognized scope has no access.
- Denials return a stable `403 insufficient_scope` envelope with `required_scope`.
- `CONTROL_API_TOKEN` retains full cross-project access.
- `/api/v1/*` calls are rate-limited in-process: 180 requests per 60-second window, keyed by client and token suffix, returning `429 rate_limited` with `Retry-After`.

### 4.9 Agent-facing contract

- `GET /docs` — interactive OpenAPI documentation.
- `GET /agent.md` — the full agent guide (the source is `AGENT.md`); `?token=<ACCESS_TOKEN>` embeds the token into examples.
- `/agent-guide` — human-readable version in the dashboard with a **Copy agent prompt** button.
- A ready-made copy-paste prompt teaches agents to discover profiles first, inspect exit codes, parallelize only independent tasks, upload large artifacts, never expose provider keys, respect link expiry, and require explicit human approval for package installs.
- Native MCP stdio / streamable-HTTP adapter sketch included for hosts that cannot speak REST directly.
- Every error uses one envelope: `{"error":{"code":"…","message":"…","details":{}}}`.

### 4.10 Dashboard and operations UX

- Mobile-first, self-contained dashboard with no Tailwind, HTMX, or Alpine CDN dependency.
- Pages: overview, projects, sandboxes, parallel orchestration, files, integrations, GitHub controls, Universal API, packages, connected accounts, Colab, MCP connections, access keys, agent connections, developer tools, security, agent guide, account, plus login/signup.
- The whole management plane shares one shell: five-slot bottom navigation on phones, desktop More menu, current-project selector and theme toggle on every viewport, breadcrumbs, and real loading/empty/error states.
- Three-level progressive disclosure — **Basic**, **Advanced**, **Expert** — wraps execution workspaces, orchestration timing, package approval steps, named API calls, security tools and connection details. Search, filters, repeatable rows, expandable panels and confirmation dialogs all act on real backend data.
- Session-authenticated, CSRF-protected `/ui/...` JSON endpoints let those controls reuse the existing machine-facing services. They keep provider secrets server-side, preserve project scoping and tool permissions, and re-render real results or error envelopes in place.
- Live task list (polled every 5 s), system-status partial (polled every 20 s), quick tiles, copyable curl commands, download links, toggles, and per-tool controls.
- `GET /healthz` is public and checks the database (`SELECT 1`) and bridge health. It supports **GET and HEAD**, returning `200` when healthy and `503` when degraded, with no secrets in the body. HEAD support was added for free-tier uptime monitors that cannot configure a custom HTTP method.
- `GET /api/v1/health` is the authenticated, detailed variant.

### 4.11 Node bridge internals

The Node bridge owns every CodeSandbox SDK session. FastAPI never talks to CodeSandbox directly.

| Endpoint | Purpose | Auth |
|---|---|---|
| `GET /health` | Process health, mock flag, session stats, version, uptime | Public |
| `GET /v1/health` | Authenticated health/session stats | `X-Bridge-Secret` |
| `POST /v1/sandboxes` | Create a sandbox, optional `vmTier` | `X-Bridge-Secret` |
| `POST /v1/execute` | Run shell/Python, capture stdout/stderr/exit code | `X-Bridge-Secret` |
| `POST /v1/fs/write` | Write text or base64 file | `X-Bridge-Secret` |
| `POST /v1/fs/read` | Read text or base64 file | `X-Bridge-Secret` |
| `POST /v1/specs` | CPU/memory/disk | `X-Bridge-Secret` |
| `POST /v1/status` | State check without waking | `X-Bridge-Secret` |
| `POST /v1/resume` | Resume sandbox and connect session | `X-Bridge-Secret` |
| `POST /v1/hibernate` | Retire session and hibernate | `X-Bridge-Secret` |

Session behavior:

- Cache key is SHA-256 of `apiKey + NUL + sandboxId`; concurrent connects are deduplicated.
- `sandboxes.resume()` then `connect()`, with `reconnect()` attempted first; suspended sessions auto-resume and retry once.
- Idle sessions retire after 10 minutes; LRU eviction at 50 sessions. Graceful SIGTERM/SIGINT closes all sessions.
- Express disables `x-powered-by`, caps JSON bodies at 32 MB, adds `X-Request-Id` to every response, and compares the shared secret in constant time.
- Command timeout 1 s–30 min (default 120 s); output capped at 4 MiB per stream; timeout yields exit code `124`.
- Package bundles add **no** bridge endpoints — they reuse `fs/write` (4 MiB base64 chunks) and `execute`.

### 4.12 Built-in integration registry

| Key | Name | Tools | Notes |
|---|---|---|---|
| `codesandbox_compute` | CodeSandbox Compute | 9 | Sandbox + orchestration |
| `colab_gpu` | Google Colab GPU MCP | 19 | Requires active Google connection; advanced parallel/script/URL/dropzone tools included |
| `universal_api` | Universal API Bridge | 3 (6 aliases) | Configured outbound endpoints |
| `github_mcp` | GitHub MCP | 117 controls | Official MCP + REST-backed |
| `package_downloader` | Universal Package Downloader | 4 | Approval-gated installs |
| `google_drive` | Google Drive MCP | 8 | Official Drive MCP API; same Google connection as Colab |
| `gmail` | Gmail | 0 | Roadmap placeholder |
| `cloudflare` | Cloudflare | 0 | Roadmap placeholder |

---

## 5. The Interface

The UI follows `DESIGN.md`, the single source of truth for the control plane's look and feel. Its stated mood: **precise, friendly, dependable — a tool, not a marketing page.**

**Inspiration.** Material 3 (Google) and Fluent 2 (Microsoft), interpreted as a restrained, light-first workspace.

**Themes.** Light by default; dark follows the OS preference until the user chooses, then persists in `localStorage` as `agentmesh-theme`. A theme toggle appears in the top bar on every viewport and on auth screens. Full token parity is maintained between themes.

**Color.** Soft neutral canvas, white surfaces, one restrained blue accent. Light canvas `#f4f6fa`, surface `#ffffff`, text `#101828`, accent `#2563eb`. Dark canvas `#0d1117`, surfaces `#171b23`/`#202632`/`#2b3341`, text `#f2f5fa`, accent `#8ab4ff`. Status colors (success, warning, danger) carry meaning only; the accent marks the single primary action, active nav item, focus ring, and links.

**Typography and components.** System UI sans at `15px/1.55`; fluid `h1`; monospace telemetry for endpoints, keys, and hashes; tabular numerals in stats. 44px minimum control height, 14px card radius with layered shadow, sticky translucent top bar with blur, 999px status pills, 460px auth card, toasts with `role="alert"`.

**Responsive.** Desktop caps at 1040px with a 5-link nav and More dropdown; at 760px the nav becomes a 5-slot bottom bar with a More sheet. Safe-area insets, no horizontal page scroll, and all controls at least 44px. Content rules ban fake telemetry and placeholder sections, prefer plain language ("Connected accounts", "Access keys"), and use progressive disclosure via `<details>`.

**Validation.** Playwright audits 17 management URLs (with `/account` resolving to signup when signed out) plus shell interactions at 390×844, 768×1024 and 1440×900 in both themes: 108 page/viewport/theme combinations, zero overflow, zero missing navigation labels, zero browser-console errors, and zero sub-44px mobile controls. A functional pass also verifies project creation/switching with the top bar and list, real search/filtering, destructive confirmation cancel/confirm, tool-permission toggles, dependency warnings, repeatable rows and async form/error rendering. Contrast ratios: 5.17:1 light, 8.96:1 dark. A Stitch design project (`14389163257652180573`) and uploaded design system track the visuals.

---

## 6. The Security Model

| Layer | Control |
|---|---|
| Transport | HTTPS everywhere; HSTS when HTTPS is detected; `COOKIE_SECURE=true` in production. |
| Human auth | Single owner via `/signup` then `/login`; PBKDF2-HMAC-SHA256 password hashes; 12-hour signed session cookie; CSRF token on every state-changing dashboard action; legacy Basic fallback. |
| Machine auth | `Authorization: Bearer` or `X-API-Key`; scoped, expiring, revocable generated keys; full-access static token as break-glass. |
| Provider secrets | CodeSandbox keys, Google OAuth secrets and tokens, and GitHub PATs Fernet-encrypted with a key derived from `SECRET_KEY`; never returned by APIs or rendered in the dashboard. Rotating `SECRET_KEY` invalidates them. |
| Bridge | Binds to `127.0.0.1`; requires `X-Bridge-Secret`; port never exposed. |
| Headers | `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, referrer and permissions policies, strict same-origin CSP; `Cache-Control: no-store` on dashboard pages. |
| Proxy trust | `TrustedProxyHeadersMiddleware` handles forwarded headers explicitly — no blanket `FORWARDED_ALLOW_IPS: "*"`. |
| Rate limiting | 180 requests/minute per client+token on `/api/v1/*`; in-process and best-effort, not distributed. |
| URL hardening | Absolute-path rejection, private DNS answer rejection, loopback blocked in production, named endpoints ignore caller overrides, secrets masked and URLs redacted. |
| Approval gates | Package installs require a one-time approval token; download links are capability URLs treated like passwords. |
| Production guards | `SECRET_KEY` ≥32 chars and not a placeholder; `CONTROL_API_TOKEN` required; `BRIDGE_SHARED_SECRET` ≥24 chars and not the default; startup warns on weak configuration. |

---

## 7. Deployment and Operations

**Live topology.** Cloudflare Pages is the public front door at `https://agentmesh-aoq.pages.dev`. It proxies to a private Render origin through a Worker; the origin hostname is a Worker secret. Render auto-deploys `main`. The service is named `sandbox-commander` in `render.yaml`, `agentmesh` on the Render dashboard, and is not suspended.

**Health monitoring.** `/healthz` verifies the database and the Node bridge. UptimeRobot monitors the public URL every 5 minutes on the free plan; HEAD support ensures the default HEAD request succeeds. A transient Cloudflare bot-check outage on 2026-11-21 (Ray ID `a5dd076c3b164917`, coinciding with Cloudflare's partial service degradation) was resolved by restarting the Render service; no code change was involved.

**Free-tier characteristics.** The Render service sleeps after ~15 minutes idle (~1 minute wake), provides 750 instance-hours/month, 0.1 CPU / 512 MB, and an ephemeral filesystem — hence persisted Postgres and Storage on Supabase.

**Databases.** SQLite + WAL locally; PostgreSQL via Supabase session pooler (IPv4, port 5432) in production. `init_db()` creates tables, applies additive compatibility changes, and seeds the `default` project. Explicit migrations live in `supabase/migrations/`.

**Hosting history.** Firebase Hosting (static demo) was replaced by Cloudflare Pages; the hosted Firebase site was deleted, though `firebase.json`, `deploy/hosting/demo.js`, and `dist/` remain for local static previews. Exact `agentmesh.pages.dev` was unavailable (reserved by an existing Cloudflare Access app), so Pages assigned `agentmesh-aoq.pages.dev`.

**Observability.** Cloudflare Worker observability is enabled. Render's latest deploy and health checks are queryable through the Render API. The dashboard polls system status every 20 seconds.

---

## 8. Build It Yourself

**Requirements.** Python 3.11+, Node.js 20+, a CodeSandbox account and token for real mode, and (optionally) Supabase for persistent storage. SQLite is bundled.

```bash
make install          # create .venv, install Python + Node dependencies
cp .env.example .env  # set SECRET_KEY and BRIDGE_SHARED_SECRET
make dev              # bridge on :8787, Uvicorn on :8000 with reload
```

For local mock mode set `MOCK_CODESANDBOX=true` — no CodeSandbox credentials needed. Other paths:

| Command | Purpose |
|---|---|
| `make dev` | One-command local development |
| `make api` / `make bridge` | Run either process separately |
| `make test` | Full pytest suite |
| `make lint` | Ruff check on `app`, `tests`, `scripts` |
| `make e2e` | 20-check smoke test with a real bridge in mock mode |
| `make prod-test` | Live CodeSandbox test (requires real credentials) |
| `make https` | Free Cloudflare quick tunnel with production-like settings |
| `make demo` | Export a static interactive preview into `dist/` |
| `make cleanup` | Manually purge expired uploaded files |

Docker builds a `node:22-bookworm-slim` image with Python 3 and the venv, installs production dependencies, copies `app/`, `bridge/src/`, and `scripts/serve_prod.sh`, runs as the `node` user, exposes port 8000, and starts both processes through the production entrypoint.

**Environment variables** are documented in [Appendix B](#appendix-b--configuration-reference); the authoritative template is `.env.example`.

---

## 9. Testing and Verification

| Suite | Coverage |
|---|---|
| `tests/test_app.py` (41) | Public pages, health (GET/degraded/**HEAD**), CSRF, profile CRUD, run/fs/specs/status/resume/hibernate, validation and not-found envelopes, bearer and generated-key auth, upload/download/expiry/traversal, orchestration distribution/pinning/409, Supabase settings, production secret validation, key expiry/revocation, `/agent.md` token embedding, dashboard upload links/curl. |
| `tests/test_public_mcp.py` (17) | Endpoint registration/discovery, no-token access, `tools/list`, `initialize`, disabled/unconfigured gating, invalid JSON-RPC translation, tool-family routing, toggle-state discovery. |
| `tests/test_accounts.py` (12) | Owner table, signup/login/logout/password change, signup closing, encrypted OAuth config and callbacks, encrypted GitHub PAT selection, active-connection override, tool toggles and aliases, 117-control catalog, REST tools, focused auth layout. |
| `tests/test_packages.py` (12) | Manager detection/compatibility, shell quoting, status parsing, bundle round-trip and tamper detection, download endpoint override, download/install/status/cleanup flow, explicit targets, invalid names, `packages` scope, four-tool registry. |
| `tests/test_projects.py` (11 + 4 parametrized) | Project create/switch/rename/delete, unknown-project 404, five prefixed MCP endpoints, universal paths, per-project isolation, scoped OAuth, key binding, cross-project rejection, manifest URLs, default fallback. |
| `tests/test_hardening.py` (9) | No static token in `/agent-guide`, fail-closed scopes, stable `insufficient_scope`, absolute-path rejection, private DNS rejection, loopback blocked, endpoint overrides ignored, secret masking, URL redaction. |

**Current result:** 106 collected tests, **106 passed**; Ruff clean; Node syntax check clean; `git diff --check` clean. CI (`.github/workflows/ci.yml`) runs Ruff + pytest on Python 3.12 and Node syntax checks on Node 22 for every push to `main` and every PR.

**Live verification** has confirmed login, 11 authenticated dashboard routes at mobile viewport with zero overflow, both themes, `/docs`, `/openapi.json`, `/MCP`, `/Sandbox/MCP`, `/Package/MCP`, `/agent.md`, and 200/HEAD responses on both hosts. A 50 MB upload/download through the Worker matched SHA-256.

*Documentation note: `MEMORY_CONTEXT.md` records an earlier count of 105 from a previous milestone; 106 is authoritative.*

---

## 10. The Story So Far

Selected milestones from the 45-commit history, oldest first:

| Date | Milestone |
|---|---|
| 2026-11-10 | Initial commit — **Sandbox Commander project** |
| 2026-11-10 | Monochrome UI, tests, CI, and free Render deployment |
| 2026-11-12 | Supabase Storage and Postgres timezone fixes |
| 2026-11-13 | Mobile app dashboard with keys, MCP URLs, and file retention |
| 2026-11-14 | Cloudflare Pages front door replaces Firebase hosting |
| 2026-11-15 | **AgentMesh rebrand** + scoped MCP platform |
| 2026-11-16 | Scoped access, gateway, and deployment hardening |
| 2026-11-17 | Universal Package Downloader |
| 2026-11-18 | Public dedicated and universal MCP endpoints |
| 2026-11-19 | Website-managed accounts, connections, and tool access; owner table; public URL → `agentmesh-aoq.pages.dev` |
| 2026-11-20 | Supabase boolean column fix; GitHub catalog expansion to 117 controls; **isolated project workspaces and scoped MCP URLs**; light/dark Fluent-inspired redesign |
| 2026-11-21 | **HEAD support on `/healthz`** for free uptime monitors; complete light/dark management-plane redesign with authenticated `/ui` action router, sandboxes/orchestration/GitHub/Universal API/package workspaces, and full responsive + functional QA |

The project has grown from 49 → 60 → 77 → 83 → 84 → 89 → 105 → 106 tests along the way, with each milestone documented in `MEMORY_CONTEXT.md`.

---

## 11. Known Limits and What Comes Next

**Known limits**

- Rate limiting is in-process and best-effort, not distributed across multiple workers.
- No Alembic migrations; schema changes are additive best-effort statements plus explicit Supabase SQL files.
- MCP `initialize`/SSE negotiation and Node bridge internals are not yet covered by dedicated automated tests.
- Live Colab/GitHub credentials and live Universal API behavior are documented but not fully end-to-end tested in CI.
- Render free tier sleeps and has 0.1 CPU / 512 MB; cold starts can take about a minute.
- Cloudflare can intermittently challenge the origin during platform degradation; use the public front door and check `cloudflarestatus.com` first.
- `BRIDGE_MAX_OUTPUT_BYTES` differs between README (4 MiB), `.env.example` (1 MiB), and code default (4 MiB); documentation drift to reconcile.
- Legacy Firebase artifacts and two slightly different Cloudflare deploy procedures remain in the repository.
- Credentials previously pasted in chat must be rotated.

**Roadmap themes**

- Distributed rate limiting and a formal migration tool.
- Broader live-provider integration tests.
- Native MCP transport adapter as a first-class component rather than a documented sketch.
- Filling in the remaining registered-but-empty integration placeholders: Gmail and Cloudflare (Google Drive shipped via the official Drive MCP API).
- Applying rate limiting to project-prefixed API paths, which currently bypass the `/api/v1/` matcher.
- Observability dashboards and alerting beyond UptimeRobot.
- Continued mobile and accessibility refinement against `DESIGN.md`.

---

## Appendix A — Complete Endpoint Map

### Public / operational

| Method | Path | Purpose |
|---|---|---|
| `GET`, `HEAD` | `/healthz` | Public liveness/readiness (DB + bridge) |
| `GET` | `/docs`, `/openapi.json` | API documentation (ReDoc disabled) |
| `GET` | `/agent.md`, `/agent-guide` | Agent contract and human guide |
| `GET` | `/favicon.ico`, `/robots.txt` | Favicon and robots (307 to `/static/robots.txt`) |
| `POST`/`GET` | `/MCP` (`/UniversalMCP`) | All-in-one JSON-RPC router |
| `POST`/`GET` | `/Collab/MCP` | Colab JSON-RPC |
| `POST`/`GET` | `/Sandbox/MCP` | Sandbox JSON-RPC |
| `POST`/`GET` | `/Package/MCP` | Package JSON-RPC |
| `POST`/`GET` | `/GitHub/MCP` | GitHub JSON-RPC |
| `POST`/`GET` | `/Drive/MCP` | Google Drive JSON-RPC |
| `POST`/`GET` | `/UniversalAPI/MCP` | Universal API JSON-RPC |

All machine paths also accept a `/{project_id}` prefix for non-default workspaces.

### Authenticated API

| Method | Path | Purpose |
|---|---|---|
| `GET`, `POST` | `/api/v1/sandboxes` | List / create profiles |
| `DELETE` | `/api/v1/sandboxes/{id}` | Delete profile |
| `POST` | `/api/v1/sandbox/{id}/run` | Run shell/Python |
| `POST` | `/api/v1/sandbox/{id}/fs/write` | Write file |
| `POST` | `/api/v1/sandbox/{id}/fs/read` | Read file |
| `GET` | `/api/v1/sandbox/{id}/specs` | CPU/memory/disk |
| `GET` | `/api/v1/sandbox/{id}/status` | State without wake |
| `POST` | `/api/v1/sandbox/{id}/resume` | Wake and wait |
| `POST` | `/api/v1/sandbox/{id}/hibernate` | Sleep |
| `POST` | `/api/v1/orchestrate/parallel` | Fan out tasks |
| `POST` | `/api/v1/agent/upload` | Upload artifact |
| `GET` | `/api/v1/agent/files` | List artifacts |
| `DELETE` | `/api/v1/agent/files/{token}` | Delete artifact |
| `GET` | `/api/v1/agent/download/{token}` | Public download |
| `GET` | `/api/v1/integrations` | Integration registry |
| `GET` | `/api/v1/integrations/tools` | Tool discovery |
| `GET` | `/api/v1/integrations/{key}` | Integration detail |
| `POST` | `/api/v1/integrations/{key}/test` | Best-effort connectivity/config test |
| `POST` | `/api/v1/integrations/colab/*` | Colab tools |
| `GET` | `/api/v1/integrations/universal-api/endpoints` | Named endpoints (masked) |
| `POST` | `/api/v1/integrations/universal-api/*` | API bridge calls |
| `POST` | `/api/v1/integrations/github-mcp/*` | GitHub tools |
| `POST` | `/api/v1/integrations/google-drive/*` | Google Drive tools |
| `POST` | `/api/v1/packages/resolve-dependencies` | Dry-run resolution |
| `POST` | `/api/v1/packages/download` | Build offline bundle |
| `POST` | `/api/v1/packages/install` | Install after approval |
| `POST` | `/api/v1/packages/status` | Installed state |
| `GET`, `DELETE` | `/api/v1/packages/plans[/{plan_id}]` | Plan lifecycle |
| `GET` | `/api/v1/health` | Authenticated health |

### Dashboard

`/`, `/dashboard` (redirect), `/projects`, `/sandboxes`, `/orchestration`, `/connections`, `/integrations`, `/github`, `/universal-api`, `/packages`, `/colab`, `/files`, `/keys`, `/mcp`, `/developer`, `/security`, `/agent-guide`, `/login`, `/signup`, `/account`, `/account/password`, `/logout`, and `/dashboard/partials/{tasks,system-status}`.

Dashboard actions: `/dashboard/sandbox` (create/edit/delete/refresh/resume/hibernate), `/dashboard/files/{token}/delete`, `/dashboard/files/upload`, `/dashboard/keys` (create/revoke), `/dashboard/mcp` (create/build connection URL), `/dashboard/oauth/config`, `/auth/google/{start,callback}`, `/dashboard/connections/*`, `/dashboard/tools/permissions`, and `/dashboard/integrations/{key}/{toggle,config,test}`.

UI action endpoints (session + CSRF, hidden from OpenAPI): `/ui/tools/permission`, `/ui/sandbox/{id}/{run,fs/read,fs/write,specs,status,resume,hibernate}`, `/ui/orchestrate/parallel`, `/ui/colab/call`, `/ui/github/call`, `/ui/universal-api/{call,health}`, `/ui/packages/{resolve,download,plans,install,status}`, and `/ui/mcp/{call,endpoint/tools,endpoint/call}`.

All API and public MCP routes are also registered under `/{project_id}` (hidden from OpenAPI) for non-default workspaces. Note that the in-process rate limiter matches only paths beginning `/api/v1/`, so hidden prefixed API copies are not rate-limited by that middleware.

### Node bridge (loopback, `X-Bridge-Secret`)

`GET /health`, `GET /v1/health`, `POST /v1/sandboxes`, `POST /v1/execute`, `POST /v1/fs/write`, `POST /v1/fs/read`, `POST /v1/specs`, `POST /v1/status`, `POST /v1/resume`, `POST /v1/hibernate`. See §4.11.

---

## Appendix B — Configuration Reference

| Variable | Purpose / default |
|---|---|
| `SECRET_KEY` | Session signing, CSRF, Fernet derivation. Production: ≥32 chars, non-placeholder. |
| `CONTROL_API_TOKEN` | Full-access machine token; required in production. |
| `DASHBOARD_USERNAME`, `DASHBOARD_PASSWORD` | Optional legacy Basic fallback; both or neither. |
| `PUBLIC_BASE_URL` | Public origin used in generated links. |
| `COOKIE_SECURE`, `TRUST_PROXY_HEADERS`, `TRUSTED_PROXY_HOSTS` | Cookie/proxy security. |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/sandbox_commander.db` by default; `postgres://` normalized to asyncpg. |
| `STORAGE_DIR`, `MAX_UPLOAD_BYTES`, `FILE_TTL_DAYS` | Artifact storage, 2 GiB, 7 days. |
| `CLEANUP_ENABLED`, `CLEANUP_INTERVAL_SECONDS` | Hourly cleanup worker. |
| `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `SUPABASE_STORAGE_BUCKET` | Persistent Postgres + private `agent-files` bucket. |
| `BRIDGE_URL`, `BRIDGE_SHARED_SECRET`, `BRIDGE_TIMEOUT_SECONDS` | Loopback bridge and its shared secret. |
| `BRIDGE_HOST`, `BRIDGE_PORT` | `127.0.0.1`, `8787`. |
| `MOCK_CODESANDBOX` | Local mock mode. |
| `BRIDGE_SESSION_IDLE_MS`, `BRIDGE_MAX_SESSIONS` | `600000`, `50`. |
| `BRIDGE_JSON_LIMIT`, `BRIDGE_MAX_OUTPUT_BYTES`, `BRIDGE_REQUEST_TIMEOUT_MS` | `32mb`, 4 MiB code default (1 MiB in `.env.example`), 30 min. |
| `PORT`, `ENVIRONMENT` | Uvicorn port and environment guards. |
| `BACKEND_ORIGIN` | Cloudflare Worker secret — the private Render hostname. Never in the repo. |
| `LEGACY_ORIGINS` | Legacy hostnames rewritten by the Worker. |

---

## Appendix C — Glossary

| Term | Meaning |
|---|---|
| **AgentMesh** | The project — an MCP bridge platform and control plane. |
| **Profile / sandbox** | An AgentMesh-managed CodeSandbox devbox, addressed by UUID. |
| **Bridge** | Node.js process that owns CodeSandbox SDK sessions and executes operations. |
| **Control plane** | FastAPI application that owns auth, scope checks, integrations, and persistence. |
| **Friendly MCP** | Public JSON-RPC endpoints requiring no AgentMesh token. |
| **Integration** | A modular capability (Colab, GitHub, Universal API, packages, compute). |
| **Project** | An isolated workspace with its own accounts, tools, keys, and sandboxes. |
| **Capability URL** | A download link whose long random token *is* the authorization. |
| **Approval token** | One-time secret required to install a prepared package bundle. |
| **Front door** | The public Cloudflare Pages URL; the Render origin stays private. |

---

## Appendix D — Repository Map

```text
app/
  main.py                 FastAPI app, middleware, startup, /healthz
  config.py               Settings and production guards
  models.py               12 ORM entities
  database.py             Engine, project-scoped sessions, init/compat
  middleware.py           Rate limiting, trusted proxy headers
  routers/                Dashboard, accounts, projects, workspace pages,
                          authenticated UI actions, colab, connections,
                          integrations, orchestrate, files, keys, MCP, API
  features/packages/      Universal Package Downloader plugin
  services/               Bridge, files, projects, api_keys, seed, GitHub catalog/REST
  static/                 Tokenized light/dark CSS + shell/action JS
  templates/              24 Jinja templates: shells, 17 pages, 3 partials, icon macros
bridge/src/               server.js (10 endpoints), codesandbox.js (session cache),
                          errors.js, config.js — SDK session reuse and auto-resume
cloudflare/               Worker proxy and wrangler config
docs/                     This documentary, hosting, GitHub reference
scripts/                  Dev, e2e, production test, HTTPS tunnel, static export
supabase/migrations/      Owner/connections and project workspace SQL
tests/                    6 modules, 106 collected tests
DESIGN.md                 UI design system source of truth
README.md                 Setup and feature guide
MEMORY_CONTEXT.md         Chronological project diary
render.yaml / Dockerfile  Render deployment definition
```

---

*End of documentary. The authoritative live application is **AgentMesh** at <https://agentmesh-aoq.pages.dev>.*
