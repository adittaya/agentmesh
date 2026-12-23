# AgentMesh — Unified Agent & Operations Guide

AgentMesh is an MCP bridge and control plane for AI agents. It gives clients a
stable JSON/HTTPS surface for Colab execution, file transfer, GitHub, Google
Drive, and external API calls without exposing provider credentials.

This is the **single source of truth** for agents and operators. All other
agent-facing Markdown has been consolidated here.

> Core rule: **large bytes move directly between Colab and Tigris.**
> MCP messages carry only small JSON, artifact references, and short previews.
> Never send file bytes through Gemini, the Worker proxy, or the database.

---

## 1. Live surface at a glance

| Item | Value |
| --- | --- |
| Public host | `https://agentmesh-aoq.pages.dev` |
| Front door | Cloudflare Pages + Worker (`cloudflare/pages/_worker.js`) |
| Backend fallback | Render FastAPI (`BACKEND_ORIGIN` is a Worker secret) |
| Metadata DB | Cloudflare D1 `agentmesh-db` (`156e2193-0e09-4144-b9bc-663bd78426fc`), bound as `DB` |
| Legacy DB | Supabase Postgres (`DATABASE_URL`) for the legacy dashboard/API |
| Object storage | Tigris S3-compatible bucket; metadata mirrored to `__agentmesh_meta/` |
| Execution | Google Colab via the connected Google account |
| Edge console | `https://agentmesh-aoq.pages.dev/console` |

The Worker handles artifact/presign routes and the edge console itself; every
other path is proxied to the FastAPI backend. Public MCP and artifact endpoints
are intentionally **unauthenticated** — access is controlled by each project's
website toggles and by capability tokens, not by a bearer token.

### What is retired

- The CodeSandbox/Node bridge is retired (`app/services/bridge.py`). The
  `sandbox_*` tools are compatibility aliases over Colab.
- `/sandboxes` and `/orchestration` redirect to the Colab pages.
- R2 was evaluated but bucket creation is blocked by account billing (`10042`);
  Tigris is the active storage target.

---

## 2. Connection and project workspaces

| Item | Value |
| --- | --- |
| Base URL | `{BASE_URL}` (your deployment) |
| Auth | `Authorization: Bearer <ACCESS_TOKEN>` |
| Alternate auth | `X-API-Key: <ACCESS_TOKEN>` |
| Token sources | Dashboard-generated API key, or static `CONTROL_API_TOKEN` |
| Tokenized manifest | `GET /agent.md?token=<ACCESS_TOKEN>` embeds the token in examples |
| Public docs | `GET /docs` (OpenAPI), `GET /agent.md` (this guide) |
| Health | `GET /healthz` (liveness/readiness), `GET /api/v1/health` (authenticated) |

Every `/api/v1/*` endpoint except the public download URL requires a token when
`CONTROL_API_TOKEN` is configured. Dashboard-generated keys can expire or be
revoked. In local development the token may be blank; never expose that
configuration to a network. For example, `GET {BASE_URL}/api/v1/sandboxes`
lists the profiles belonging to the selected project.

```bash
export SC_BASE="http://127.0.0.1:8000"
export SC_TOKEN="replace-with-your-control-plane-token"

curl -s "$SC_BASE/api/v1/sandboxes" \
  -H "Authorization: Bearer $SC_TOKEN"
```

### Project workspaces

Projects are isolated workspaces with their own accounts, tool permissions,
keys, sandboxes, and files. Insert a project id after the base URL to address a
non-default workspace:

```bash
export SC_BASE="https://<domain>/<project_id>"
curl -s "$SC_BASE/api/v1/sandboxes" -H "Authorization: Bearer $SC_TOKEN"
```

The default project is named `default`. Its unprefixed URLs are kept for
compatibility: `/Collab/MCP` and `{ROOT_BASE_URL}/api/v1/...` both address the
default workspace. For any other project use the prefixed form, for example
`/{project_id}/Collab/MCP` or `/{project_id}/GitHub/MCP`. Public MCP endpoints
never require an AgentMesh bearer token; they are controlled by that project's
website toggles and active provider account.

Dashboard-generated keys are project-bound: a key for project A cannot call
project B's prefixed API. `CONTROL_API_TOKEN` is the cross-project break-glass
credential.

### Scoped capabilities

Dashboard keys are scoped; `CONTROL_API_TOKEN` has full access. Unknown scopes
are ignored; a key with no recognized scopes has no API access.

| Scope | Required for |
| --- | --- |
| `sandbox` | Sandbox profiles, run/files/specs/status/resume/hibernate, `/api/v1/health` |
| `files` | Artifact upload/list/delete (download URLs are public capability tokens) |
| `orchestrate` | `/api/v1/orchestrate/parallel` (also needs `sandbox`) |
| `integrations` | Integration registry and tool discovery |
| `colab` | Google Colab GPU MCP tools |
| `universal_api` | Universal API Bridge calls |
| `github_mcp` | GitHub MCP tools |
| `google_drive` | Google Drive MCP tools |
| `packages` | Package tools and plans |
| `admin` | Alias for all capabilities |

A denied call returns HTTP 403 with code `insufficient_scope`; excess calls on
`/api/v1/*` return HTTP 429 with code `rate_limited` (180/min per client+token,
in-process and best-effort).

---

## 3. MCP endpoints and protocol

Public endpoints take **POST JSON-RPC 2.0**. They need no bearer token:

- `POST {BASE_URL}/Collab/MCP` — Colab tools (default project)
- `POST {BASE_URL}/Sandbox/MCP` — legacy `sandbox_*` aliases (Colab-backed)
- `POST {BASE_URL}/Package/MCP`, `POST {BASE_URL}/GitHub/MCP`,
  `POST {BASE_URL}/Drive/MCP`, `POST {BASE_URL}/UniversalAPI/MCP`
- `POST {BASE_URL}/MCP` (alias `/UniversalMCP`) — all enabled tools in one endpoint
- Prefix any of them with `/{project_id}` for a non-default project
  (e.g. `POST {BASE_URL}/ritam-gaming/Collab/MCP`)

`GET /Collab/MCP` is only a status probe. Browser `GET /mcp` falls through to
the dashboard/login page; a 401 there means "not logged into the dashboard",
not "MCP is broken". The correct host is `agentmesh-aoq.pages.dev` —
`mesh-aoq.pages.dev` does not resolve.

The website's **MCP route management panel includes a tap-to-copy button** for
the MCP URL. It is required and must be preserved.

### JSON-RPC contract

```json
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"colab_list_runtimes","arguments":{}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":4,"method":"ping"}
```

- `notifications/*` → `204`; `ping` → `{}`; `initialize` → server info with
  `tools` capability.
- `tools/list` contains only tools enabled in that project's website toggles
  and supported by the active connection.
- Errors: `-32601` unknown tool/method, `-32001` integration unavailable,
  `-32002` provider/account error, `-32003` tool disabled by toggle.
- Unknown tools and missing integrations return JSON-RPC errors, never HTTP 500.

### Self-repair tool

| Tool | Call | Result |
| --- | --- | --- |
| `system_fix_guide` (alias `agentmesh_system_fix_guide`) | `tools/call {name: "system_fix_guide", arguments: {problem?, include_live_checks?, brief?}}` | Ordered repair guide, safe non-secret live diagnostics, symptom-targeted fixes |

It is handled at the edge before backend fallback, so it works when Render or
Colab is degraded. Example symptoms: `create_runtime quota`, `401 on /mcp`,
`unknown tool`, `artifact list broken`. Use `brief: true` for a compact answer.
Diagnostics expose only config names/status — never secret values.

### AI model MCPs

The website also hosts provider-based and universal MCPs for language/model
providers. These are **separate from the tool MCPs above** and follow the same
POST JSON-RPC contract:

- `POST {BASE_URL}/AI/{slug}/MCP` — no AgentMesh bearer token, no project
  prefix. `{slug}` is the unique id set in AI → MCP Instances.
- `GET {BASE_URL}/AI/{slug}/MCP` — status probe (instance name, type, policy,
  providers, transport, methods).
- Website management: **More → AI Infrastructure** (14 sections). All state is
  per-project and lives in the `ai_*` tables.

Two instance types:

- **Provider-based** — locked to exactly one provider. It can never route to a
  different provider, even if cross-provider failover is enabled.
- **Universal** — may route across the providers selected on the instance.
  Agents request a stable logical alias (e.g. `universal-chat`) and routing
  picks a physical implementation by policy.

Built-in providers: OpenRouter, Gemini, Groq, OpenAI, Anthropic, DeepSeek,
xAI Grok, Mistral, Together AI and Fireworks. Each has its own base/discovery
URL overrides, operations and adapter. **Custom providers** can also be added
under AI → Providers: you supply the id, base URL, model-list path, protocol
adapter (OpenAI-compatible / Gemini / Anthropic), auth header and scheme, and
the operations it supports. Nothing about a custom provider is hardcoded.
Provider keys are Fernet-encrypted, never rendered after storage, and may be
stored multiple times per provider with rotation, cooldown and circuit breakers.

Routing policies: `priority` (higher number first), `round_robin`,
`lowest_cost`, `lowest_latency`, `health_based`, `automatic_failover`. Model
capabilities come from live provider metadata plus administrator overrides —
never from model names. Tools are advertised only when an enabled model has the
capability; unsupported operations are rejected, never emulated.

API credentials do not have a priority list. The provider's keys are rotated
by least-recent use, preferring keys with remaining provider-advertised RPM/RPD
budget for the requested model. These model limits are advisory rotation hints;
the provider's response remains authoritative. If a hinted model gets a
key-scoped quota rejection, the gateway makes one immediate confirmation call
on that same key. A second rejection parks that key until the next UTC daily
reset, when it becomes eligible again automatically. An accepted confirmation
clears the cooldown. Account-wide limits are not bypassed by rotating keys.
Model and profile routing priorities still control implementation selection;
they do not order API credentials.

**Capability intelligence engine** (`app/ai/discovery.py` + `app/ai/scanner.py`
+ `app/ai/capabilities.py`). Discovery runs a five-stage pipeline: discovery →
enrichment → capability normalization → verification → synchronization. Each
provider has a **discovery adapter** implementing a common interface (catalog
retrieval, pagination, raw-response retention): OpenRouter/Gemini/Anthropic/
xAI have dedicated adapters; OpenAI-shaped providers share one; unknown and
custom providers fall back to a generic adapter that probes every known
envelope (`data`/`models`/`result`) and follows whichever pagination token a
response carries. Raw payloads are always preserved verbatim so the catalog can
be re-evaluated when providers add fields.

Capabilities live in a **dynamic registry** (8 categories, 60+ keys) — data, not
schema. New capabilities register at runtime (Catalog → *Register a new
capability*) or persist in `ai_capability_definitions` and reload at startup;
the model schema never changes. Every detection is **four-state** — supported /
unsupported / conditional / unknown — with evidence records (source, method,
confidence, observation time). A capability a provider never mentioned stays
*unknown*; it is never marked unsupported. Provider-reported and
administrator-override signals are kept distinct, and overrides are re-applied
on every rescan so they can never be erased. Input and output modalities are
stored separately (image *input* is understanding; image *output* is
generation), and reasoning configuration (effort tiers, token budgets, adaptive
modes), supported parameters and per-model API endpoints are discovered and
preserved. Scans run in `full`, `incremental` (only changed payloads),
single-model `refresh` and opt-in `scheduled` modes; every run is recorded in
`ai_discovery_runs` with per-stage counts and errors.

One-tap scanning: the **Scan models** / **Incremental sync** buttons on a
provider call its real `/models` endpoint with a stored key and import every
model it returns, along with each model's **varieties** (named configurations
such as reasoning-effort tiers `low/medium/high`, a `thinking` mode, or
provider-listed routing/serving suffixes like `:batch`). Variety names are
captured verbatim from provider metadata or entered by the admin — never
pre-selected or renamed. Selecting a variety when calling a model merges its
captured option patch into the request. Every model has a detail page
(`/ai/models/{id}`) with tabs for overview, four-state capabilities with
evidence, variants, parameters, endpoints, pricing, raw metadata and discovery
runs.

Navigation is seven areas: **Overview, Providers, Model Catalog, Model Profiles,
MCP Endpoints, Universal Models, Settings**. Advanced configuration (routing,
analytics, health, error logs) lives under Settings; capability taxonomy lives
under Model Catalog. Legacy `/ai/*` URLs redirect to the new routes.

Operator flow: **Add provider → add API key → Scan All Models → activate models
→ create Model Profiles → create an MCP endpoint → copy its URL.** Agents only
need that URL; they never supply provider keys. The AI Overview page shows this
as a setup flow that tracks real progress.

Central concept — **Model Profiles**: a reusable, named configuration under a
provider that binds a model to *how* it is served — a specific credential (or
automatic rotation across the provider's keys), an optional model variant, an
optional base URL override, and a routing priority. One provider hosts many
profiles; MCP endpoints (provider-based or universal) attach profiles rather than
raw models. This is what makes "another configuration from the same provider"
cheap.

Workflow accelerators:

- **Profile API URL** — `/p/{project_id}/{profile_slug}/v1` is project-qualified,
  so profiles with the same slug in different projects cannot collide. Its
  bearer key is generated on the profile detail page and shown once.

- **Add API key** — open the provider and click *Add API key*; keys rotate and
  fail over automatically. No new provider connection is created.
- **Duplicate** — providers often meter quotas per model. Duplicate an MCP
  endpoint *or* a Model Profile to clone its configuration under a fresh id
  (hash-suffixed automatically, or your own). Secrets are never copied — a
  duplicated profile references an existing credential you choose, then you swap
  the model or variant. Copies are live immediately. Profiles retain their
  source profile ID, so routing can identify related copies even after rename.
- **Test** — an endpoint's detail page has a live playground that runs one real
  request through the routing engine (same keys, rotation and failover as a live
  agent call) and reports which model/key served it.

### Resilience: key rotation, quota handling and retries

Every execution runs behind a three-part resilience layer so callers usually get
a result instead of an error. The pieces are separate modules but integrated:

- **Quota tracking (`app/ai/quota.py`)** classifies each failure into an explicit
  category — RPM, TPM, daily, monthly, credits, account-wide, invalid, overload,
  server, timeout, network or permanent — decides whether the limit is
  key-scoped or account/org-wide, and computes the pause. Provider-project
  quotas are key-scoped because each API credential belongs to its own project.
- **Key rotation (`select_credential` / `apply_quota_state`)** picks eligible
  keys by least-recent use or health, skips disabled, invalid and cooling-down
  keys, and prefers accounts with remaining provider-advertised RPM/RPD budget
  for the model. There is no API-key priority order. Key-scoped RPM limits pause
  the key for the provider's retry window (normally one minute); daily limits
  use a rolling 24-hour cooldown. The current request moves directly to another
  eligible key without a same-key confirmation call. On Postgres keys are read
  with a row lock so concurrent workers cannot both claim the same key.
- **Retry (`execute`)** retries transient, non-key failures (overload, 5xx,
  timeout, network) on the same key with exponential backoff, jitter and an
  overall deadline; honors `Retry-After`; rotates to another key for key-scoped
  limits; and never retries permanent 4xx. After overload, it tries enabled
  profile copies whose selected models support the same capability, cycling
  compatible copies while the request deadline remains. Every new request starts
  with its normally selected model again. Generation-style operations are not
  repeated on the same key after an uncertain result.

Key states shown in **AI → Health Monitoring**: `active`, `rate_limited`,
`quota_exhausted`, `temporarily_unavailable`, `invalid`, `disabled`. Cooled-down
keys restore automatically when their limit resets; `invalid` keys never
auto-heal and wait for an administrator. Per-key request counts and failover
events are recorded for accounting. Rotation only ever uses keys legitimately
configured for the project — it is not a way around account-level billing.

---

## 4. Tool groups

All tool calls use `tools/call` with `name` and `arguments`.

| Group | Tools | Notes |
| --- | --- | --- |
| Colab | `colab_*` | Execution, runtime/session, files, zip, grep, parallel, dropzone |
| Artifacts | `artifact_*` | Direct upload/download, multipart, list/stats/cleanup/delete/expiry |
| GitHub | `github_*` | Proxy to official GitHub MCP using active website PAT |
| Drive | `drive_*` | Proxy to official Drive MCP using active Google connection |
| Universal API | `universal_api_*` | Configured external HTTP endpoints |
| Package | `package_*` | Package plans and installs (Colab-backed) |
| Compatibility | `sandbox_*` | Legacy aliases over Colab; `/Sandbox/MCP` toggle still gates them |

Exact schemas are published by `tools/list` and defined in
`app/services/tool_schemas.py`. A tool present in source but missing at runtime
means the edge worker or backend is stale — redeploy.

---

## 5. Colab execution rules

Colab calls are proxied to `https://colaboratory.googleapis.com/mcp` using the
active website Google connection. Free-tier accounts are normal;
`SUBSCRIPTION_TIER_FREE` is informational, not an error.

- List capacity first: `colab_list_runtimes`. Reuse a runtime rather than
  creating one repeatedly.
- Runtime creation is Google-side quota-limited (about 2/min/user, plus
  capacity gating). On `429`/`quota`/`invalid argument`, stop retrying and
  create/attach the runtime in the Colab UI or CLI for the same Google account.
- `colab_create_session` and `colab_list_sessions` require
  `parent = "runtimes/<id>"`.
- `colab_execute_code` takes `session` **or** `runtime`, never both. Helper
  tools (`colab_system_info`, `colab_list_files`, `colab_file_info`,
  `colab_read_range`, `colab_write_chunk`, `colab_manage_file`,
  `colab_grep_files`, `colab_zip_files`, `colab_unzip_file`, `colab_run_file`)
  also take only one target.
- `colab_run_parallel` tasks are top-level objects:
  `{name, code, session}` or `{name, file_token, session}`, with optional
  `max_concurrency` 2–4. Do not nest `tool`/`arguments`.
- `execute_code` returns concatenated progress JSON (not SSE); the gateway
  decodes the last result object and caps results at 4 MB. Large stdout is
  truncated, so write results to a file in Colab and read them back with the
  file tools.
- Free-tier bursts can return `429 Execute Code requests per minute`; calls
  are retried with backoff (rejected calls never ran). Pace heavy bursts.
- `colab_exec_marker_missing` is usually transient: retry once with a smaller
  snippet and re-read the target path before declaring failure.
- Keep payloads compact: metadata, hashes, and capped previews only.

---

## 6. Artifacts and direct file transfer

### Single-put flow (do this)

1. MCP `artifact_upload_init` with `filename`, `content_type`, `size_bytes`,
   `expires_in`. Returns a token plus a presigned Tigris PUT URL (small JSON).
2. Inside Colab: `requests.put(upload.url, data=bytes, headers={"User-Agent": "Mozilla/5.0"})`.
   **No Gemini `curl`, no backend/DB byte proxy.**
3. MCP `artifact_upload_complete` with `token`, `size_bytes`, `sha256`.
4. MCP `artifact_get_download_url` with `token` → direct presigned GET URL.
5. Inside Colab: `requests.get(download_url)` and verify SHA-256 against the
   value returned by complete/download.

```python
import requests, hashlib
up = {"url": "https://...presigned..."}  # from artifact_upload_init
requests.put(up["url"], data=payload, headers={"User-Agent": "Mozilla/5.0"})

# after artifact_get_download_url
r = requests.get(download_url, headers={"User-Agent": "Mozilla/5.0"})
assert hashlib.sha256(r.content).hexdigest() == sha256
```

### Large/resumable transfers

Use `artifact_multipart_create` → presigned part PUTs from Colab → collect
ETags → `artifact_multipart_complete`. Abort failed uploads with
`artifact_multipart_abort`. Prefer this above ~2 GiB; the configured single
upload limit is `MAX_UPLOAD_BYTES` (default 2 GiB).

### Management tools

| Tool | Purpose |
| --- | --- |
| `artifact_list` | Inspect tokens, names, sizes, expiry, project |
| `artifact_storage_stats` | Count/bytes/expired totals before cleanup |
| `artifact_cleanup_expired` | Delete expired artifacts; use `dry_run: true` first |
| `artifact_delete` | Delete one artifact (object + metadata) |
| `artifact_update_expiry` | Extend/set expiry (`30m`, `24h`, `7d`, `never`) |

Metadata is dual-written to D1 `agent_files` and Tigris `__agentmesh_meta/*.json`,
read D1-first with S3 fallback. Default TTL is `FILE_TTL_DAYS` (7 days).

**Known open risk:** `GET /api/v1/agent/files` is unauthenticated for the agent
flow and currently lists tokens/download URLs for the default project. Anyone
with the list can fetch bytes. Gate listing behind an API scope while keeping
by-token download public.

---

## 7. Website control plane

- Legacy dashboard (Render): `/dashboard`, `/keys`, `/files`, `/mcp`,
  `/connections`, `/agent-guide`.
- Edge-native console (Pages/D1): `/console` and `/api/console/*`.
- `/console` manages the owner account, Google OAuth client id/secret and
  redirect URI, Google connections, and MCP endpoint URLs. Secrets are stored
  AES-256-GCM encrypted (`v1:` prefix) with `AUTH_SECRET`; the browser never
  receives them back.
- Edge sessions: opaque random tokens stored only as SHA-256 hashes in D1
  (`edge_sessions`), cookie `agentmesh_edge_session`, HttpOnly/Secure/SameSite=Lax,
  12h. PBKDF2-SHA256 uses 100k iterations (Cloudflare WebCrypto cap); legacy
  240k Python hashes are verified once through the backend and rehashed to 100k.
- OAuth flow: `/auth/google/start` → Google → `/auth/google/callback` (or
  `/{project}/auth/google/callback`). Edge console starts use `?edge=1` so the
  legacy dashboard's Connect button is not intercepted.
- Migrated Python/Fernet provider tokens cannot be decrypted at the edge:
  re-enter the Google client secret and reconnect Google once in `/console`.
- **Connections** chooses the active Colab/GitHub/Drive account; only one
  connection per provider is active, others remain standby. **MCP tool access**
  toggles apply to both dedicated and all-in-one MCP paths and to REST tool
  routes. Legacy integration-config credentials remain a fallback.
- Generated API keys produce a tokenized `/agent.md?token=...` capability URL;
  the MCP page and developer page show copy buttons for MCP URLs and that
  manifest URL. Treat copied text as a secret.

---

## 8. Deployment and verification

```bash
# Apply edge schema (once)
npx wrangler@4 d1 execute agentmesh-db --remote \
  --config worker/wrangler.toml --file worker/migrations/0003_edge_auth.sql
npx --yes wrangler@4 d1 migrations apply agentmesh-db --remote \
  --config worker/wrangler.toml

# Set secrets (read from stdin; never commit)
openssl rand -base64 48 | \
  npx wrangler@4 pages secret put AUTH_SECRET --project-name agentmesh
npx wrangler@4 pages secret put BACKEND_ORIGIN --project-name agentmesh
# S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY,
# S3_REGION, S3_FORCE_PATH_STYLE likewise

# Deploy the Pages worker + frontend
npx wrangler@4 pages deploy cloudflare/pages \
  --project-name agentmesh --branch main
```

Render is configured to auto-deploy from `main`; pushing the backend commit
starts its deploy. Keep disposable build output and caches under `/tmp` to
preserve workspace disk space. Keep source and configuration changes in the
repository.

Useful `make` targets: `test`, `node-test`, `lint`, `mcp-e2e`, `d1-export`,
`d1-migrate`, `d1-migrations`, `https`.

Verification to run after changes:

```bash
node --check cloudflare/pages/_worker.js
node --test cloudflare/pages/test/*.test.mjs
python -m pytest tests/ -q
```

Live checks:

- `initialize`, `ping`, `tools/list`, unknown-tool `-32601` on
  `https://agentmesh-aoq.pages.dev/Collab/MCP`.
- `system_fix_guide` returns the full ordered guide and safe diagnostics.
- Artifact E2E: init → direct PUT → complete → download-url → direct GET with
  SHA-256 match (`MCP_ARTIFACT_E2E_OK=True`).
- Colab E2E: `colab_list_runtimes` → `colab_create_session(parent)` →
  `colab_execute_code(session)` → direct Tigris PUT → download
  (`MCP_COLAB_E2E_OK=True`).
- Check the same calls on a project-scoped URL when the bug is project-specific.

---

## 9. Environment and secrets

| Variable | Purpose |
| --- | --- |
| `SECRET_KEY` | Fernet encryption of legacy provider secrets (≥32 chars in prod) |
| `CONTROL_API_TOKEN` | Cross-project break-glass token |
| `PUBLIC_BASE_URL` | Canonical URL for generated links |
| `COOKIE_SECURE` | Secure cookies in production |
| `DATABASE_URL` | Supabase/Neon Postgres pooler (legacy app) |
| `SUPABASE_*` | Legacy Supabase configuration |
| `MAX_UPLOAD_BYTES` | Single-put artifact limit (default 2147483648) |
| `FILE_TTL_DAYS` | Default artifact TTL (default 7) |
| `S3_ENDPOINT_URL` | Tigris S3-compatible endpoint |
| `S3_BUCKET` | Tigris bucket |
| `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | Tigris credentials |
| `S3_REGION` | Usually `auto` |
| `S3_FORCE_PATH_STYLE` | Usually `true` |
| `S3_PUBLIC_URL` | Optional public object base |
| `AUTH_SECRET` | Edge AES-256-GCM key for OAuth secrets |
| `BACKEND_ORIGIN` | Private Render origin used by the Worker proxy |
| `BRIDGE_*` | Retired; ignore |

Secrets live in `.env.local.sh` (git-ignored) locally and in Wrangler Pages
secrets in production. **Never commit secret values.** Rotate `SECRET_KEY` only
with the understanding that it invalidates legacy encrypted provider tokens.

---

## 10. Security and limits

- HTTPS/HSTS; `COOKIE_SECURE=true` in production; strict same-origin CSP;
  `X-Content-Type-Options`, `X-Frame-Options`, referrer/permissions policies.
- CSRF token on every state-changing dashboard action; signed 12h session
  cookie; in-process rate limiting on `/api/v1/*`.
- Provider credentials stay server-side and encrypted; MCP clients never see
  them. Download links and artifact tokens are capability URLs — treat them
  like passwords.
- Package installs require a one-time approval token.
- Tool results are compact: large downloads become artifact references, not
  inline base64.

---

## 11. Troubleshooting

Call `system_fix_guide` first — it is available even when the backend is down:

```json
{
  "jsonrpc": "2.0", "id": 1, "method": "tools/call",
  "params": {
    "name": "system_fix_guide",
    "arguments": {
      "problem": "create_runtime quota",
      "brief": false,
      "include_live_checks": true
    }
  }
}
```

Fast rules:

- `initialize`/`tools/list` fail, tools missing, or edge helpers report
  "not defined" → stale deployment; redeploy the Worker.
- Tools work but Colab returns Google errors (`quota`, `invalid argument`,
  `FAILED_PRECONDITION`) → AgentMesh is healthy; fix the Google
  account/runtime/connection.
- Artifact presign/direct PUT/GET work but backend tools fail → edge path is
  healthy; fix/redeploy the backend integration.
- `401` in a browser at `/mcp` is the dashboard, not MCP. Use POST to
  `/Collab/MCP`.

---

## 12. Decisions and open items

- Keep the Cloudflare edge as the public front door; Render remains a fallback
  until the Python app and long-lived Colab/WebSocket paths are replaced.
- Keep direct Colab ↔ Tigris transfer; never reintroduce byte proxying.
- `system_fix_guide` stays edge-handled so it survives backend degradation.
- Open: retire Render/Supabase after parity; edge-native Colab execution;
  delete D1/Tigris rows when a website project is removed; replace remaining
  sandbox-backed package-install controls with Colab equivalents; gate the
  public artifact listing described in §6.
- Operational history, migration counts, and completed phases were folded into
  this guide; no separate memory/TODO/documentary files are needed.
