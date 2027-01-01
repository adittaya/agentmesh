# AgentMesh — Unified Agent & Operations Guide

> **Updated 2026-12-31** — standing AGENT.md update + session-continuity rule
> (`AGENTS.md` + global `~/.config/opencode/AGENTS.md`), and analysis of the
> uncommitted public Colab/Drive MCP bridge, async job queues, mobile CSS/layout
> polish, and bulk credential deletion. See §13 for the exact session checkpoint.

AgentMesh is an MCP bridge, AI gateway, and control plane for AI agents. It gives
clients a stable JSON/HTTPS surface for OpenAI-compatible and Anthropic model
calls, Colab execution, file transfer, GitHub, Google Drive, and external API
calls without exposing provider credentials.

This is the **single source of truth** for agents and operators. It is served
verbatim at `GET /agent.md`. All other agent-facing Markdown has been
consolidated here.

> Core rule: **large bytes move directly between Colab and Tigris.**
> MCP messages carry only small JSON, artifact references, and short previews.
> Never send file bytes through Gemini, the Worker proxy, or the database.

---

## 1. Live surface at a glance

| Item | Value |
| --- | --- |
| Web UI / OAuth host | `https://agentmesh-aoq.pages.dev` (Cloudflare Pages + Workers) |
| Client AI API origin | `https://agentmesh-aoq.pages.dev` (Cloudflare Gateway Worker) |
| Backend fallback | None — live website/API is Cloudflare-native; unmatched routes return a Cloudflare 404 |
| Metadata DB | Supabase Postgres for dashboard/auth/AI; Cloudflare D1 `agentmesh-db` (`156e2193-0e09-4144-b9bc-663bd78426fc`) for edge console/artifact metadata |
| Object storage | Tigris S3-compatible bucket; metadata mirrored to `__agentmesh_meta/` |
| Execution | Google Colab via the connected Google account |
| Edge console | `https://agentmesh-aoq.pages.dev/console` |

The Pages Worker routes dashboard HTML to the Dashboard Worker, AI/API traffic
to the Gateway and feature Workers, and serves artifact/presign routes directly.
Public MCP and artifact endpoints are intentionally **unauthenticated** — access
is controlled by each project's website toggles and by capability tokens, not by
a bearer token.

Client-facing `/v1` and `/p/{project_id}/{profile_slug}/v1` URLs use
`https://agentmesh-aoq.pages.dev` and are served by the Gateway Worker. The
Gateway sends a descriptive `AGENTMESH_USER_AGENT` when clients omit a
User-Agent so Cloudflare Browser Integrity Check does not return `403 / 1010`.
There is no Render fallback in the live website or API path.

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
| Health | `GET` or `HEAD /healthz` (public liveness/readiness, 200 healthy / 503 degraded), `GET /api/v1/health` (authenticated) |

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
| `ai_gateway` | OpenAI-compatible `/v1` and `/p/{project_id}/{profile_slug}/v1` gateway |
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

### AI control plane and model profiles

The AI workspace has **8 sections**: **Overview** (`/ai`),
**Providers & Accounts** (`/ai/providers`), **Model Catalog** (`/ai/catalog`),
**Profiles** (`/ai/profiles`), **Gateway & Routing** (`/ai/gateway`),
**Analytics** (`/ai/analytics`), **Integrations (MCP)** (`/ai/integrations`),
**Settings** (`/ai/settings`). All state is per-project in the `ai_*` tables.
A permanent **Default** project always exists.

Manual forms are intentionally minimal: **Provider, provider label, API base
URL, API credentials, Model ID, profile name, RPM/RPD limits, credential
assignment, enable/disable, and essential connection/routing settings**. Do not
ask admins for context/max-output configuration, capability/modality/thinking/
reasoning configuration, model variant selection, manual model parameter or
endpoint selection, or serving modes/overrides — those come from discovery.

Guided profile creation (5 steps): **1 Profile Information → 2 Select Provider
→ 3 Connect Account → 4 Discover & Select Model → 5 Review & Create**.

Built-in providers: OpenRouter, Gemini, Groq, OpenAI, Anthropic, DeepSeek,
xAI Grok, Mistral, Together AI and Fireworks. **Custom providers** can also be
added under Providers (id, base URL, model-list path, protocol adapter, auth
header/scheme). Provider keys are Fernet-encrypted, never rendered after
storage, and multiple keys per provider form an automatic rotation pool.

**Discovery is automatic; admins never pick metadata.** Live provider API
fields are authoritative and win over curated official-doc specs
(`app/ai/provider_docs.py`) and inferred values:
`provider_api (5) > provider_docs (4) > model_card/runtime_test (3) > inferred (1)`.
Enrichment is lazy (`enrich_public_model()`); raw provider payloads stay verbatim
in `AIModel.metadata_json`. Four-state capability detection is
supported / unsupported / conditional / **unknown** — anything a provider never
mentioned remains *unknown* with evidence, never guessed from a model name.

**RPM/RPD limits live only on `(credential, model)` pairs**
(`ai_credential_model_quotas`), `NULL`/unlimited by default. The platform adds no
artificial quota of its own.

### Resilience: key rotation, quota handling and retries

API credentials have **no priority list**. Rotation modes are
`("round_robin", "health_based")` with least-recent-use (LRU) tie-breaking,
preferring keys with remaining RPM/RPD budget for the requested model.

- **Quota tracking (`app/ai/quota.py`)** classifies failures as RPM, TPM, daily,
  monthly, credits, account-wide, invalid, overload, server, timeout, network or
  permanent, and decides whether the limit is key-scoped or account/org-wide.
  Provider-project quotas are key-scoped because each credential is its own
  project.
- **Same-key verification and RPD parking (`select_credential` /
  `apply_quota_state`)**: on a key-scoped provider `429` carrying RPM/RPD hints,
  make **one more call on the same key** to verify it still works. If that
  succeeds, clear the cooldown; if it fails, rotate to another eligible key and
  park the exhausted key for ~24h / until the next UTC daily reset
  (`rpd_rotation`). On Postgres, keys are read with a row lock so concurrent
  workers cannot claim the same key.
- **Retry (`execute`)** retries transient non-key failures (overload, 5xx,
  timeout, network) with backoff, jitter and a deadline; honors `Retry-After`;
  never retries permanent 4xx; and **never retries after partial streaming
  delivery**. Cross-provider fallback happens only when explicitly configured.
  Generation-style operations are not repeated after an uncertain result.

Key states shown in **AI → Analytics**: `active`, `rate_limited`,
`quota_exhausted`, `temporarily_unavailable`, `invalid`, `disabled`. Cooled-down
keys restore automatically; `invalid` keys wait for an administrator. Rotation
only uses keys legitimately configured for the project — it is not a way around
account-level billing.

### Profile API, bearer tokens and client setup

**Golden rule:** if the real provider accepts a valid request, AgentMesh must
not reject, restrict, or unnecessarily rewrite it. Preserve methods, paths,
query, headers, body fields, streaming, errors and status verbatim. Discovery
metadata is informational only.

- **Transparent forwarding bridge** — `/v1/bridge/{provider}` and
  `/v1/bridge/{provider}/{path:path}` forward native provider requests verbatim
  (headers, body, query, streaming, status). Use it for native Gemini
  `generationConfig` (e.g. `thinkingConfig.thinkingLevel: "XHIGH"`) or any
  provider-specific field.
- **OpenAI-compatible gateway** — `/v1/chat/completions`, `/v1/models`,
  `/v1/messages`, `/v1/messages/count_tokens`, with matching profile-qualified
  routes `/p/{project_id}/{profile_slug}/v1/...`. Requests require the
  `ai_gateway` scope. `GATEWAY_TIMEOUT = 90.0`.
- **Enterprise key compatibility** — OpenAI `/v1/chat/completions` streaming
  and Anthropic Messages `/v1/messages` (Claude Code native), `x-api-key`,
  tools, system prompts, multi-turn conversations, SSE (`message_delta` +
  `message_stop`, idle `ping` events), and Gemini `thoughtSignature` round trips
  across tool turns. Anthropic upstream + Anthropic client is verbatim
  passthrough; other upstreams use normalized translation. OpenAI→Gemini
  translation drops only OpenAI-only fields Gemini rejects (e.g.
  `stream_options`, unsupported JSON Schema keywords in tool parameters) —
  never native `generationConfig`.

**Profile bearer tokens** (`am_pt_...`) are generated on the profile detail
page, stored only as a SHA-256 hash, and shown once. They carry
`scopes: ["ai_gateway"]` and `principal["profile_id"]`:

- `GET/POST /p/{project_id}/{profile_slug}/v1/...` is pinned to that one
  profile/model; the body's `model` label (e.g. `agentmesh/gemini-4-helium#default`)
  is ignored so OpenCode and Claude Code client labels work.
- Plain `/v1/...` accepts only that profile's `provider_model_id` or its
  prefix-stripped alias; other models return `403 model_not_allowed`.
- `/v1/bridge/{provider}` allows only the profile's provider; other providers
  return `403 provider_not_allowed`.

**OpenCode** — export the token in the shell that launches OpenCode (or put the
literal `am_pt_` token in `settings.apiKey` with file mode `600`); pasting the
token into the UI alone does not supply `{env:AGENTMESH_API_KEY}`:

```bash
export AGENTMESH_API_KEY="am_pt_YOUR_KEY"
```

```json
{
  "$schema": "https://opencode.ai/config.json",
  "model": "agentmesh/gemini-4-helium",
  "providers": {
    "agentmesh": {
      "name": "AgentMesh",
      "env": ["AGENTMESH_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "https://agentmesh-y4mf.onrender.com/p/default/ai-studio/v1",
        "apiKey": "{env:AGENTMESH_API_KEY}"
      },
      "models": {
        "gemini-4-helium": { "name": "Gemini 4 Helium", "modelID": "models/gemini-4-helium" }
      }
    }
  }
}
```

**Claude Code** — set `ANTHROPIC_BASE_URL` to the same profile URL and
`ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_API_KEY` to the `am_pt_` token; any
`ANTHROPIC_MODEL` label is accepted on the profile-qualified route.

**Local launcher:** `test-gemini` (repo root, symlinked at `~/.local/bin/test-gemini`)
loads `AGENTMESH_API_KEY` from `~/.config/opencode/custom-api.env` and opens
OpenCode with `agentmesh/gemini-4-helium` already selected;
`test-gemini run "Reply with exactly OK."` is a one-shot check.

**Latency:** reasoning models such as Gemini 4 Helium spend 30–90s thinking
before emitting the first token (direct Google and via AgentMesh measure the
same). Use `HEAD /healthz` for uptime monitoring (`200` healthy, `503`
degraded, empty body); `GET /healthz` returns JSON details. A 5-minute monitor
also keeps a free-tier Render instance warm.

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

- Cloudflare Dashboard Worker: `/`, `/dashboard`, `/keys`, `/files`, `/mcp`,
  `/connections`, `/agent-guide`, `/privacy`, `/terms`. Public `/`, `/privacy`,
  and `/terms` pages are available without a session for Google OAuth
  verification; signed-in `/` redirects to `/dashboard`.
- Edge-native console (Pages/D1): `/console` and `/api/console/*`.
- Google OAuth uses one deployment-wide Web client configured in Cloudflare
  Worker secrets (`GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET`). There are no
  per-project OAuth client IDs or secrets in the UI or database. Every project
  uses the same client and one canonical redirect URI
  (`/auth/google/callback`). The project is carried in the signed OAuth
  session/state and restored after the callback, so creating a new project
  never requires editing Google Cloud redirect URIs. Provider tokens remain
  per-project and encrypted.
- `/console` manages the owner account, Google connections, and MCP endpoint
  URLs. Provider credentials are stored AES-256-GCM encrypted (`v1:` prefix)
  with `AUTH_SECRET`; the browser never receives them back.
- Edge sessions: opaque random tokens stored only as SHA-256 hashes in D1
  (`edge_sessions`), cookie `agentmesh_edge_session`, HttpOnly/Secure/SameSite=Lax,
  12h. PBKDF2-SHA256 uses 100k iterations (Cloudflare WebCrypto cap); legacy
  240k Python hashes are verified once through the backend and rehashed to 100k.
- OAuth flow: `/auth/google/start` → Google → `/auth/google/callback`. The
  shared callback is registered once in Google Cloud; legacy
  `/{project}/auth/google/callback` routes remain accepted for in-flight flows
  but are not generated. Edge console starts use `?edge=1` so the dashboard's
  Connect button is not intercepted.
- OAuth scopes are fixed to `openid`, `userinfo.email`, `colaboratory`,
  `drive.readonly`, and `drive.file`. Full `auth/drive` is never requested.
- Migrated Python/Fernet provider tokens cannot be decrypted at the edge:
  reconnect the affected Google/GitHub account once in Connected accounts or
  `/console`. The OAuth client itself is re-read from Cloudflare Worker secrets.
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
npx wrangler@4 pages secret put GOOGLE_CLIENT_ID --project-name agentmesh
npx wrangler@4 pages secret put GOOGLE_CLIENT_SECRET --project-name agentmesh
# S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY,
# S3_REGION, S3_FORCE_PATH_STYLE likewise

# Set the shared Google OAuth client on the Dashboard Worker too
npx wrangler@4 secret put GOOGLE_CLIENT_ID --config cloudflare/workers/dashboard/wrangler.toml
npx wrangler@4 secret put GOOGLE_CLIENT_SECRET --config cloudflare/workers/dashboard/wrangler.toml

# Deploy the Pages worker + frontend and Dashboard Worker
npx wrangler@4 pages deploy cloudflare/pages \
  --project-name agentmesh --branch main
npx wrangler@4 deploy --config cloudflare/workers/dashboard/wrangler.toml
```

The live website is Cloudflare-native and has no Render auto-deploy or runtime
fallback. Keep disposable build output and caches under `/tmp` to preserve
workspace disk space. Keep source and configuration changes in the repository.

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
| `SECRET_KEY` | Shared Cloudflare Worker Fernet key for provider/connection secrets and dashboard sessions (≥32 chars) |
| `CONTROL_API_TOKEN` | Cross-project break-glass token |
| `PUBLIC_BASE_URL` | Canonical URL for generated links |
| `COOKIE_SECURE` | Secure cookies in production |
| `DATABASE_URL` | Legacy Python app only (not used by the live website) |
| `SUPABASE_*` | Shared Supabase Postgres for Dashboard and Gateway Workers |
| `MAX_UPLOAD_BYTES` | Single-put artifact limit (default 2147483648) |
| `FILE_TTL_DAYS` | Default artifact TTL (default 7) |
| `S3_ENDPOINT_URL` | Tigris S3-compatible endpoint |
| `S3_BUCKET` | Tigris bucket |
| `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` | Tigris credentials |
| `S3_REGION` | Usually `auto` |
| `S3_FORCE_PATH_STYLE` | Usually `true` |
| `S3_PUBLIC_URL` | Optional public object base |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Deployment-wide Google OAuth Web client shared by all projects (Cloudflare Worker secrets on Dashboard Worker and Pages) |
| `AUTH_SECRET` | Edge AES-256-GCM key for D1 edge-console provider credentials |
| `BACKEND_ORIGIN` | Retired; no Render fallback exists |
| `BRIDGE_*` | Retired; ignore |

Secrets live in `.env.local.sh` (git-ignored) locally and in Cloudflare Worker
secrets in production. **Never commit secret values.** Rotate `SECRET_KEY` only
with the understanding that it invalidates Fernet-encrypted provider and
connection credentials; re-encrypt `ai_provider_credentials` when rotating.

---

## 10. Security and limits

- HTTPS/HSTS; `COOKIE_SECURE=true` in production; strict same-origin CSP with
  `script-src 'self'`; `X-Content-Type-Options`, `X-Frame-Options`,
  referrer/permissions policies.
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
- `Invalid or missing API token.` (401) on a profile URL → `AGENTMESH_API_KEY`
  is unset in the process that launched OpenCode, or `settings.apiKey` is
  missing. Export the env var or use the literal `am_pt_` token with mode `600`.
- `403 model_not_allowed` on plain `/v1` → the token is scoped to one profile
  model; use the profile-qualified URL or that model's exact ID.
- `403` / Cloudflare error `1010` on `*.pages.dev` → Browser Integrity Check
  blocks generic or absent User-Agents; set a descriptive `User-Agent` (the
  Gateway Worker sends `AGENTMESH_USER_AGENT` by default).
- `403 provider_not_allowed` on `/v1/bridge/{provider}` → the profile token is
  scoped to a different provider.

---

## 12. Decisions and open items

- **Standing rule — workspace layout:** the home code directory
  (`/home/adityahalder829/agentmesh`) is for **saving code only**. All other
  work (probes, downloads, screenshots, logs, scratch, temporary reports) goes
  in `/tmp/opencode` (currently `/tmp/opencode/agentmesh-tmp/`), and **all
  build/test caches** go to temp via `TMPDIR=/tmp/opencode`,
  `XDG_CACHE_HOME=/tmp/opencode/cache`, and pytest
  `-o cache_dir=/tmp/opencode/pytest_cache`. `scripts/cleanup_home.sh` uses
  `/tmp/opencode` by default; `tmp/` is git-ignored.
- **Standing rule — public MCP is intentionally unauthenticated.** Every MCP
  endpoint (`/MCP`, `/Collab/MCP`, `/Drive/MCP`, `/{project_id}/...`, and any
  future integration MCP) is public by design: no AgentMesh bearer token, no
  session, no API key. The owner connects a Google account (or another
  provider), selects the project, and publishes the public MCP URL; calls run
  with that project's connected account and encrypted server-side credentials.
  MCP can expose **any** connected capability (Google Colab, Google Drive, and
  future integrations), not just one fixed tool group. **Never "fix" public MCP
  by adding bearer/session authentication, and never narrow it to a single
  provider.** What still matters inside this model: honoring explicit
  integration/tool disable toggles, never trusting caller-supplied origins or
  URLs for server-side fetches/byte uploads, protecting backend SQL RPCs from
  the public Supabase anon key, bounding memory/time, and making async jobs
  reliable.
- Keep Cloudflare Pages `https://agentmesh-aoq.pages.dev` as the web UI, OAuth
  callback host, and client AI API origin. The live website and API are
  Cloudflare-native with no Render runtime dependency.
- Keep direct Colab ↔ Tigris transfer; never reintroduce byte proxying.
- `system_fix_guide` stays edge-handled so it survives backend degradation.
- Open: edge-native Colab execution; delete D1/Tigris rows when a website
  project is removed; replace remaining sandbox-backed package-install
  controls with Colab equivalents; gate the public artifact listing described
  in §7.
- Operational history, migration counts, and completed phases were folded into
  this guide; no separate memory/TODO/documentary files are needed.

---

## 13. Session continuity and change log (2026-12-31)

> **Standing rule:** every session MUST update this section before finishing.
> OpenCode loads the standing instructions from `AGENTS.md` (project) and
> `~/.config/opencode/AGENTS.md` (global). A new session resumes from this
> section plus `git status`; chat history is not a source of truth.

### 13.1 Exact checkpoint

- Branch: `main`; HEAD: `eb94e8a` ("Connect Cloudflare Pages directly to Render backend", committed 2027-01-01).
- Working tree: clean except untracked secrets/scratch that must NOT be committed: `ACR_RESEARCH_REPORT.md`, `ID`, `audit_acr.py`, `client`, `Web`, `Supabase_credential.env`, `credential.env`, `.env.local.sh`, `cloudflare-credentials.local.json`, `render-credentials.local.json`, `.freebuff/`. (`Web`, `Supabase_credential.env`, `credential.env`, `tmp/` are gitignored.)
- **This session:** Re-implemented/confirmed Cloudflare Pages → Render direct proxy in `cloudflare/pages/_worker.js` and `cloudflare/pages/wrangler.toml` (matches committed HEAD `eb94e8a`). Source files only — no deploy, no worker-directory deletion (per task instructions).
- **Verification (this session):** `node --check cloudflare/pages/_worker.js` clean (exit 0); `node --test cloudflare/pages/test/*.test.mjs` → **36 pass, 0 fail**. No Render API tokens or Supabase credentials written to any file.
- **Repository visibility:** `adittaya/agentmesh` is now **PUBLIC** on GitHub (set via `gh repo edit --visibility public`). `.gitignore` verified to exclude all secrets (`credential.env`, `Supabase_credential.env`, `Web`, `tmp/`, `.env`, etc.). No secrets committed.
- **Deployment status — FULLY DEPLOYED:**
  - **Supabase migrations** (all 4 applied via `supabase db push --remote --yes` to project `reogjjrpbqpxiggohtgs`): all verified via REST API.
  - **Cloudflare Workers** (deployed via `npx wrangler deploy`):
    - `agentmesh-dashboard` → `https://agentmesh-dashboard.adityazyrogami.workers.dev` (cron `* * * * *` active) — redeployed with bulk delete fix + project switch fix
    - `agentmesh-gateway` → `https://agentmesh-gateway.adityazyrogami.workers.dev` — current
  - **Bug fixes deployed:**
    - `b2cd7c6`: Project switch now correctly uses session's `project_id` (redirects to `/dashboard` without stale URL prefix).
    - `ef857e1`: Bulk delete now sends checked credential IDs — checkboxes live outside the `<form>`, so a submit listener appends checked values as hidden inputs before POST.
- **Verification results (2027-01-01):**
  - `node --check` across all `cloudflare/**/*.js`: clean (exit 0)
  - `node --test cloudflare/pages/test/*.test.mjs cloudflare/workers/dashboard/test/*.test.mjs`: **61 pass, 0 fail**
  - `python -m pytest tests/ -q`: **555 pass, 3 fail** — the 3 failures (`test_upload_download_and_delete`, `test_dashboard_upload_returns_link_and_curl_command`, `test_deleting_project_removes_stored_file_bytes`) are environment-driven (`SUPABASE_STORAGE_ENABLED=true` in local `.env` causes download `assert 404 == 200`), not from the current diff.
- **Session work (2027-01-01, dead-code identification):**
  - Analyzed full codebase: `cloudflare/pages/_worker.js` routing, all 9 `cloudflare/workers/*/wrangler.toml`, `app/main.py` active routes, `render.yaml`, `.gitignore`, `Dockerfile`, `requirements.txt`, `requirements-dev.txt`, `worker/`, `deploy/`, `scripts/`, and all secret/scratch files.
  - **Created deletion checklist:** `/tmp/opencode/agentmesh-tmp/DELETION_CHECKLIST.md` (no source files modified).
  - **No files deleted yet** — checklist is ready for review before any deletion.
  - **Session work (2027-01-01, architecture plan + sub-agent deployment + Pages deployment):**
  - Read all three plan documents at /tmp/opencode/agentmesh-tmp/:
    - ARCHITECTURE_PLAN.md — Cloudflare Pages → Render direct connection plan (458 lines)
    - DELETION_CHECKLIST.md — Dead code identification & deletion checklist (238 lines)
    - RENDER_ENV_VARS.md — Render environment variables configuration
  - **Backend database/storage sub-agent (completed):** Found that plan service ID `srv-dcrtfmgm7kps73ajf5tg` does NOT exist on the Render account. Actual live services:
    - `agentmesh` (`srv-dbvuhbf40ujc73etv610`) → `https://agentmesh-y4mf.onrender.com` ← LIVE, healthz 200, DB ok
    - `sandbox-commander` (`srv-dbpcen61egvs73bo97eg`) → `https://sandbox-commander.onrender.com`
    - All env vars already configured on `agentmesh`: DATABASE_URL (Supabase session pooler aws-1-ap-northeast-1.pooler.supabase.com:5432), SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, SUPABASE_STORAGE_BUCKET=agent-files, etc.
    - Supabase Storage bucket `agent-files` confirmed exists (private, STANDARD).
    - Google OAuth is DB-backed (OAuthClientConfig table), no Render env vars needed.
    - Nothing missing on Render/backend side — fully configured and healthy.
  - **Frontend specialist sub-agent (completed):** Modified cloudflare/pages/_worker.js to proxy directly to Render instead of forwarding to Cloudflare Workers:
    - Added proxyToRender() and proxyToRenderOrError() helpers
    - Replaced all 8 Cloudflare Worker forwards with direct Render proxying
    - Removed S3/Tigris presign handlers (artifact upload/download now via Render)
    - Added path remaps: /api/v1/projects → /projects, /api/v1/colab/* → /api/v1/integrations/colab/*
    - Updated wrangler.toml: replaced all *_WORKER_URL vars with single RENDER_ORIGIN
    - Removed unused S3 presign and meta helper functions
    - Syntax check: clean, all 61 JS tests pass
  - **Pages deployed to Cloudflare:** https://agentmesh-aoq.pages.dev — healthz returns 200 (proxying to Render ✅)
  - Next: code cleanup (delete old workers, scripts, deploy/, worker/ directories), then analyze application options and deploy per-option testing sub-agents.
    - Plan document's service ID `srv-dcrtfmgm7kps73ajf5tg` does NOT exist (GET returned 403). Actual Render services:
      - `agentmesh` (`srv-dbvuhbf40ujc73etv610`) → `https://agentmesh-y4mf.onrender.com` (matches render.yaml `API_PUBLIC_BASE_URL` + healthz URL — the live service)
      - `sandbox-commander` (`srv-dbpcen61egvs73bo97eg`) → `https://sandbox-commander.onrender.com` (matches render.yaml blueprint name)
    - Both services already have all three `sync: false` vars configured (DATABASE_URL → Supabase session pooler `aws-1-ap-northeast-1.pooler.supabase.com:5432`, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY) plus SUPABASE_STORAGE_BUCKET=agent-files. No POST/PATCH needed.
    - `https://agentmesh-y4mf.onrender.com/healthz` → HTTP 200 `{"status":"ok","database":"ok",...}` — DB connectivity confirmed.
    - Supabase Storage bucket `agent-files` confirmed exists (private, STANDARD).
    - No GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET Render env vars needed: Google OAuth config is DB-backed (`OAuthClientConfig` table), not env vars.
    - Next: Cloudflare Pages side — set RENDER_API_BASE_URL + RENDER_CONTROL_API_TOKEN (wrangler pages secret put), repoint _worker.js routes from seven *_WORKER_URL to single Render origin (frontend specialist task).
    - Render access token used inline only (never written to any file).

### 13.2 What the uncommitted changes add

- **Public Colab + Drive MCP bridges** (`cloudflare/pages/_worker.js`, `cloudflare/workers/dashboard/src/index.js`, `colab_mcp.js`, `drive_mcp.js`): `tools/list` on `/Collab/MCP`, `/Drive/MCP`, `/MCP`, `/mcp`, and project-prefixed paths now advertises `COLAB_TOOLS` / `DRIVE_TOOLS` in addition to `ARTIFACT_TOOLS`; `tools/call` forwards to `/internal/colab/mcp` and `/internal/drive/mcp` on the Dashboard Worker using the project's connected Google account, with no AgentMesh bearer token. Public HTTP polling proxies `/api/v1/colab/jobs/{id}` and `/api/v1/drive/jobs/{id}` map to `/internal/{colab,drive}/jobs/{id}`.
- **Durable async job queues**: `colab_jobs` and `drive_jobs` tables with RLS, `SECURITY DEFINER` claim/reap RPCs, `async: true` tool submission, `*_job_status` / `*_job_cancel` / `*_job_list` MCP tools, and Dashboard Worker cron `* * * * *` (`wrangler.toml`) running `runPendingColabJobs(env, 4)` and `runPendingDriveJobs(env, 4)`. `20261231121000_colab_job_resume.sql` redefines the claim RPC to exclude sessions already active in the same invocation and supports resumable executions.
- **Mobile/layout polish**: `app.css` (`touch-action: manipulation`, `.card` no longer clips, `overflow-wrap: anywhere`, `field-sizing: content` textareas, `.input-with-action` stacking at ≤560px, thin scrollbars), `edge_console.js` (viewport-fit, 100dvh, 16px inputs, safe-area padding, 44/48px touch targets), `templates.js` (`mobile-web-app-capable`), `views/ai.js` (`data-label` on stacked table cells), `views/connections.js` (`.connections-page` wrapper). New assertion tests in `cloudflare/pages/test/mobile_css.test.mjs` and `cloudflare/workers/dashboard/test/mobile_layout.test.mjs`.
- **Dashboard auth**: `auth.js` caches PBKDF2-derived WebCrypto keys per `SECRET_KEY` in `derivedKeyCache`.
- **AI credentials bulk delete**: `views/ai.js` adds select-all checkboxes, `POST /ai/credentials/bulk-delete`, and cascading deletion of tokens/quotas/profiles.
- **Gateway**: `gateway/src/index.js` has a duplicate `resolveProvider` helper (broken).
- **MCP connections project prefix fix**: `templates.js:projectUrlPrefix(projectId)` (port of `app/templating.py:159-164`) now derives `projectPrefix` from the active project in `index.js:buildContext` and `views/mcp.js:renderMcp`, instead of from the URL path. Switching project updates `session.project_id` while keeping `/mcp` unprefixed (`views/projects.js:140-143`, `cloudflare/pages/static/js/app.js:828-834`), so the URL table now shows `/ritam-gaming/MCP`, `/ritam-gaming/Collab/MCP`, `/ritam-gaming/Drive/MCP`, etc. — all of which Pages resolves to `ritam-gaming` via `mcpProjectForPath` and `mcpIntegrationProjectMatch` (`cloudflare/pages/_worker.js:1177-1183,1625-1628`). Default project stays unprefixed.
- **Token/MCP separation (user instruction)**: access keys/tokens are for AI infrastructure only — each AI profile provides its own base URL (`/p/{project}/{slug}/v1`) — NOT for public MCP.
  - `index.js:575`: removed `mcpUrl: ...?token=${raw}` from newly created keys (MCP needs no token).
  - `views/keys.js`: removed "MCP capability URL" block; subtitle now says bearer credentials are for AI infrastructure and MCP is public; revoke hint says "blocks AI infrastructure API access"; added AI profile base URL hint.
  - `views/agent_guide.js`: Path 1 is now public MCP with no token; Path 2 covers AI infrastructure with bearer token + per-profile base URL; `renderAgentMd` documents MCP as authentication-none and AI infra as bearer-token-only.
  - MCP design rule (§12) unchanged: public, tokenless, any capability.

### 13.3 Known breakages and risks (exact locations)

> **Scope rule (§12):** tokenless public MCP, project-scoped execution with the
> connected Google account, and any-capability tool exposure (Colab, Drive, and
> future integrations) are **intended design**, not vulnerabilities. Items
> below are defects *within* that model.

1. **Deploy blocker — Gateway syntax error:** `cloudflare/workers/gateway/src/index.js` declares `resolveProvider` twice (`:362` and `:818`, identical bodies). `node --check` fails with `SyntaxError: Identifier 'resolveProvider' has already been declared`. Remove one copy (keep the one after `DEFAULT_PROJECT` at `:818`).
2. **Broken migration:** `supabase/migrations/20261231100000_profile_credential_ownership.sql:17-21` references `ai_provider_credentials.credential_id`, which does not exist (the PK is `id`; see `20261121000000_ai_core_schema.sql:56-81`). `owner_profile_id` is not used anywhere in `cloudflare/`.
3. **Job RPCs lack `GRANT EXECUTE TO service_role`:** `20261231120000_colab_jobs.sql:66`, `20261231121000_colab_job_resume.sql:42`, `20261231123000_drive_jobs.sql:65,95` `REVOKE ... FROM PUBLIC` without granting to `service_role` (compare `20261231000004_retention_cleanup.sql:133-140`), so RPC calls fail `42501` and the JS CAS fallbacks are used instead.
4. **AI bulk-delete UI/handler problems (select-all fixed):** `views/ai.js:261-307` — fixed invalid HTML nesting (inner `<section class="card">` unclosed), moved `<script>` after credential rows so `querySelectorAll` finds checkboxes, and changed bulk-delete path check from `path === "/ai/credentials/bulk-delete"` to `path.endsWith("/ai/credentials/bulk-delete")` so project-prefixed POSTs work. Remaining: `renderCredRow` (`:563`) renders a checkbox on the credential detail page too; `:665-693` deletes credential IDs without verifying `project_id` ownership.
5. **Public bridge defects (both bridges audited; no-auth is by design):** caller-supplied `public_origin` (`drive_mcp.js:1121`, `colab_mcp.js:1681,1782`) drives server-side fetches and presigned PUTs of Colab/Drive file bytes → SSRF / exfiltration to an arbitrary host (fix: ignore client origin, pin `env.PUBLIC_BASE_URL`, validate S3 presign host). Explicit admin disable toggles fail open on `.catch(() => [])` (`drive_mcp.js:1144-1174`; `colab_mcp.js:1704-1726`), queued jobs skip gates at execution (`drive_mcp.js:1010`), and `colab` job-control tools bypass gates entirely (`colab_mcp.js:1684-1692`) — disabling an integration/tool must actually disable it. `drive_mcp.js:670-674` calls `/api/v1/agent/uploads/multipart/abort`, which `cloudflare/pages/_worker.js:1641-1669` does not implement; `saveDropzoneStream` fails on unknown-size exports (`drive_mcp.js:591-623`); `normalizeQuery` (`:283`) rewrites `'title'` inside quoted strings; `redirect: "manual"` with no 3xx follow (`:198`, `:475`).
6. **Colab bridge/job specifics (`colab_mcp.js`, migrations `20261231120000` / `20261231121000`):**
   - RPC grants: `REVOKE ... FROM PUBLIC` without revoking `anon`/`authenticated` or granting `service_role`, plus attacker-controlled `p_status` in `claim_next_colab_job` and 60s reaper floor — either public DoS of jobs via anon key or permanent fallback to CAS PATCH. Add `auth.role()` guard, hardcode `status='pending'`, floor lease ≥900s.
   - Lease/budget: `claimed_at` never heartbeated, `MAX_TIMEOUT_MS=840000` vs `JOB_LEASE_SECONDS=870` → live jobs reaped and their results silently dropped (`updateRunning` ignores 0 rows); cron 15-min limit can be exceeded (`:24-27,1459-1465,1532-1606`).
   - Session serialization: `claimedSessions` is per-invocation; `M121` excludes only `pending` rows and has `NULL <> ALL(...)` predicate that skips runtime-only jobs once exclusions are non-empty (`:30-34`, `CM:1657-1662`).
   - Retries: `callUpstream` retries only HTTP 429 (throws on timeout/network/5xx, `:383-446`); `processColabJob` retries only when `canReattach` (`:1555-1566`), so non-resumable async jobs fail on first transient error while `max_attempts=3` is dead.
   - Timeout floor bug `Math.max(timeoutMs, timeoutSeconds*1000)` ignores explicit `timeout_seconds < 300` (`:371`, `:902`); `wantsAsync` misreads `run_parallel`'s per-task `timeout` (`:1736-1739`); upstream `isError:true` treated as job success (`:461,912,1541-1550`); `installPackages` double-wrapped (`:1011`).
   - `jobPublicView` always exposes `progress_message` containing live stdout (`CM:1306,472-483,1508-1516`), leaking results on unauthenticated status; unbounded `.text()`/`.arrayBuffer()` reads on remote URLs and runtime files (`:680,725,750,765`) risk Worker OOM; many fetches have no `AbortSignal` timeout.
   - FS snippet safety: `_p` allows `/content` base (`:787`) so `manage_file delete` can `rmtree('/content')` (`:1143`); `__unzip_file__` lacks zip-slip/zip-bomb protection (`:1248`); snippets lack outer try/finally so real tracebacks become `colab_exec_marker_missing` (`:845-857`); `decodeMcpText` doesn't join multi-line SSE `data:` and `callUpstream` ignores 3xx (`:153-190,397,447`).
   - `resolveAccessToken` (`:253-322`) ignores `status`, can select under-scoped `google_drive` rows, races on refresh-token rotation, and uses `env.SECRET_KEY || "default-secret"`; `last_error` written on anonymous policy rejections (write amplification). Pages bridge drops `error.data` and lacks fetch timeout (`_worker.js:1430-1449`); `tools/list` advertises Colab tools even without `DASHBOARD_WORKER_URL`.
7. **Accidental deletion:** `scripts/cleanup_home.sh:38` (`find storage/drops -mindepth 1 -delete`) removed `storage/drops/.gitkeep`; restore it and make cleanup preserve `.gitkeep`.
8. **Python test env:** `python -m pytest tests/ -q` → 555 passed, 3 failed (`tests/test_app.py::test_upload_download_and_delete`, `test_dashboard_upload_returns_link_and_curl_command`, `tests/test_projects.py::test_deleting_project_removes_stored_file_bytes`) with `assert 404 == 200` on download. Local `.env` sets `SUPABASE_STORAGE_ENABLED=true`; these failures are environment-driven, not from the current diff.
9. **Credential hygiene:** `Web` (Google OAuth client secret), `Supabase_credential.env` (Supabase keys), and `/tmp/opencode/agentmesh-tmp/*probe.mjs` + `seed_default_colab_profile.sh` (live login password and service keys) must never be committed. `Web`, `Supabase_credential.env`, `credential.env`, and `tmp/` are now git-ignored; delete the in-home credential files and rotate exposed credentials.

### 13.4 Verification results at checkpoint

- `node --test cloudflare/pages/test/*.test.mjs cloudflare/workers/dashboard/test/*.test.mjs`: **61 pass, 0 fail** (4 new tests in `cloudflare/workers/dashboard/test/mcp_project_urls.test.mjs`; was 57 pass before this fix).
- `node --test cloudflare/workers/gateway/test/*.mjs`: **15 pass, 0 fail** (does not import `gateway/src/index.js`).
- `find cloudflare -name '*.js' ... | xargs -0 -n1 node --check`: **fails only on `cloudflare/workers/gateway/src/index.js:818`** (duplicate `resolveProvider`).
- `python -m pytest tests/ -q`: **555 pass, 3 fail** (see 13.3.8).
- `git diff --check`: trailing whitespace in `views/ai.js` lines 285, 293, 667, 673, 678, 684, 689.
- Workspace cleanup applied: `tmp/` moved to `/tmp/opencode/agentmesh-tmp/`, `.pytest_cache`/`.ruff_cache`/`.wrangler/cache` removed from home, `.gitignore` updated, `scripts/cleanup_home.sh` default build dir set to `/tmp/opencode`; JS tests re-verified with `TMPDIR=/tmp/opencode XDG_CACHE_HOME=/tmp/opencode/cache` (57 pass).
- Read-only deep audits completed for `colab_mcp.js` (1810 lines) and `drive_mcp.js` (1259 lines) covering OAuth, job queues, SQL RPCs, public bridge security, and external API calls; condensed findings are in 13.3.5–13.3.6.
- Reproduced via `/tmp/opencode/agentmesh-tmp/repro_mcp_prefix.mjs`: before fix, `/mcp` with session `project_id: ritam-gaming` showed 7 unprefixed `data-copy` URLs; after fix all 7 are `/ritam-gaming/...`. `node --check` passed on all 4 changed/new Dashboard JS files. Pages edge resolution verified for all 7 generated paths.
