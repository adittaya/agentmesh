# AgentMesh hosting and deployment (November 2026)

The application is a **single Python process** (FastAPI control plane). It
formerly also ran a Node bridge built on `@codesandbox/sdk` holding WebSockets
to CodeSandbox; that bridge was retired in Dec 2026 after CodeSandbox ended
free VM credits and Google Colab MCP became the sandbox system. Colab
runtimes/sessions live server-side at Google, so the backend is stateless
across restarts. (The provider table below is the original Nov 2026
assessment, kept for history.)

That requirement eliminates static hosts and most serverless platforms. The
table below reflects the providers checked for this project.

| Provider | Free? | Card required? | Runs Docker? | Long-lived WebSockets? | Verdict |
| --- | --- | --- | --- | --- | --- |
| **Render** | Yes, 750 instance-hours/month | **No** | Yes | Yes | **Chosen.** One Docker service can run both processes. |
| Firebase Hosting | Yes (Spark) | No | No | No | Static UI only. Cannot run Python. |
| Firebase Cloud Run / Functions | Requires Blaze | Yes | Yes | Yes | Billing account required. |
| Hugging Face Spaces | Docker/Gradio now need PRO | Yes (paid plan) | Yes | Yes | No longer free for Docker. |
| Koyeb | One 512 MB service | **Yes**, $29 hold | Yes | Yes | Card required since Feb 2026. |
| Fly.io | No free tier for new users | Yes | Yes | Yes | Card required. |
| Railway | Trial credit only | No | Yes | Yes | Not a lasting free tier. |
| Vercel / Netlify | Yes | No | Functions only | No | Serverless time limits; no persistent bridge. |
| **Cloudflare Workers** | Yes | No | No | N/A (proxy) | **Deployed front door.** Reverse-proxies Render; 100 MB request bodies and same-origin auth fit the free plan. |
| Cloudflare Quick Tunnel | Yes | No | N/A | Yes | Only while your machine is running. |
| GitHub Codespaces | 60–120 core-hours/month | No | Yes | Yes | Stops when idle; not permanent. |
| PythonAnywhere | Yes | No | No | No | No Node/WebSocket bridge. |
| Oracle Cloud Always Free | Yes | **Yes** | Yes | Yes | Card required for signup. |

## Recommended architecture: Cloudflare in front of Render

```
https://agentmesh-aoq.pages.dev
            │  Cloudflare Pages (public, same-origin proxy)
            ▼
https://<service>.onrender.com  (private origin)
            │
            ▼
   ┌──────────────────────────┐
   │  one Docker container    │
   │  ┌────────────┐          │
   │  │  FastAPI   │ :$PORT   │
   │  └─────┬──────┘          │
   │        │ localhost:8787  │
   │  ┌─────▼──────┐          │
   │  │ Node bridge│          │
   │  └─────┬──────┘          │
   └────────┼─────────────────┘
            ▼
      CodeSandbox API (WSS)
```

Why one container: Render grants **750 free instance-hours per workspace per
month**. Two always-on services would need roughly 1,460 hours. Combining both
processes into one container keeps usage at ~730 hours/month.

### Public front door: Cloudflare Worker

The Worker in [`cloudflare/pages/_worker.js`](../cloudflare/pages/_worker.js) forwards every
method, header, cookie, redirect, and streamed body to `BACKEND_ORIGIN`. It
rewrites generated absolute URLs and `Location` headers to the public host, and
strips `rndr-*` / `x-render-*` response headers. The Render hostname stays in the
Worker secret, not in the UI.

- Public URL: **https://agentmesh-aoq.pages.dev**. The exact `agentmesh.pages.dev` hostname is reserved by an existing Cloudflare Access app, so Cloudflare assigned the suffixed Pages domain.
- Free plan: 100,000 dynamic requests/day, 100 MB request body, no card.
- Verified through the Worker: dashboard auth and CSRF, key create/revoke, MCP
  manifest token, and a 50 MB upload/download with matching SHA-256.
- `workers.dev` routes use `<worker>.<account-subdomain>.workers.dev`. The exact
  single-label `sandbox-commander.workers.dev` is not assignable; use a custom
  domain for a shorter production hostname.

Deploy:

```bash
export CLOUDFLARE_API_TOKEN='...'
export CLOUDFLARE_ACCOUNT_ID='...'
# Public Pages project is `agentmesh`; its assigned host is agentmesh-aoq.pages.dev.
npx wrangler pages deploy <directory-with-pages-worker> --project-name=agentmesh --branch=main
```

Set the Pages project's production `BACKEND_ORIGIN` (`secret_text`) to the Render
service URL and keep `LEGACY_ORIGINS` for older worker/Firebase aliases. The
Worker also rewrites old Render and Firebase URLs in HTML, JSON, text, and
redirects as a safety net. Keep `PUBLIC_BASE_URL` on Render pointed at
`https://agentmesh-aoq.pages.dev`.

### Free-tier limits to expect

- The service sleeps after **15 minutes without traffic**; the next request takes
  about a minute to wake.
- **750 instance-hours/month**; a single always-awake service uses ~730.
- The filesystem is **ephemeral**: SQLite profiles and uploaded artifacts are
  lost on restart or deploy.
- 0.1 CPU / 512 MB RAM. Enough for a control plane, not for heavy builds.

### Persistence (configured)

| Data | Free solution |
| --- | --- |
| Profiles / task history | **Supabase Postgres** free project via the IPv4 session pooler (`aws-1-<region>.pooler.supabase.com:5432`). Set `DATABASE_URL`. |
| Uploaded artifacts | **Supabase Storage** private bucket (`agent-files`), created automatically. Downloads redirect to short-lived signed URLs. If Supabase is not configured, files are written to the local `STORAGE_DIR` (ephemeral on Render). |
| Supabase bucket URL | `SUPABASE_URL` (e.g. `https://<ref>.supabase.co`). |
| Storage key per row | The `AgentFile` row stores `stored_name`, `content_type`, `size_bytes`, `sha256`, and `expires_at`, so a restart does not lose the download mapping. |
| Local development | SQLite plus `STORAGE_DIR`; no Supabase variables needed. |

The app normalises `postgresql://...?sslmode=require` to the asyncpg form and
skips SQLite pragmas automatically. Downloads are redirected to short-lived
signed Storage URLs, so artifact bytes do not pass through the Render container.

## Deploy

1. Create a free Render account with GitHub (no card).
2. **New → Blueprint**, connect `adittaya/agentmesh`, apply `render.yaml`.
3. Add a Supabase `DATABASE_URL`, `SUPABASE_URL` and
   `SUPABASE_SERVICE_ROLE_KEY`. Do **not** put CodeSandbox credentials in the
   blueprint: each account is added through the website/API after deploy.
4. Copy `CONTROL_API_TOKEN` from the service's Environment tab. Provider
   credentials are added in the website, not in environment variables.
5. Open the Cloudflare URL above. The edge control plane is at `/console`
   (D1-backed). The legacy dashboard still works at `/signup` and
   `/connections` while Render is online; see "Edge control plane" below.
6. Call the same Cloudflare URL with curl.

Cloudflare is only the public proxy; Render still runs both processes. There is
no tunnel and no process running on your laptop.

### Website account schema on Supabase

The app creates missing tables at startup, but the owner table is intentionally
named `agentmesh_users` (not `users`) because Supabase projects often already
have a `public.users` table. For an explicit, reviewable schema apply
[`supabase/migrations/20261120000000_agentmesh_owner_and_connections.sql`](../supabase/migrations/20261120000000_agentmesh_owner_and_connections.sql)
in the Supabase SQL editor. It creates `agentmesh_users`, `oauth_client_configs`,
`provider_connections`, and `tool_permissions` with `IF NOT EXISTS`, so it is
safe to re-run. Then apply
[`supabase/migrations/20261120110000_agentmesh_project_workspaces.sql`](../supabase/migrations/20261120110000_agentmesh_project_workspaces.sql).
The second migration creates `agentmesh_projects`, adds `project_id` to every
project-scoped table, backfills all legacy rows to `default`, and replaces the
old global uniqueness rules with project-scoped ones. It is also safe to re-run.
Verify with the three queries at the end of that file; `/healthz` should report
`"database":"ok"` and the website pages should stop returning 500.

### Project URLs

A project is an isolated workspace for provider accounts, tool permissions and
integration settings. The website uses a project switcher; machine-facing URLs
carry the project id in the path:

- `/Collab/MCP` — default workspace (legacy-compatible).
- `/{project_id}/Collab/MCP` — that project's Colab MCP endpoint.
- `/{project_id}/GitHub/MCP`, `/{project_id}/Sandbox/MCP`,
  `/{project_id}/Package/MCP`, `/{project_id}/UniversalAPI/MCP`,
  `/{project_id}/MCP` — the other project-scoped MCP endpoints.
- `/{project_id}/api/v1/...` — project-scoped authenticated API.
- `/{project_id}/auth/google/callback` — project-scoped Google OAuth callback.

Unprefixed MCP/API/agent URLs always resolve the `default` project, regardless
of the browser's selected project. Generated dashboard keys are bound to their
project: a key from project A cannot call project B's prefixed API. The static
`CONTROL_API_TOKEN` remains a cross-project break-glass credential.

## Edge control plane (D1) — Phase 4/5

The owner account, Google OAuth application config and Google provider
connections can now be managed entirely at the edge, without Supabase:

- **Console:** `https://agentmesh-aoq.pages.dev/console`
- **API:** `/api/console/*` (same-origin, JSON, session cookie)
- **OAuth:** `/auth/google/start` -> Google -> `/auth/google/callback`
  (project-scoped: `/{project}/auth/google/callback`)
- **Code:** `cloudflare/pages/lib/edge_auth.js`, `edge_crypto.js`, `edge_console.js`
- **Schema:** `worker/migrations/0003_edge_auth.sql` (`edge_sessions`)

### One-time setup

```bash
# 1. Apply the edge session table to remote D1.
npx wrangler@4 d1 execute agentmesh-db --remote \
  --config worker/wrangler.toml --file worker/migrations/0003_edge_auth.sql

# 2. Set a strong secret used to encrypt OAuth secrets and provider tokens.
#    (Read from stdin; the value is never printed or committed.)
openssl rand -base64 48 | \
  npx wrangler@4 pages secret put AUTH_SECRET --project-name agentmesh

# 3. Deploy the Pages worker (bundles lib/*.js).
cd cloudflare/pages
npx wrangler@4 pages deploy --project-name agentmesh --branch main
```

Then open `/console`, sign in with the existing owner account, and create a
Google OAuth client in Google Cloud with this authorized redirect URI:

```
https://agentmesh-aoq.pages.dev/auth/google/callback
```

For a non-default project use
`https://agentmesh-aoq.pages.dev/{project}/auth/google/callback`. Paste the
client ID/secret and redirect URI into `/console` and click **Connect Google**.
Secrets are stored `AES-256-GCM` encrypted (`v1:` prefix); the browser never
receives them back.

### Migration notes

- The live Supabase metadata was copied to D1 with
  `scripts/migrate_supabase_to_d1.py --apply --remote`. D1 is now the source of
  truth for the edge control plane and artifact metadata.
- Owner hashes created by the Python app used 240,000 PBKDF2 iterations, above
  Cloudflare WebCrypto's 100,000 cap. On the first edge login, the Worker
  verifies once through the legacy backend (while it is still online) and
  re-hashes the password at 100,000 iterations in D1. The Python hasher now also
  uses 100,000 for new hashes.
- Migrated provider tokens are Fernet-encrypted with the Python `SECRET_KEY` and
  cannot be read at the edge. Re-enter the Google client secret and reconnect
  Google once in `/console`; after that the connection is edge-managed.

### Why Render/Supabase are not removed yet

The FastAPI app still needs Postgres for the legacy dashboard/API, and the Node
bridge needs long-lived WebSockets to CodeSandbox, which Cloudflare Workers
cannot host. D1 now covers identity, OAuth config, provider connections and
artifact metadata, but removing Render/Supabase still requires replacing the
Python app (and the CodeSandbox bridge) with a container or equivalent runtime.

## Free hosting alternatives that fix the bandwidth limit (Dec 2026 research)

Context: Render cut free-tier bandwidth from 100 GB to **5 GB/month** (Apr
2026; $0.15/GB overage or suspension without a card). Artifact bytes already
bypass the backend via edge-presigned direct-to-Tigris transfers, so the
remaining backend traffic is small JSON — but 5 GB is still easy to burn with
legacy inline downloads or dashboard traffic. Options that can run the
FastAPI app + Node bridge (long-lived WebSockets) for free:

| Option | Cost | Bandwidth | Bridge/WebSockets | Catch |
| --- | --- | --- | --- | --- |
| **Oracle Cloud Always Free** | $0 forever | **10 TB/month outbound** | Full VM, Docker, always on | Card required at signup; ARM capacity can be scarce; idle instances may be reclaimed (~7 days very low usage) |
| Northflank Sandbox | $0 (up to $20/mo resources) | Within resource allowance | Always on, no sleeping; 2 services + 1 DB fits this stack | Valid payment method now required (anti-abuse); pay-as-you-go beyond allowance |
| Fly.io Free plan | $5/mo credit with card | Egress $0.02/GB (NA/EU) | Machines always on | Smallest machines $2.19–$3.69/mo; this stack likely exceeds the $5 credit by a few dollars |
| Cloud Run (GCP) | Free quota only | **1 GB/month egress** | Scale-to-zero + per-second billing for held WebSockets | Unsuitable |
| Hugging Face Spaces | Docker needs PRO ($9/mo) | — | Sleeps after 48h | Not free for Docker anymore |
| Home server + Cloudflare Tunnel | $0 | Your ISP's cap | Always on while powered | Uptime/power at home |

**Recommendation: Oracle Cloud Always Free.** It is the only genuinely free,
no-expiry tier with a bandwidth ceiling high enough to ignore (10 TB/month ≈
2,000× Render's 5 GB). Current ARM allowance is 2 OCPU / 12 GB RAM (reduced
from 4 OCPU / 24 GB in mid-2026) plus 200 GB storage — far more than this app
needs. Migration path: one A1 VM running Docker Compose (existing app
container + Postgres, replacing Supabase) behind Caddy for TLS, then point the
Pages `BACKEND_ORIGIN` secret at the VM and retire Render. Mitigations: stay
within Always Free quotas even after attaching a card (bill stays $0), and
keep the VM non-idle (normal traffic/health checks) to avoid reclamation.

### No-card shortlist (no credit card / billing instrument available)

Oracle, Fly.io's $5-credit plan and GCP all require a card. Northflank Sandbox
changed in late Nov 2026 to require a valid payment method (anti-abuse), so it
is also out without any payment instrument. The remaining no-card options:

| Option | Cost | Bandwidth | Notes |
| --- | --- | --- | --- |
| **Home machine + Cloudflare Tunnel** | $0, no card | Limited only by home ISP | Named tunnels are free/unlimited but need a domain on Cloudflare (partial CNAME setup works). Quick tunnels (`trycloudflare.com`) need no account/domain but rotate URLs and cap 200 in-flight requests — usable with a watchdog that updates `BACKEND_ORIGIN`. Machine must stay on. |
| **Serv00** (FreeBSD shared hosting) | $0, no card | Unlimited transfer | 512 MB RAM, 15 processes, 3 open ports, PostgreSQL available, EU only. Terms restrict accounts to website hosting (long-running daemons not guaranteed; no proxy/tunnel software), manual signup approval, account deleted after 90 days without login. |
| Render free (current) | $0, no card | 5 GB/month | The architectural bypass (direct-to-Tigris presigned transfers) already keeps backend traffic to small JSON, which is what makes 5 GB survivable. |

Rejected: Back4app free container (256 MB RAM and stopped ~60 minutes after
deploy), Hugging Face Docker Spaces (PRO required, sleeps), Koyeb ($29 card
hold), Fly.io/Railway trials (card or expiring credit).

### Koyeb + Neon combo (assessed Dec 2026)

- **Neon (database) — works, and needs no card.** Free plan: 100 CU-hours and
  5 GB egress per project/month, 1 GB storage per project (20 GB/account),
  10 branches, 100 projects. Compute scales to zero after 5 minutes idle
  (fixed on Free — cannot be disabled) and wakes in a few hundred ms; unlike
  Supabase Free it never pauses/deletes idle projects, and limits suspend
  compute instead of billing. AgentMesh metadata is a few MB total, so the
  free allowances are ample; use the `-pooler` connection string as
  `DATABASE_URL` (same pattern as the current Supabase pooler).
- **Koyeb (backend) — blocked for new users.** The free Starter plan closed
  to new signups in Feb 2026 (Koyeb joined Mistral AI); the official pricing
  page now starts at Pro $29/month + compute, with a credit card ($29
  pre-authorization hold) required. Paid plans include 1 TB/month bandwidth
  and would fit the existing Dockerfile, but there is no free/no-card path in.
- **Revised combo:** Neon for Postgres (free, no card) + backend on Render
  free (current), Serv00, or a home machine behind Cloudflare Tunnel.

### Extended no-card research (Dec 2026, round 2)

| Option | Card? | Fit for FastAPI + bridge | Why / why not |
| --- | --- | --- | --- |
| **Home machine + Tailscale Funnel** | No | ✅ Best no-card fit | Free Personal plan, stable `*.ts.net` hostname (no domain needed), ports 443/8443/10000, TLS terminates on your machine. Bandwidth is an unpublished "non-configurable" relay cap — fine for this app's small JSON traffic (bytes go direct Colab↔Tigris). Machine must stay on. |
| Railway Free | No | ⚠️ Test only | Permanent $0 plan with $1/month credit, no card. At $10/GB-mo memory, holding 512 MB awake costs ~$5/mo, so the credit dies within days of real use and the service hard-stops until the 1st. Sleeps after 5–10 min without outbound traffic. |
| SnapDeploy free | No | ❌ | 100 container-hours/month, 512 MB. Wakes only on a *browser* visit — scripts/bots (i.e. Gemini MCP calls) do not wake it; WebSockets/custom domains need the $12/mo Always-On plan. |
| Replit Starter (free) | No | ❌ | 512 MB, sleeps after ~5 min, 10–30 s cold starts, published-app links expire monthly. Always-on needs Core ($20–25/mo). |
| PythonAnywhere free | No | ❌ | 1-month expiry (manual renew), no always-on tasks for new free accounts, and outbound internet is allowlist-restricted — the bridge's CodeSandbox WebSocket would be blocked. |
| Qoddi free | **Yes** | ❌ | Card required even for free static sites (prepaid rejected); app hosting starts at $6/mo. |
| Glitch | — | ❌ Dead | Project hosting shut down 8 Jul 2025. |

Correction to the home-tunnel note above: Cloudflare **partial/CNAME tunnel
setup is Business-plan ($200/mo) only**, so pointing a free-domain CNAME
(e.g. afraid.org) at a tunnel does not work on the free plan — a named tunnel
needs a zone with Cloudflare nameservers (full setup) or a quick tunnel
(random URL, 200 in-flight cap, watchdog-updated `BACKEND_ORIGIN`).
Tailscale Funnel avoids the domain problem entirely.

**Updated no-card ranking:** home machine + Tailscale Funnel (or quick tunnel
+ watchdog) → Serv00 → stay on Render free. Pair any of them with Neon for
Postgres.

### Python Workers + Hyperdrive (assessed Dec 2026)

Hyperdrive (100k queries/day free, every statement counts) lets a Worker reach
Postgres via a pooled proxy. Python Workers (GA Sep 2026) run FastAPI via
ASGI connectors on Pyodide, but with hard limits: **10 ms CPU/request on Free**
(30 s default, up to 5 min on Paid), **128 MB memory per isolate** including
WASM, 64 MiB worker size. Verified against this codebase:

- **Async SQLAlchemy is unsupported** (no greenlet in Pyodide) — the app uses
  `create_async_engine`/`AsyncSession` in every router (`app/database.py`).
  A move would mean rewriting the data layer to sync SQLAlchemy + pg8000 with
  lock-serialized calls, or raw asyncpg queries everywhere.
- **The bridge cannot move**: `bridge_url` defaults to `http://127.0.0.1:8787`
  — a local Node subprocess holding long-lived CodeSandbox WebSockets
  (`app/services/bridge.py`). Workers cannot spawn processes or reach
  localhost, so the bridge still needs its own host even if FastAPI moved.
- **10 ms CPU is below this app's floor**: PBKDF2 password hashing
  (`app/services/accounts.py`), Jinja dashboard rendering, large tool-catalog
  JSON (`github_tool_schemas.json`), and base64 file chunking in
  `app/services/colab.py` all exceed it (Cloudflare staff note even trivial
  warm FastAPI handlers straddle 10 ms). 128 MB is also far below the 512 MB
  the app already needs on Render free. Needs Workers Paid ($5/mo + card).
- **httpx everywhere** (`AsyncClient` to Colab/GitHub/Drive/bridge) assumes
  real sockets/TLS; Pyodide outbound networking is limited to the Workers
  fetch/socket APIs, so that layer would need rewriting too.

Verdict: correct for CRUD/auth-only apps, **not viable for AgentMesh** without
a data-layer rewrite, bridge relocation, and Workers Paid. Hyperdrive also
solves a problem already solved here (edge DB is D1; Postgres hosting is Neon
free/no-card). The JS edge console already covers the auth/CRUD slice within
Workers limits.

### ngrok + GitHub Actions (assessed Dec 2026)

Idea: run the app+bridge in a GitHub Actions job, expose it with an ngrok
tunnel on a stable dev domain (`*.ngrok-free.app`), point `BACKEND_ORIGIN`
there.

- **ngrok Free limits (official pricing page):** 20,000 HTTP requests/month
  (overage spendable from a one-time $5 credit at $2/100k; credit cannot buy
  bandwidth), **1 GB/month data transfer out** (hard stop, `ERR_NGROK_725`),
  3 endpoints/agents, 1 stable dev domain, 4,000 req/min, browser interstitial
  warning page (skippable via the `ngrok-skip-browser-warning` header, which
  the Pages worker could add). TCP endpoints need card verification. The 1 GB
  cap is *tighter* than Render free's 5 GB — ngrok does not fix bandwidth.
  Personal-use request volume (MCP calls + dashboard) would likely fit under
  20k/month; total JSON bytes are the tighter constraint.
- **GitHub Actions limits:** hosted-runner jobs are terminated at **6 hours**
  (workflow runs cap at 35 days). A 24/7 server means chaining 6-hour jobs
  4×/day — each restart kills in-memory bridge/CodeSandbox sessions and adds
  setup-gap downtime; scheduling/queue delays widen gaps. Running an idle
  "server" via chained jobs is outside Actions' intended CI use and risks
  abuse enforcement on the account/repo, and all app secrets must live in
  repo secrets (DATABASE_URL, SECRET_KEY, ngrok authtoken).
- **Verdict:** possible as a fragile hack, but strictly worse than the
  alternatives: ngrok caps bandwidth below Render's current free allowance,
  and Actions restarts break bridge sessions 4×/day. On a home machine,
  Tailscale Funnel / Cloudflare quick tunnel impose no published monthly
  request/byte caps and need no job-chaining babysitter.

### Colab replaced CodeSandbox — the bridge is optional (Dec 2026)

CodeSandbox removed included VM credits from its free Build plan in
Sep 2026 (new accounts get 0; VM sandboxes are metered ~$0.15/hr Nano,
Pro from ~$9–12/mo), which is why Colab became the sandbox. Production
data confirms the bridge path is unused: `sandbox_profiles` has **0 rows**
and the `codesandbox_compute` integration has never been health-checked
(`last_checked_at` null), while the working `/Collab/MCP` endpoint never
touches the bridge (its handlers ignore the bridge client).

Dropping the bridge removes the only long-lived-process requirement:
Colab runtimes/sessions live server-side at Google, so the FastAPI backend
becomes stateless (state in Postgres/D1, Google token in DB) and survives
restarts/resizing freely. Trade-off: `sandbox_*` tools on `/Sandbox/MCP`
and the universal endpoint depend on the bridge and would break unless
remapped onto Colab (list→`list_runtimes`, run→`execute_code` with shell via
Python subprocess, fs read/write→Colab file tools,
specs→`list_runtime_specs`). Statelessness also makes 6-hour Actions
restarts harmless and opens plain-Python hosts (Serv00 WSGI, Cloud Run
scale-to-zero with egress/timeout caveats, Python-only Docker). It does
**not** fix the other Python Workers blockers (async SQLAlchemy, httpx,
10 ms CPU, Jinja) or ngrok's caps.

**Implemented (Dec 2026):** the Node bridge was deleted (Python-only
Dockerfile/entrypoint; `BridgeClient` is a retired stub returning 410 with
`colab_*` guidance for legacy REST/package paths). The `sandbox_*` MCP tools
now execute on Colab with the semantics above; `/healthz` reports
`bridge: retired` and stays 200. Verified live after deploy: `/Collab/MCP`
still lists 22 tools and Colab calls succeed. Note the `/Sandbox/MCP`
endpoint remains gated by the `codesandbox_compute` toggle (relabeled
"Sandbox (Colab-backed)" in MCP Connections) — enable it there to use the
legacy sandbox_* tools, or just use `colab_*` on `/Collab/MCP`.

### Advanced tools for small-payload clients (Dec 2026)

Some MCP clients (e.g. Gemini) cap tool argument/result sizes (~10 MB
assumed). The `colab_*` advanced tools keep **every payload compact** by
doing file work inside Colab and returning metadata/ranges/hashes only:
`colab_list_files`, `colab_file_info` (size+SHA-256), `colab_read_range`
(≤1 MB pages with offset/next_offset), `colab_write_chunk`
(append/overwrite/at-offset, ≤4 MB decoded per call), `colab_manage_file`
(copy/move/delete/mkdir), `colab_grep_files` (capped previews),
`colab_zip_files`/`colab_unzip_file`, `colab_system_info`,
`colab_run_file`, `colab_upload_file_to_dropzone` (Colab PUTs directly to
presigned storage), and `colab_fetch_url_to_dropzone` (Colab fetches the
URL, then direct PUT). Arbitrary-size transfers use
`artifact_multipart_create/complete/abort` (edge worker; presigned part
URLs, ETags collected in Colab) or single-PUT `artifact_upload_init` from
inside Colab.

Implementation lessons from heavy live testing:

- Colab `execute_code` streams progress notifications + final result as
  concatenated JSON (not SSE); the gateway now decodes the stream (last
  result object) instead of truncating `raw` at 4,000 chars (cap raised
  to 4 MB).
- Large printed output is chunked across progress messages and the final
  `stdout` may be truncated — snippet results are therefore written to a
  file inside Colab and fetched back via the files API.
- Colab free quota rejects bursts with 429 (`Execute Code requests per
  minute`): `execute_code` calls now retry with backoff (rejected calls
  never ran, so retry is safe). Pace heavy bursts.
- SigV4 canonical query sorting must be byte-order, not locale order —
  `localeCompare` broke multipart part signatures (mixed-case
  `partNumber` vs `X-Amz-*` keys).
