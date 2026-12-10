# AgentMesh — Memory Context

## Project Overview

**AgentMesh** (“Connect Agents. Unlock Everything.”) is a unified, extensible MCP bridge platform evolved from `sandbox-commander`. It combines a FastAPI control plane, async SQLAlchemy database, Node.js CodeSandbox bridge, server-rendered dashboard, website-managed scoped connection capabilities, modular MCP/integration tooling, parallel orchestration, auto-wake, tokenized MCP manifests, and a configurable-retention file dropzone.

- **Repo (GitHub):** `adittaya/agentmesh` (renamed from `adittaya/sandbox-commander` on 2026-11-20), branch `main`.
- **Local clone path:** `sandbox-commander/` (directory name unchanged locally).
- **Primary stack:** Python/FastAPI + Jinja templates + SQLAlchemy async + Node.js/Express bridge (`@codesandbox/sdk`).

## Deploy / Compatibility-Critical Identifiers (preserved by design)

- API namespace and core endpoints: `/api/v1/*`, `/healthz`, `/docs`, `/agent.md`, sandbox/file/orchestration/dashboard flows.
- Render: Docker-based app/bridge runtime shape kept; `render.yaml` service name and `PUBLIC_BASE_URL` references retained for compatibility where required.
- Cloudflare: proxy/worker routing behavior preserved; `cloudflare/wrangler.toml`/Pages worker and legacy/public origin references kept (e.g. `https://agentmesh-aoq.pages.dev`, legacy origins) to avoid breaking live routing.
- DB default path/URL retained for compatibility: `sqlite+aiosqlite:///./data/sandbox_commander.db`.
- CodeSandbox control-plane behavior and upstream dependency semantics preserved (not simulated).

## Current Work State (2026-11-20)

A substantial incremental rebrand and platform-extension pass is in the working tree and being pushed as the current state:

### Rebrand and UI foundation
- AgentMesh branding/metadata/prompts/docs/templates/assets updated across app, bridge, scripts, deploy/docs-facing files where safe.
- Session cookie renamed `sandbox_commander_session` → `agentmesh_session`.
- Premium dark navy/graphite/electric-blue dashboard styling and responsive surfaces expanded (Overview/Connections/Colab/Developer/Security plus existing keys/MCP/files/guide/dashboard flows).

### Modular integration architecture (additive)
- New `Integration` DB model and startup seeding/registry.
- Encrypted server-side integration config storage with masked UI display and `***configured***`-preserving config merges.
- New services: `app/services/integrations.py`, `app/services/mcp_gateway.py`, `app/services/colab.py`, `app/services/github_mcp.py`.
- New routers/UI: `app/routers/integrations.py`, `app/routers/colab.py`, `app/routers/universal_api.py`, `app/routers/github_mcp.py`, and templates `app/templates/{integrations,colab,developer,security}.html`.
- Initial integration targets/catalog entries: **CodeSandbox Compute** (existing), **Google Colab GPU MCP** (`https://colaboratory.googleapis.com/mcp`, server-side), **Universal API Bridge**, **GitHub MCP** (`https://api.githubcopilot.com/mcp/`), plus roadmap placeholders.
- Provider credentials/config are intended to remain encrypted server-side and never exposed to MCP clients.

### Website-managed scoped authorization/capabilities
- `ApiKey.scopes` added (default `*` for backward compatibility) with best-effort additive startup schema handling (`ALTER TABLE api_keys ADD COLUMN scopes ...` in `app/database.py`).
- Principal-based API auth and scope normalization/enforcement in `app/security.py`; scoped key creation/metadata/MCP URL handling in `app/services/api_keys.py`.
- Per-route scope enforcement added for core and integration surfaces (`sandbox`, `orchestrate`, `files`, `integrations`, `colab`, `universal_api`, `github_mcp`); integration/gateway tool allow/deny checks in gateway/integration logic.
- Static `CONTROL_API_TOKEN` retains full access; revocation/expiry enforced server-side.

### Gateway hardening and controls
- Best-effort in-process `/api/v1/*` rate limiting middleware added (`app/middleware.py`); trusted proxy handling retained.
- Integration test/config/toggle/health/status flows surfaced via API and dashboard.
- Universal API custom requests guarded (disabled by default unless explicitly allowed by config; named endpoints preferred).
- Clearer upstream/config/permission/error handling and response truncation handling in gateway paths.

### Docs and agent contract
- `AGENT.md` and `app/agent_prompt.py` updated for AgentMesh platform/integration endpoints and tools; dynamic base URL/tokenized manifest behavior preserved.

### Compatibility-safe touchups
- Internal temp paths updated to `agentmesh` in `bridge/src/codesandbox.js` and `scripts/production_test.py`.
- Existing smoke/test scripts remain (`make e2e`/`scripts/e2e_smoke.py`, `make prod-test`/`scripts/production_test.py`, `make test`).

## Validation Status

### Passed locally (2026-11-20, final state)
- `python3 -m compileall -q app scripts tests`; `node --check` on bridge/static JS; `bash -n scripts/*.sh`
- `make lint` (Ruff) — clean
- `pytest -q` — **83 passed** (40 original + 9 regression/hardening tests in `tests/test_hardening.py` + 11 package-downloader tests in `tests/test_packages.py` + 17 public-MCP tests in `tests/test_public_mcp.py` + 6 account/connection/tool-access tests in `tests/test_accounts.py`)
- `make e2e` — **20/20** checks against the real Node bridge in mock mode
- `make demo` — static export renders all 11 app pages plus `docs.html`/`status.html`, with no broken internal links

### Not validated in this environment
- No live Colab/Google/GitHub credentials and no production Render/Cloudflare deploy access: real upstream integration behavior (Colab runtime/GPU/session execution, GitHub MCP tool calls, Universal API against live targets), scoped end-to-end flows in production, reconnect, and deploy verification are **unvalidated**. The new owner signup/login flow and website-stored provider credentials have likewise only been exercised with test doubles, not against the deployed origin.
- Rate limiting is in-process/best-effort (not distributed/global); MCP upstream `initialize`/SSE negotiation is not yet implemented.

## Known Gaps / Next Verification Steps
1. With deps installed: run `make test`/`pytest -q`, `make e2e` (`scripts/e2e_smoke.py`), and targeted checks for scoped capabilities (`403 insufficient_scope`), revocation/expiry, `/agent.md?token=...`, integration registry/config/test/call flows, and rate limiting behavior.
2. With credentials/deploy access: validate real Colab MCP, GitHub MCP, and Universal API upstream behavior; run `make prod-test` (`scripts/production_test.py`) for live CodeSandbox as applicable; perform Render/Cloudflare deploy smoke (`/healthz`, dashboard, `/docs`, `/agent.md`, uploads/downloads, proxy/cookie/URL behavior) and reconnect verification.
3. Continue hardening/UX: richer real Colab runtime/session/GPU/execution telemetry in console when authorized/available, broader diagnostics/log visibility, and responsive/accessibility polish without breaking compatibility.

### Post-snapshot hardening pass (2026-11-20, this session)

- Provisioned `.venv` from `requirements-dev.txt` and `bridge/node_modules` via `npm ci`; validation is no longer blocked by missing deps. Final validation: **49 pytest**, **20/20 e2e**, Ruff clean, static export complete.
- **Security fixes:** scope normalization is fail-closed (unknown scopes grant nothing), non-list principals deny, 403s now return the stable `insufficient_scope` envelope with `required_scope` details; orchestration requires both `orchestrate` and `sandbox`; `/agent-guide` no longer embeds the static control token (only generated keys); Universal API named endpoints ignore caller path/method/headers, absolute paths are rejected, outbound URLs are scheme/private-IP/DNS-answer validated (loopback only outside production), redirects disabled, secrets only attach to the pinned configured host, timeouts bounded, JSON responses capped, secret-bearing URL query parameters redacted; secret masking covers `Authorization`/auth/cookie-style keys and nested lists, including `GET /api/v1/integrations/universal-api/endpoints`; `test_integration(health_path=...)` and `POST /health` default-request bugs fixed; non-string integration tokens no longer crash readiness checks.
- **Deploy fixes:** `render.yaml` no longer sets `FORWARDED_ALLOW_IPS: "*"`; the production entrypoint no longer passes `uvicorn --proxy-headers` and now exits if the bridge never becomes healthy; `.env.example` documents previously missing bridge/proxy variables.
- **UI fixes:** mobile bottom nav now fits 5 items, distinct nav landmarks, `settings` icon added, error toasts use `role="alert"`, scope pickers make "Full access" mutually exclusive and submit an explicit no-scope marker when all boxes are unchecked, dashboard initial render uses real bridge health instead of a false offline badge, static export now includes the four new pages.
- **Docs:** `AGENT.md` documents scopes, `insufficient_scope`, `rate_limited`, the `GET .../universal-api/endpoints` route and the corrected `422 invalid_request` status; README test counts and deploy repo links updated; Ruff cleanup applied across app/tests/scripts.
- **Behavior changes to communicate:** orchestrate-only keys now get 403 without `sandbox`; legacy keys whose scopes are all unrecognized now have no access; named Universal API endpoints ignore caller `method`/`path`/`headers`; gateway redirects are no longer followed.
- **Still outstanding (deferred from agent audits):** real MCP `initialize`/SSE handshake and upstream tool discovery; live Colab/GitHub tool-name validation; distributed rate limiting and confirmation of proxy trust addresses for deployment; Node bridge behavior tests; `queued` task state and `spec_tier` cleanup; Alembic-style migrations; live credential/deploy verification.

### Universal Package Downloader pass (2026-11-20, this session)

- New modular plugin `app/features/packages/` (not a second MCP server): `schemas.py`, `detect.py`, `commands.py`, `bundle.py`, `download.py`, `bridge_adapter.py`, `service.py`, `router.py`, `errors.py`. Wired additively via `app/main.py` (`/api/v1/packages`), `BUILTIN_INTEGRATIONS` key `package_downloader`, and a new `packages` scope (`KNOWN_SCOPES`, `SCOPE_OPTIONS`, `AGENT.md`).
- Four MCP-style tools exposed: `download_package`, `install_package`, `resolve_dependencies`, `get_package_status`. Auto-detects distro/arch (APT first, then RPM/APK; pip/uv, npm/pnpm, Cargo on any distro) with explicit `target` override and compatibility checks.
- Offline flow: internet-connected MCP download service (via existing `call_mcp_http` gateway, SSRF/allow-list protected) fetches artifacts; control plane builds a tar.gz bundle with `manifest.json` + SHA-256 sums, stores it in a private 0700 dir, and pushes base64 chunks through existing bridge `fs/write` with `execute_tracked` task history. Install re-verifies checksums locally and in-sandbox, uses offline-only manager flags, and requires a one-time approval token. Cleanup via `DELETE /api/v1/packages/plans/{plan_id}` or `cleanup_after_install`.
- Download-service endpoint resolution fixed: `call_mcp_http` now accepts `endpoint_override`, and `call_download_service` passes `service_endpoint` explicitly so it wins over the integration's local `/api/v1/packages` endpoint. Tested with config containing only `service_endpoint` plus `access_token`.
- New `PackagePlan` ORM model tracks plans/status/approval hash (no token stored in plaintext), with best-effort `create_all` schema addition and test fixture cleanup.
- Docs updated: `AGENT.md` (scope, endpoints, config, 3.13 workflow, JSON tool schemas, tool map, prompt rules), `app/agent_prompt.py` section 14, `README.md` features/layout/test counts (60).
- Validation so far: `pytest -q` **60 passed**, `ruff check` clean, app import/route wiring verified. `make e2e`, `make demo`, compile/Node syntax re-check pending in final pass.

### Public friendly MCP pass (2026-11-20, this session)

- New router `app/routers/mcp_public.py` (wired in `app/main.py`) exposes JSON-RPC 2.0 `tools/call`, `tools/list` and `initialize` at dedicated paths `/Collab/MCP`, `/Sandbox/MCP`, `/Package/MCP`, `/GitHub/MCP`, `/UniversalAPI/MCP`, plus an all-in-one `/MCP` (alias `/UniversalMCP`). No AgentMesh bearer token is required; each tool is gated by its integration's `enabled` flag and, for external providers, `config_encrypted`. `tools/list` on `/MCP` only returns tools from enabled integrations, and `GET /MCP` reports `enabled`/`configured` and dedicated paths.
- Tool execution reuses the existing authenticated service functions (`app.routers.api/orchestrate/universal_api`, `call_colab_mcp`, `call_github_mcp`, package `service`), so task tracking, approval tokens and error handling stay identical. Errors are JSON-RPC: -32001 disabled, -32002 unconfigured, -32601 unknown tool/method, -32602 invalid params, -32000 application error (with `data.code`).
- Cloudflare `_worker.js` is a transparent proxy with no auth layer, so the public paths work through `https://agentmesh-aoq.pages.dev/...` unchanged.
- Docs: `AGENT.md` §3.14 (dedicated + universal, curl examples, error codes), endpoint table, tool map, prompt rules; `app/agent_prompt.py` §15; `README.md` feature/layout and test counts.
- New `tests/test_public_mcp.py` (17 tests) covers registration, no-token access with `CONTROL_API_TOKEN` set, tools/list/initialize, toggle gating, alias, all tool families via mocks, error translation, and toggle-state discovery. Test count now 77.
- Final validation: `pytest -q` **77 passed**, `make lint` clean, `make e2e` 20/20, `make demo` OK, compileall/node --check/bash -n clean. Commit `fc5f19a` pushed; Render deploy live.
- Deployment/domain fix: the old Cloudflare Pages project proxied to the suspended legacy Render service. Its production `BACKEND_ORIGIN` was corrected to `https://agentmesh-y4mf.onrender.com`, then the user requested a hostname rename with no alias. Exact `agentmesh.pages.dev` is reserved by an existing Cloudflare Access app (`8000015`), so a new Pages project named `agentmesh` was created and Cloudflare assigned `agentmesh-aoq.pages.dev`. The Worker was deployed there, verified (`/MCP`, `/Sandbox/MCP`, `/Collab/MCP` toggle error, `/healthz` all 200), the old `sandbox-commander.pages.dev` project was deleted (old URL now 530), Render `PUBLIC_BASE_URL` was updated, and all docs/config now use `https://agentmesh-aoq.pages.dev`.

### Website-managed authorization pass (2026-11-20, latest session)

- Single-owner website accounts: new `User`, `OAuthClientConfig`, `ProviderConnection`, `ToolPermission` models; `app/services/accounts.py` implements PBKDF2 password hashes, owner create/authenticate/change-password, encrypted Google OAuth client config, Google authorize URL + state verification + code exchange/refresh, GitHub PAT identity lookup, connection CRUD/activation, and tool-permission helpers.
- New `app/routers/accounts.py` (`/signup`, `/login`, `/logout`, `/account`, `/account/password`) and `app/routers/connections.py` (`/connections`, Google OAuth config/start/callback, GitHub PAT form, activate/enable/delete, tool toggles), with CSRF checks and session rotation; templates `account.html`/`connections.html` and navigation links added.
- `require_site_auth` is session-first with legacy Basic fallback; once an owner exists there is no anonymous dashboard access. Production no longer requires `DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD` (`app/config.py`, `render.yaml`); provider secrets are entered in the website, never in `.env`.
- Friendly MCP endpoints resolve the active website connection first (`colab`, `github`) while keeping legacy `Integration.config_encrypted` as fallback. `tools/list` hides disabled tools and `tools/call` returns JSON-RPC `-32003`; aliases (e.g. `list_sandboxes` → `sandbox_list`) use canonical permissions. Internal Colab/GitHub/Universal API/package routes enforce the same tool toggles.
- Docs/static demo updated: `AGENT.md` §3.15 plus error/security/troubleshooting tables, `README.md`, `docs/HOSTING.md`, `app/agent_prompt.py`, `.env.example`, and `scripts/export_static.py` (new `connections.html`/`account.html` pages plus link rewrites).
- `tests/test_accounts.py` adds 6 tests (owner lifecycle/CSRF, owner-only signup, encrypted Google OAuth config/callback tokens, encrypted GitHub PAT with active selection, active-connection override + tool-toggle/alias enforcement, focused auth layout); `tests/conftest.py` truncates the new tables. Total test count: **83**.
- Focused auth UI follow-up: `/signup` and `/login` now use dedicated `app/templates/auth_base.html` + `auth.html` layouts instead of the authenticated dashboard shell — centered card, no primary/bottom nav or dashboard footer, inline flash alerts, accessible show/hide password toggles, autofocused email, validation hints, and cross-links. `account.html` is now account-management-only; `app/static/js/app.js` handles password toggles.
- Validation after the auth UI pass: `git diff --check`, `make lint`, `pytest -q` 83 passed, `compileall`, `node --check cloudflare/pages/_worker.js`, `bash -n scripts/*.sh`, `make e2e` 20/20, `make demo` all clean.
- Committed as `911560a` ("Add website-managed accounts, provider connections, and tool access controls") and pushed to `origin/main`; subsequent auth UI polish is committed on top. The push needed explicit auth because the environment's default `GITHUB_TOKEN` belongs to a different account; the GitHub PAT used for the push was pasted in chat and must be rotated.
- Pending: Render/Cloudflare live verification of `/signup`, `/login`, `/connections`, `/MCP`, `/Collab/MCP`, `/GitHub/MCP`; static demo redeploy if Cloudflare Pages does not auto-rebuild.

### Supabase schema & deployment fix (2026-11-20)

- Live site initially returned 500 on every human page (`/`, `/signup`, `/login`, `/connections`, `/account`, `/MCP`) because the four new website tables did not exist in Supabase. `create_all` had created only the original tables — the deployed Render image was running code from before the new models were added.
- Confirmed via Supabase Management API (`GET /v1/projects/{ref}/database/query/read-only`) that only `integrations`, `api_keys`, `agent_files`, `sandbox_profiles`, `task_runs`, `render_keepalive` existed.
- Created `supabase/migrations/20261120000000_agentmesh_owner_and_connections.sql` with `CREATE TABLE IF NOT EXISTS` for `agentmesh_users` (namespaced to avoid Supabase's common `public.users` collision), `oauth_client_configs`, `provider_connections`, `tool_permissions`; applied it via the Management API write endpoint (`POST /v1/projects/{ref}/database/query`).
- First migration used `integer` for boolean fields, which broke `/MCP` on PostgreSQL with `argument of IS TRUE must be type boolean, not type integer` (`active_connection` uses `.is_(True)`). Fixed by changing `User.is_owner`, `ProviderConnection.is_active/is_enabled`, and `ToolPermission.enabled` to SQLAlchemy `Boolean` in `app/models.py` and `boolean` in the migration; altered the live Supabase columns (drop default → cast `USING col <> 0` → set new boolean default).
- Verified after fix: `/`, `/signup`, `/connections`, `/MCP`, `/UniversalMCP`, `/GitHub/MCP`, `/Collab/MCP`, `/Sandbox/MCP`, `/Package/MCP`, `/healthz` all 200; `/login` and `/account` correctly 303 → `/signup` while setup is open.
- Validation after fix: `git diff --check`, `make lint`, `pytest -q` 84 passed, `compileall` clean. Committed as `6ebe507` ("Fix Supabase boolean columns for website account schema") and pushed; Render auto-deploy triggered.
- Docs: `docs/HOSTING.md` now links the migration file and explains the namespaced owner table + explicit Supabase apply path.
- Stitch design project created and linked: `AgentMesh Design System`, id `14389163257652180573`, bound in `.stitch.json` (committed in `deb6412` together with the 18 installed skill files). Capture from the live deployed site is the next step (all routes selected by the user).

## UI/UX redesign (2026-11-20, commit `7b5ba73`)

- Full audit and redesign of all 11 pages + auth screens: plain-language labels, short descriptions, no placeholder sections or architecture essays, no inline styles, no decorative badges/metadata.
- Navigation simplified to five primary links (Overview, Accounts, Integrations, Colab, Files) plus a More dropdown / mobile More sheet that keeps all 11 pages reachable; menus close on outside tap or Escape.
- Progressive disclosure: advanced settings, JSON config, tool lists, access levels and "already have a key" forms moved into `<details>`. Shared helpers added in CSS (`.list-top`, `.list-main--grow`, `.panel--full`, `.hint-list`, `.check-row`, `.scope-grid`, `.status-line`, `.card--narrow`).
- Page identity: Overview (status + shortcuts), Connected accounts (sign-ins + per-tool access), Integrations, Colab, Developer tools, Access keys, Agent connections, Security, Agent setup. Copy-only tests updated to the new wording; all form actions and field names preserved.
- Verified: `pytest -q` 84 passed, Ruff/compileall/`node --check` clean, grayscale CSS scan clean, all routes render without inline styles or horizontal overflow at 390px and 1440px, More menu lists 11 links and closes correctly.
- Pushed to `main` and confirmed live at `https://agentmesh-aoq.pages.dev` (new headings/nav/CSS markers, all public MCP endpoints 200, live responsive checks 0 failures). Updated `DESIGN.md` uploaded to Stitch (`state: READY`); Stitch screen regeneration to the new layout is still pending.

## GitHub full-control expansion (2026-11-20)

- Research reference added at `docs/GITHUB_CONTROL_REFERENCE.md`: credential/scope matrix, all official MCP toolsets and tools, REST calls for releases/assets, Actions artifacts and GitHub Packages, plus AgentMesh gap analysis and sources.
- `app/services/github_catalog.py` declares 4 legacy aliases, 99 official MCP tools and 14 AgentMesh REST tools (117 controls total). `/connections` lists every tool in grouped `<details>`; `/integrations` has structured GitHub toolset/header controls.
- `app/services/github_rest.py` executes release, artifact, archive and package operations with the active website PAT, streams binaries into AgentMesh file storage and returns tokenized download URLs. Packages require a classic PAT with `read:packages`.
- Active connection credentials now merge with legacy integration config instead of replacing it, so website-managed `X-MCP-*` headers and endpoints survive token rotation. Both `/GitHub/MCP` and `/api/v1/integrations/github-mcp/*` use the active connection with legacy fallback.
- Verified locally: Ruff clean, compileall clean, `pytest -q` 89 passed (new tests cover catalog, header merge, REST release call, controls form and UI visibility).

## Project workspaces (2026-11-20, commit `1d4d57f`)

- Added true project isolation. Each project has its own provider connections, active/default account selection, tool permissions (all 117 GitHub controls included), integration settings, API keys, sandboxes, task runs, files and package plans.
- Machine-facing URLs are project-scoped: `/{project_id}/Collab/MCP`, `/{project_id}/GitHub/MCP`, `/{project_id}/Sandbox/MCP`, `/{project_id}/Package/MCP`, `/{project_id}/UniversalAPI/MCP`, `/{project_id}/MCP`, `/{project_id}/api/v1/...`, and `/{project_id}/auth/google/callback`. Unprefixed machine URLs keep resolving `default`; unknown project ids return 404.
- Website dashboard uses a session project switcher and a `/projects` management page. Generated `/agent.md` token URLs include the selected project prefix. Generated API keys are project-bound; a key from project A cannot call project B's prefixed API.
- OAuth state and Google callback paths are project-scoped, so parallel Colab/GitHub connection flows do not collide. Dashboard sandbox actions now reject IDs belonging to another project.
- Supabase migration `20261120110000_agentmesh_project_workspaces.sql` was applied and verified live: all nine scoped tables have `project_id`, all five project-scoped unique indexes exist, no old global indexes remain, and the `default` project row exists. The migration was re-run successfully to confirm idempotency.
- Follow-up cleanup: removed the duplicate `Current project` badge from `/projects` and changed the sign-in field to accept the existing `commander` username as well as an email address. Seeded the website owner account in the production database with the supplied username/password pair so website management is usable again.
- Validation: `ruff check app tests` clean, `compileall` clean, `pytest -q` **105 passed**, `node --check bridge/src/server.js` clean, `git diff --check` clean. Pushed to `origin/main`; later live deploys superseded this commit.
- Live verification on `https://agentmesh-aoq.pages.dev`: login succeeds; `/projects` creates, switches and deletes a temporary project; project-prefixed `tools/list` and GET info endpoints resolve correctly; unknown project ids return 404; all public MCP paths return their expected tool counts (`/MCP` 13, `/Sandbox/MCP` 9, `/Package/MCP` 4, collaboration/GitHub/UniversalAPI follow current connection state).

## UI/UX compatibility pass (2026-11-20, commits `0092765`, `0f63fcc`, `db314f5`)

- Audited all 12 dashboard/auth-adjacent routes at `1280x800` and `390x844` with Playwright before and after changes. The audit measured overflow, control heights, tap targets, labels, duplicate IDs and grayscale values.
- Unified one `--control-h: 44px` token across buttons, small buttons, inputs, selects, icon buttons, nav links, details summaries, project chip and checkbox rows. Removed the old `30/36/40/42/46px` mix.
- Checkboxes are now `18px` boxes inside `44px` clickable `label.check-row` rows. Selects share button height and use a custom achromatic chevron. Inline help and footer links keep a `36px` minimum.
- Fixed mobile glitches: long tool names in `.hint-list`, `.quiet-note` and checkbox rows now wrap instead of widening the page; closed More panels are explicitly hidden so they cannot expose off-screen controls.
- Fixed strict-grayscale violations: `rgba(9,9,11,...)` and `rgba(17,17,19,...)` became achromatic `rgba(10,10,10,...)`.
- Final audit: 0 horizontal overflow, 0 non-grayscale elements, 0 unlabeled controls across both viewports; all standard controls measure `44px` (the only smaller measured inputs are the hidden file input and the visual `18px` checkbox, both inside full-size labels).
- `DESIGN.md` was updated with the shared control-height rules and re-uploaded to the linked Stitch project (project `14389163257652180573`, design system `4515260fdad840e2890bc83ec6fa0416`). Local Stitch capture artifacts are now ignored via `.gitignore`.
- Validation after changes: `ruff`, `compileall`, `pytest -q` **105 passed**, `node --check`, `git diff --check` clean. Pushed to `origin/main`; Render deploy `dep-dc05t58ae00c73av4srg` is live for commit `db314f5`.

## Premium light/dark UI pass (2026-11-20, this session)

- Full project audit: FastAPI + Jinja + SQLAlchemy control plane, Node bridge, 12 dashboard/auth routes, 1593-line shared CSS, five-link top nav plus More sheet, and 105 passing tests. Previous UI pass was strict monochrome dark; user chose a Fluent 2 / Material 3-inspired light-first system with a restrained blue accent (GATE case study explicitly not used as reference).
- Rewrote `DESIGN.md` as a light-first token system (soft neutral canvas, white surfaces, blue accent, semantic status colors, layered elevation) with full dark-theme token parity. Replaced every hardcoded dark-only color literal in `app/static/css/app.css` with semantic tokens; added `:root[data-theme="dark"]` and `@media (prefers-color-scheme: dark)` support.
- Added a theme toggle in the top bar and auth header (`data-theme-toggle`), persisted in `localStorage` as `agentmesh-theme`; OS preference is the default until the user chooses. Fixed SVG icon visibility by using `setAttribute/removeAttribute("hidden")` (SVG elements do not honor the `hidden` IDL property).
- Mobile polish: 64px translucent app bar, accent-tinted project chip chevron and active nav pills, elevated bottom navigation bar and More bottom sheet, accent focus rings, green/red semantic toasts and badges, tabular stat numerals, safe-area insets for top bar/auth header, accessible theme toggle labels.
- Updated `base.html`, `auth_base.html`, `scripts/export_static.py` shells to `color-scheme: light dark` with media-specific `theme-color` values.
- Verified with Playwright at 1440x900 and 390x844 in both OS schemes: 12 routes each 200, zero horizontal overflow, zero sub-44px controls, primary button/ink contrast 5.17:1 light and 8.96:1 dark, faint text 4.59:1 on canvas, More sheet exposes all 12 links, toggle persists across reload, icons/labels stay in sync.
- Validation: `make lint`, `compileall`, `node --check app/static/js/app.js`, `git diff --check`, `pytest -q` 105 passed, `make demo` all clean.

## Full management-plane redesign (2026-11-21, commit `6bdbcb9`)

- Extended the light/dark workspace across the entire management plane, not just Overview: new authenticated pages for sandboxes with an execution workspace, seven-stage parallel orchestration, the 117-control GitHub catalog, Universal API named endpoints/calls, and the eight-step approval-gated package workflow. Projects, files, Colab, MCP, connections, integrations, keys, agent guide, developer tools and security were brought onto the same shell with breadcrumbs, Basic/Advanced/Expert disclosure, real search/filtering and empty/error states.
- Added `app/routers/ui_actions.py`: session-authenticated, CSRF-protected JSON actions that delegate to the existing services and APIs, so every new control performs its real action without exposing provider secrets to the browser. Added `app/routers/workspace_pages.py` for the new authenticated pages. Shared project choices are injected by `database.py`/`templating.py` so the top-bar selector works on every page.
- Fixed functional bugs found during QA: project switching now uses the selected ID, confirmation dialogs prevent native submission before awaiting (so cancel/confirm both work), the dependent-task warning finds its form, repeatable rows insert correctly, async action URLs were added to all forms, and `/MCP` is accepted by the named MCP action endpoint.
- Validation: `pytest -q` 106 passed, `make lint`, `compileall`, `git diff --check`, `make demo` clean. Playwright responsive QA covered 108 page/viewport/theme combinations with zero issues. Functional Playwright QA covered 10 flows (project create/switch/search/delete confirmations, GitHub search/filter/permission toggles, orchestration warning/submit/rows, Universal API calls, package plans) with zero failures.
- Pushed to `adittaya/agentmesh` using the `adittaya` gh credential because the default `GITHUB_TOKEN` belongs to another account. Render auto-deployed; public `https://agentmesh-aoq.pages.dev` serves the new JS bundle, and `GET`/`HEAD /healthz` return 200 on both the public front door and the private Render origin. Updated `docs/DOCUMENTARY.md` as the source of truth; refreshed public GoFile copy: `https://gofile.io/d/BHGfjxGp`.

## 2026-12-10 live-fix + migration-plan session (this session)

### Pushed fixes
- `c72106c` `Make agent file dropzone public and harden storage routing`:
  - Removed API-scope auth from agent file dropzone routes so agent uploads work without API token: `POST /api/v1/agent/upload`, `GET /api/v1/agent/files`, `DELETE /api/v1/agent/files/{token}` made public (`app/routers/agent_files.py`). Download remained tokenized/public.
  - Hardened storage (`app/services/files.py`): fixed R2 client init bug (`debug=False` removed), wired R2 upload/download/delete, added safe backend selection (R2 preferred when configured; fallback to Supabase on R2 upload failure when Supabase enabled). Added R2 config fields (`r2_bucket`, `r2_endpoint`, `r2_public_url`) in `app/config.py`.
- `879c6a4` `Prefer Cloudflare R2 storage with safe fallback`: made R2 preferred when configured (Cloudflare-first) while keeping safe fallback.
- `098bf77` `Add Cloudflare D1 binding for agentmesh`: created Cloudflare D1 DB `agentmesh-db` (id `156e2193-0e09-4144-b9bc-663bd78426fc`, APAC) via API and bound it in `cloudflare/wrangler.toml` (R2 bucket binding commented pending account R2 enablement).

### Verified locally
- `python3 -m py_compile` passed for changed files.
- Local TestClient: upload without auth `201`; download `307` signed URL; content matched. 1MB upload/download matched. Chunked/range download (`206`+`206`) reassembled and matched exactly.
- Cloudflare API token verified for account access (Pages/workers/D1 ok). R2 bucket creation blocked by account state: `403 code 10042 "Please enable R2 through the Cloudflare Dashboard"` (billing activation required; cannot be done via API/token). No secrets printed.

### Important live/deploy reality
- Live `https://agentmesh-aoq.pages.dev` still serves old code until redeploy (hosted upload returned 401 before deploy). Pushed commits need deploy.
- Current production file-byte path remains: client/Colab -> Cloudflare Worker proxy -> Render FastAPI -> Supabase Storage. This is the real upload/download bottleneck (Render bandwidth/sleep/timeouts, Supabase free limits 50MB upload/1GB stored/5GB egress, Worker proxying full bodies). DB stores metadata only (not file bytes). App allows 2GiB streamed uploads (`max_upload_bytes`).
- User constraints for next migration: Gemini custom MCP client (sandbox network-restricted, cannot run curl); all execution/file work must happen in Google Colab. MCP must stay Gemini-compatible. Need compact MCP outputs (previews + artifact refs), no large payloads.

### Requested target architecture (plan requested, do not blindly rewrite)
- Frontend: Cloudflare Pages (keep). Backend: Cloudflare Workers + TypeScript + Hono + MCP SDK. DB: Cloudflare D1 (replace Supabase Postgres). Auth: Better Auth + Google OAuth (replace Supabase Auth). File storage: Tigris S3-compatible object storage. Execution: Google Colab (keep). Large transfers: direct multipart presigned upload/download between Colab and Tigris (bytes never through backend/DB). Output handling: compact previews + artifact references via MCP. Remove Render/Supabase deps; prioritize free tier/no billing.
- Migration plan must be proposed after inspection; keep existing functionality working during migration (no big-bang rewrite).
- `d85f21f` added S3-compatible/Tigris-ready direct presigned artifact endpoints (`POST /api/v1/agent/uploads/init`, `POST /api/v1/agent/uploads/complete`, `GET /api/v1/agent/files/{token}/download-url`) and generic S3 config (`S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET`, `S3_REGION`, `S3_PUBLIC_URL`, `S3_FORCE_PATH_STYLE`). Presigned mode avoids exposing Supabase service-role headers; bytes go direct client/Colab<->storage when S3 configured.

## Repository Notes
- Working tree is clean on `main`, pushed to `adittaya/agentmesh`. The default environment `GITHUB_TOKEN` belongs to a different account, so pushes require explicit auth (`gh auth token --user adittaya` or an equivalent credential).
- `.env.example`, `render.yaml` and deploy-facing docs/config now keep provider credentials website-managed; deploy-critical service names/origins/DB defaults are preserved for compatibility. Rotate all credentials previously pasted in chat before production use.

## Historical Notes (pre-AgentMesh platform pass)
- Earlier snapshots (2026-11-10 and prior in git history) document the original sandbox-commander Render/Supabase/Cloudflare/Firebase state, prior test counts, and earlier feature milestones. Refer to git history and previous revisions of this file for that baseline.
