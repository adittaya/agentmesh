# AgentMesh — Agent & MCP Guide

AgentMesh is a unified MCP bridge platform and control plane. It provides a stable HTTP/MCP-style surface for AI clients and agents to:

- discover sandbox profiles and connected integrations;
- run shell commands and Python snippets in managed sandboxes;
- read and write files, inspect CPU/memory/disk, and manage sandbox lifecycle;
- execute authorized Google Colab GPU MCP operations through server-side integration;
- search, read, create and copy Google Drive files through the official Drive MCP API;
- call configured external APIs via the Universal API Bridge and authorized GitHub MCP tools;
- wake hibernated devboxes automatically and orchestrate independent work in parallel;
- upload large artifacts and return public, expiring download links.

The control plane owns downstream provider credentials (CodeSandbox, Google/Colab, GitHub, external API secrets) when configured in the website. MCP clients never receive those provider credentials. Agents and MCP clients use AgentMesh-issued control-plane capabilities/tokens or tokenized manifest URLs managed from the website.

> This is an **MCP-style REST API**. It can be wrapped by a native MCP stdio/streamable-HTTP adapter (see [Native MCP adapter](#native-mcp-adapter)), but the wire protocol exposed here is JSON over HTTPS.

---

## 1. Connection

| Item | Value |
| --- | --- |
| Base URL | `{BASE_URL}` (your deployment) |
| Auth | `Authorization: Bearer <ACCESS_TOKEN>` |
| Alternate auth | `X-API-Key: <ACCESS_TOKEN>` |
| Token sources | Dashboard-generated API key, or the static `CONTROL_API_TOKEN` |
| Content type | `application/json` for JSON endpoints |
| Public docs | `GET /docs` (OpenAPI), `GET /agent.md` (this file) |
| Tokenized manifest | `GET /agent.md?token=<ACCESS_TOKEN>` embeds the token in the examples |
| Health | `GET /healthz` (liveness/readiness), `GET /api/v1/health` (authenticated) |

Every `/api/v1/*` endpoint except the public download URL requires a token when `CONTROL_API_TOKEN` is configured. Dashboard-generated keys can expire or be revoked. In local development the token may be blank; do not expose that configuration to a network.

### Project workspaces

Projects are isolated workspaces. Each project has its own provider accounts,
active/default account selection, tool permissions, integration configuration,
API keys, sandboxes, tasks and files. Insert a project id after the base URL to
address a non-default workspace:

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

Dashboard-generated keys are project-bound. A key created for project A cannot
authenticate project B's prefixed API. The static `CONTROL_API_TOKEN` is a
cross-project break-glass credential.

### Scoped capabilities

Dashboard-generated keys are scoped. The static `CONTROL_API_TOKEN` has full access. Unknown scopes are ignored, and a key with no recognized scopes has no API access.

| Scope | Required for |
| --- | --- |
| `sandbox` | Sandbox profiles, run/files/specs/status/resume/hibernate, `/api/v1/health` |
| `files` | Artifact upload, list and delete (download URLs are public capability tokens) |
| `orchestrate` | `/api/v1/orchestrate/parallel` — also requires `sandbox`, since tasks execute sandbox operations |
| `integrations` | Integration registry and tool discovery |
| `colab` | Google Colab GPU MCP tools |
| `universal_api` | Universal API Bridge calls |
| `github_mcp` | GitHub MCP tools |
| `google_drive` | Google Drive MCP tools |
| `packages` | Universal Package Downloader tools and package plans |
| `admin` | Administrative alias for all capabilities |

A denied call returns HTTP 403 with a stable error code:

```json
{"error": {"code": "insufficient_scope", "message": "This capability does not permit 'sandbox' access.", "details": {"required_scope": "sandbox"}}}
```

`/api/v1/*` calls are also rate-limited in-process; excess calls return HTTP 429 with code `rate_limited`.

```bash
export SC_BASE="http://127.0.0.1:8000"
export SC_TOKEN="replace-with-your-control-plane-token"

curl -s "$SC_BASE/api/v1/sandboxes" \
  -H "Authorization: Bearer $SC_TOKEN"
```

### Profile ID vs CodeSandbox sandbox ID

The API path parameter named `sandbox_id` is the **AgentMesh sandbox/profile ID** (a UUID) returned by `GET /api/v1/sandboxes`. It is not the raw CodeSandbox ID. This lets one control plane manage several accounts/workspaces and lets the dashboard rotate credentials without changing agent code.

---

## 2. Quickstart

```bash
# 1. Discover a profile
curl -s "$SC_BASE/api/v1/sandboxes" \
  -H "Authorization: Bearer $SC_TOKEN"

# 2. Run a command (replace PROFILE_ID)
curl -s -X POST "$SC_BASE/api/v1/sandbox/PROFILE_ID/run" \
  -H "Authorization: Bearer $SC_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "command": "python3 -c \"print(42)\"",
    "mode": "shell",
    "cwd": "/project/sandbox",
    "timeout_seconds": 120
  }'
```

A non-zero command exit is **not** an HTTP error. The response is `200 OK` with `exit_code`, `stdout`, and `stderr`. Always inspect the exit code before reporting success.

---

## 3. Endpoint reference

| Method | Path | Purpose | Auth |
| --- | --- | --- | --- |
| `GET` | `/api/v1/sandboxes` | List profiles and statuses | Bearer |
| `POST` | `/api/v1/sandboxes` | Create a profile (curl/agent flow) | Bearer |
| `DELETE` | `/api/v1/sandboxes/{profile_id}` | Delete a profile + credential | Bearer |
| `POST` | `/api/v1/sandbox/{profile_id}/run` | Run shell/Python | Bearer |
| `POST` | `/api/v1/sandbox/{profile_id}/fs/write` | Write text/base64 file | Bearer |
| `POST` | `/api/v1/sandbox/{profile_id}/fs/read` | Read file (bounded) | Bearer |
| `GET` | `/api/v1/sandbox/{profile_id}/specs` | CPU/RAM/disk | Bearer |
| `GET` | `/api/v1/sandbox/{profile_id}/status` | Check state (no wake) | Bearer |
| `POST` | `/api/v1/sandbox/{profile_id}/resume` | Wake and wait | Bearer |
| `POST` | `/api/v1/sandbox/{profile_id}/hibernate` | Sleep devbox | Bearer |
| `POST` | `/api/v1/orchestrate/parallel` | Fan out tasks | Bearer |
| `POST` | `/api/v1/agent/upload` | Upload artifact | Bearer |
| `GET` | `/api/v1/agent/files` | List artifacts | Bearer |
| `DELETE` | `/api/v1/agent/files/{token}` | Delete artifact | Bearer |
| `GET` | `/api/v1/agent/download/{token}` | Public download | Public |
| `GET` | `/api/v1/integrations` | List integration registry/status | Bearer |
| `GET` | `/api/v1/integrations/tools` | List discovered integration tools | Bearer |
| `GET` | `/api/v1/integrations/{key}` | Get integration details | Bearer |
| `POST` | `/api/v1/integrations/colab/*` | Execute authorized Colab MCP tools | Bearer |
| `GET` | `/api/v1/integrations/universal-api/endpoints` | List configured API endpoint names (masked) | Bearer |
| `POST` | `/api/v1/integrations/universal-api/*` | Execute configured API bridge calls | Bearer |
| `POST` | `/api/v1/integrations/github-mcp/*` | Execute authorized GitHub MCP tools | Bearer |
| `POST` | `/api/v1/integrations/google-drive/*` | Execute authorized Google Drive MCP tools | Bearer (`google_drive`) |
| `POST` | `/api/v1/packages/resolve-dependencies` | `resolve_dependencies` tool | Bearer (`packages`) |
| `POST` | `/api/v1/packages/download` | `download_package` tool | Bearer (`packages`) |
| `POST` | `/api/v1/packages/install` | `install_package` tool (approval required) | Bearer (`packages`) |
| `POST` | `/api/v1/packages/status` | `get_package_status` tool | Bearer (`packages`) |
| `GET` | `/api/v1/packages/plans` | List package plans | Bearer (`packages`) |
| `GET` | `/api/v1/packages/plans/{plan_id}` | Inspect one package plan | Bearer (`packages`) |
| `DELETE` | `/api/v1/packages/plans/{plan_id}` | Clean up a plan and staged files | Bearer (`packages`) |
| `GET` | `/api/v1/health` | Authenticated health | Bearer |
| `POST` | `/{project_id}/Collab/MCP` | JSON-RPC 2.0 `tools/call` for Colab tools | Public (website toggle) |
| `POST` | `/{project_id}/Sandbox/MCP` | JSON-RPC 2.0 `tools/call` for sandbox tools | Public (website toggle) |
| `POST` | `/{project_id}/Package/MCP` | JSON-RPC 2.0 `tools/call` for package tools | Public (website toggle) |
| `POST` | `/{project_id}/GitHub/MCP` | JSON-RPC 2.0 `tools/call` for GitHub tools | Public (website toggle) |
| `POST` | `/{project_id}/Drive/MCP` | JSON-RPC 2.0 `tools/call` for Google Drive tools | Public (website toggle) |
| `POST` | `/{project_id}/UniversalAPI/MCP` | JSON-RPC 2.0 `tools/call` for configured API tools | Public (website toggle) |
| `POST` | `/{project_id}/MCP` | All-in-one JSON-RPC 2.0 tool router | Public (website toggle) |

For the default project, omit `/{project_id}`; the unprefixed paths above remain
valid aliases.

### 3.1 Create a sandbox profile

```http
POST /api/v1/sandboxes
Content-Type: application/json
Authorization: Bearer $SC_TOKEN

{
  "name": "build-runner-01",
  "csb_sandbox_id": "gl24xk",
  "csb_api_key": "csb_v1_..."
}
```

Returns `201 Created` with the profile. The API key is encrypted and never
returned. Use the short API sandbox ID (`gl24xk`), not the dashboard URL slug
(`fast-water-gl24xk`).

### 3.2 List sandboxes

```http
GET /api/v1/sandboxes
```

```json
{
  "sandboxes": [
    {
      "id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11",
      "name": "build-runner-01",
      "sandbox_id": "abc123def456",
      "status": "active",
      "last_error": null,
      "last_seen_at": "2026-11-10T09:31:02Z",
      "created_at": "2026-11-10T09:30:00Z",
      "active_tasks": 0
    }
  ]
}
```

`status` is `active`, `sleeping`, or `error`. `active_tasks` counts queued/running operations for that profile.

### 3.2 Run a command

```http
POST /api/v1/sandbox/{profile_id}/run
Content-Type: application/json
```

```json
{
  "command": "pytest -q",
  "mode": "shell",
  "cwd": "/project/sandbox",
  "env": { "CI": "1" },
  "timeout_seconds": 120
}
```

| Field | Type | Default | Notes |
| --- | --- | --- | --- |
| `command` | string | required | Shell script or Python source |
| `mode` | `shell` \| `python` | `shell` | Python mode writes a temp `.py` file and runs `python3` |
| `cwd` | string | sandbox default | Must exist, otherwise exit code `96` |
| `env` | object | `{}` | Up to 100 string variables |
| `timeout_seconds` | integer | `120` | `1..1800`; a timeout returns exit code `124` |

Response:

```json
{
  "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11",
  "task_id": "f3c2f7be-0e31-4a48-90bd-52f1f4a1a111",
  "stdout": "42\n",
  "stderr": "",
  "exit_code": 0,
  "timed_out": false,
  "duration_ms": 184,
  "woke": false
}
```

`woke: true` means the devbox was hibernated and the control plane resumed it before retrying the operation.

### 3.3 Write a file

```http
POST /api/v1/sandbox/{profile_id}/fs/write
```

```json
{
  "path": "/project/sandbox/report.txt",
  "content": "hello from the agent",
  "encoding": "text",
  "create_dirs": true,
  "overwrite": true
}
```

- `encoding: "text"` writes UTF-8.
- `encoding: "base64"` decodes the content as binary.
- `create_dirs` defaults to `true`.
- `overwrite` defaults to `true`.
- JSON content is capped at 25,000,000 characters by the API schema.

Response:

```json
{
  "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11",
  "task_id": "f3c2f7be-0e31-4a48-90bd-52f1f4a1a111",
  "path": "/project/sandbox/report.txt",
  "bytes_written": 18,
  "duration_ms": 92,
  "woke": false
}
```

### 3.4 Read a file

```http
POST /api/v1/sandbox/{profile_id}/fs/read
```

```json
{
  "path": "/project/sandbox/report.txt",
  "encoding": "text",
  "max_bytes": 2000000
}
```

- `max_bytes` is `1..5,000,000`.
- Check `truncated`; do not treat a truncated read as the whole file.
- Use `encoding: "base64"` for binary files.

Response:

```json
{
  "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11",
  "task_id": "f3c2f7be-0e31-4a48-90bd-52f1f4a1a111",
  "path": "/project/sandbox/report.txt",
  "content": "hello from the agent",
  "encoding": "text",
  "size_bytes": 18,
  "truncated": false,
  "duration_ms": 88,
  "woke": false
}
```

### 3.5 Inspect specs

```http
GET /api/v1/sandbox/{profile_id}/specs
```

```json
{
  "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11",
  "task_id": "f3c2f7be-0e31-4a48-90bd-52f1f4a1a111",
  "cpu": { "cores": 4, "raw": "4" },
  "memory": { "raw": "               total ..." },
  "disk": { "raw": "Filesystem ..." },
  "raw": "###CPU###\n4\n###MEMORY###\n...",
  "duration_ms": 240,
  "woke": false
}
```

### 3.6 Status, resume, hibernate

```http
GET  /api/v1/sandbox/{profile_id}/status
POST /api/v1/sandbox/{profile_id}/resume
POST /api/v1/sandbox/{profile_id}/hibernate
```

- `status` never wakes a sleeping devbox.
- `resume` waits for the in-sandbox agent session to connect and returns `bootup_type` (`RUNNING`, `RESUME`, `CLEAN`, or `FORK`).
- `hibernate` preserves files; the next execution resumes the devbox automatically.

```json
{
  "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11",
  "status": "sleeping",
  "detail": null
}
```

### 3.7 Parallel orchestration

```http
POST /api/v1/orchestrate/parallel
```

```json
{
  "tasks": [
    {
      "name": "unit tests",
      "action": "run",
      "command": "pytest -q",
      "cwd": "/project/sandbox",
      "timeout_seconds": 300
    },
    {
      "name": "production build",
      "action": "run",
      "command": "npm run build",
      "cwd": "/project/sandbox"
    },
    {
      "name": "read build log",
      "action": "fs_read",
      "path": "/project/sandbox/build.log"
    },
    {
      "name": "host specs",
      "action": "specs",
      "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11"
    }
  ],
  "strategy": "least_loaded",
  "max_concurrency": 8
}
```

| Field | Notes |
| --- | --- |
| `tasks` | 1–100 independent tasks |
| `tasks[].action` | `run`, `fs_write`, `fs_read`, `specs` |
| `tasks[].sandbox_id` | Optional pin to one profile |
| `sandbox_ids` | Optional pool of profiles; defaults to every `active` profile |
| `strategy` | `round_robin` or `least_loaded` |
| `max_concurrency` | 1–20 |

Dependent steps must not be parallelized. A task may only read a file produced by another task if that file already exists before the request starts.

Response (abridged):

```json
{
  "orchestration_id": "6f1f9d2e-2c3f-4f3e-a5a0-3d2f6a2f6c11",
  "sandbox_ids": ["d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11"],
  "task_count": 4,
  "succeeded": 4,
  "failed": 0,
  "duration_ms": 1840,
  "results": [
    {
      "index": 0,
      "name": "unit tests",
      "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11",
      "action": "run",
      "status": "success",
      "result": {
        "task_id": "…",
        "stdout": "…",
        "stderr": "",
        "exit_code": 0,
        "timed_out": false,
        "woke": false
      },
      "error": null,
      "duration_ms": 920
    }
  ]
}
```

Results are returned in input order. `status` is `success` or `error`; inspect `result.exit_code` even when the task status is `success`.

### 3.8 Artifact dropzone (legacy)

Uploads are streamed to disk, capped while streaming, atomically moved into place, and retained for **7 days** by default. Pass `expires_in=1d`, `7d`, `30d`, or `never` to choose a different retention.

```bash
curl -s -X POST "$SC_BASE/api/v1/agent/upload" \
  -H "Authorization: Bearer $SC_TOKEN" \
  -F "file=@./output.zip" \
  -F "expires_in=7d"
```

```json
{
  "ok": true,
  "token": "qS8...unguessable...",
  "download_url": "{BASE_URL}/api/v1/agent/download/qS8...",
  "filename": "output.zip",
  "size_bytes": 4821934,
  "sha256": "2f...",
  "expires_at": "2026-11-17T09:30:00Z",
  "expires_in_days": 7
}
```

`expires_in_days` is `null` for a never-expiring file.

**Public download:**

```http
GET /api/v1/agent/download/{token}
```

No auth header is required for the download itself. The 256-bit token is the capability. Expired or deleted files return `410 Gone`; unknown tokens return `404 Not Found`.

List and delete:

```http
GET    /api/v1/agent/files?limit=50
DELETE /api/v1/agent/files/{token}
```

The cleanup worker runs every hour, removes expired rows and bytes, deletes orphaned files older than the retention period, and removes stale temporary upload files. Expired links are also deleted lazily on first access.

---

### 3.8 Artifact presigned flow (Gemini/Colab — no Gemini `curl`)

**New direct-to-storage flow** (primary, recommended for large files). Gemini custom MCP + Colab execute Python `requests`; bytes go Colab <-> Tigris/S3 directly, never through Render/Worker/DB.

**Step 1 — init (MCP small JSON):**

```http
POST /api/v1/agent/uploads/init
Content-Type: application/x-www-form-urlencoded

filename=output.zip&content_type=application/octet-stream&expires_in=1h&size_bytes=4194304
```

Response (201):

```json
{
  "token": "d02d6d27...",
  "artifact_id": "d02d6d27...",
  "upload": {
    "provider": "s3",
    "method": "PUT",
    "url": "https://fly.storage.tigris.dev/agentmesh-artifacts-1796912168/1796914517998_d02d6d27502d43f0aaa82179e7f3910a1a939f8303ed6b85_output.zip?X-Amz-...",
    "headers": {"Content-Type": "application/octet-stream"},
    "expires_in_seconds": 3600
  },
  "download_url": "https://agentmesh-aoq.pages.dev/api/v1/agent/download/d02d6d27...",
  "expires_at": "2026-12-10T15:55:17.998Z",
  "max_bytes": 2147483648,
  "note": "Upload bytes directly to upload.url via HTTP PUT from Google Colab. Do not use Gemini shell/curl. Then call complete endpoint."
}
```

**Step 2 — upload (Colab direct PUT, NOT via Gemini/backend):**

```python
import requests, hashlib
data = open("output.zip", "rb").read()
put = requests.put(upload_url, data=data)   # direct to Tigris
put.raise_for_status()
```

**Step 3 — complete (MCP):**

```http
POST /api/v1/agent/uploads/complete
Content-Type: application/x-www-form-urlencoded

token=d02d6d27...&size_bytes=4194304&sha256=2f...
```

Response (200):

```json
{
  "ok": true,
  "token": "d02d6d27...",
  "artifact_id": "d02d6d27...",
  "download_url": "https://agentmesh-aoq.pages.dev/api/v1/agent/download/d02d6d27...",
  "filename": "output.zip",
  "size_bytes": 4194304,
  "sha256": "2f..."
}
```

**Step 4 — download (Colab direct GET, NOT via Gemini):**

```python
dl = requests.get(download_url, headers={"User-Agent": "Mozilla/5.0"})
out = dl.content   # bytes from Tigris, SHA256 verified
```

**Step 5 — MCP artifact tools (Colab-friendly)**

| Tool | MCP call | Returns |
|---|---|---|
| `artifact_upload_init` | `tools/call {name: "artifact_upload_init", arguments:{filename, content_type, size_bytes, expires_in}}` | `{token, upload.url, download_url, expires_at}` |
| `artifact_upload_complete` | `tools/call {name: "artifact_upload_complete", arguments:{token, size_bytes, sha256}}` | `{ok, token, download_url, filename, size_bytes, sha256}` |
| `artifact_get_download_url` | `tools/call {name: "artifact_get_download_url", arguments:{token}}` | `{token, artifact_id, filename, content_type, size_bytes, sha256, download_url, direct}` |

All three are available on `/Collab/MCP` (and universal `/MCP`). Gemini orchestrates small JSON; Colab does HTTP PUT/GET to presigned URLs.

**Step 6 — system repair guide tool**

| Tool | MCP call | Returns |
|---|---|---|
| `system_fix_guide` (alias `agentmesh_system_fix_guide`) | `tools/call {name: "system_fix_guide", arguments:{problem?, include_live_checks?, brief?}}` | Full ordered troubleshooting guide, safe non-secret edge/storage diagnostics, and symptom-targeted fixes |

The guide is handled at the Cloudflare edge before backend fallback, so it remains available when Render/Colab is degraded. Example symptoms: `create_runtime quota`, `401 on /mcp`, `unknown tool`, `artifact list broken`. Use `brief:true` for a compact targeted answer.

---

### 3.9 Integration registry and tool discovery

AgentMesh exposes a modular integration registry managed from the website. Provider credentials are stored encrypted server-side and never returned to MCP clients.

```http
GET /api/v1/integrations
GET /api/v1/integrations/tools
GET /api/v1/integrations/{key}
```

Use these endpoints to discover enabled integrations, status/health/configuration state (masked), and available tool metadata.

### 3.10 Google Colab GPU MCP (server-side authorized)

When the `colab_gpu` integration is enabled and configured in the website with server-side Colab/Google credentials, AgentMesh can proxy authorized tool calls to Google's official Colab MCP endpoint (`https://colaboratory.googleapis.com/mcp` by default).

Endpoints:

- `POST /api/v1/integrations/colab/tools/{tool_name}`
- Convenience routes: `/start-runtime`, `/list-runtimes`, `/get-runtime`, `/check-gpu`, `/create-session`, `/execute-code`, `/get-execution`, `/install-packages`, `/upload-file`, `/download-file`, `/list-sessions`, `/delete-session`, `/stop-runtime`

Request body:

```json
{ "arguments": { "...": "tool-specific" } }
```

Notes:

- Actual runtime creation, GPU availability, and execution depend on Colab account/subscription, quota, and service capacity. AgentMesh does not simulate Colab GPUs.
- If not configured/authorized, requests return a clear configuration/authorization error without exposing secrets.

### 3.11 Universal API Bridge

The `universal_api` integration lets AgentMesh execute configured external HTTP API requests with server-side credentials.

- `GET /api/v1/integrations/universal-api/endpoints`
- `POST /api/v1/integrations/universal-api/call`
- `POST /api/v1/integrations/universal-api/health`

Call body (example):

```json
{
  "endpoint_name": "list_items",
  "query": {"limit": 10},
  "body": null
}
```

Configuration is managed in the website (e.g. `base_url`, `headers`, `bearer_token`/`api_key`, and named `endpoints`). Requests are executed server-side; upstream credentials are not exposed to MCP clients.

### 3.12 GitHub MCP

When the `github_mcp` integration is enabled, AgentMesh resolves the active website GitHub connection and proxies authorized calls to GitHub's MCP service (default `https://api.githubcopilot.com/mcp/`). Legacy server-side integration config remains a fallback.

- `POST /GitHub/MCP` — public JSON-RPC endpoint; no bearer token, gated by website toggles.
- `POST /api/v1/integrations/github-mcp/tools/{tool_name}`
- `POST /api/v1/integrations/github-mcp/call` with body `{ "tool": "tool_name", "arguments": { ... } }`

The catalog covers all official GitHub MCP tools plus AgentMesh REST-backed tools for releases, release assets, Actions artifacts, repository archives and GitHub Packages. Website controls can set `X-MCP-Toolsets`, `X-MCP-Tools`, `X-MCP-Exclude-Tools`, read-only, lockdown, insiders and features headers. Package tools require a classic PAT with `read:packages`. See `docs/GITHUB_CONTROL_REFERENCE.md` for the full inventory and scope guidance.

### 3.13 Universal Package Downloader

A modular feature (integration key `package_downloader`) that installs OS and language packages in **online or fully offline** sandboxes. It uses the existing bridge for detection, chunked file transfer and installation; it does not run a second MCP server and the sandbox never needs internet access when an MCP download service is configured.

Supported package managers: **APT** (Ubuntu/Debian and derivatives, highest priority), **RPM** (Fedora/RHEL/Rocky/AlmaLinux), **APK** (Alpine), **pip/uv**, **npm/pnpm**, and **Cargo**. The manager is auto-detected from `/etc/os-release` and `uname -m`; an explicit `target` (`os`, `distro?`, `codename?`, `arch`, `manager?`) can be supplied when a sandbox cannot be queried.

**Workflow**

1. `resolve_dependencies` — dry-run resolution (MCP service, sandbox dry-run, or request-only when no sandbox/service exists).
2. `download_package` — fetches artifacts on the control plane, writes `manifest.json` + per-artifact SHA-256 sums into a `tar.gz` bundle, stores it in a private 0700 directory, and pushes it to the sandbox in base64 chunks through `fs/write`.
3. The response includes a **one-time `approval_token`** and a `plan_id`. Show the plan to a human before continuing.
4. `install_package` — re-verifies checksums, reassembles and extracts the bundle in the sandbox, verifies its SHA-256 there, then runs the manager's **offline-only** install command. Privileged commands use `sudo` when available.
5. `get_package_status` — read-only check of installed state and plan status.
6. `DELETE /api/v1/packages/plans/{plan_id}` — cleanup (or set `cleanup_after_install: true` on install).

Configuration on the `package_downloader` integration (MCP Connections dashboard):

| Config key | Purpose |
|---|---|
| `service_endpoint` | HTTPS URL of the internet-connected MCP download service (JSON-RPC `tools/call`). This value wins over any other configured endpoint for download-service calls. |
| `download_tool` | Service tool for artifact retrieval (default `download_package`). |
| `access_token` / `api_key` | Server-side credential for the download service. |
| `allowed_tools` / `denied_tools` | Tool allow/deny lists, enforced by the shared MCP gateway. |
| `allowed_repositories` | URL prefixes permitted for direct downloads; defaults to public Debian/Ubuntu/Fedora/Alpine/PyPI/npm/crates.io roots. |
| `require_approval` | Default `true`. Explicitly set `false` only for trusted automation. |
| `max_bundle_bytes` | Maximum bundle size in bytes (default 268435456). |
| `service_timeout_seconds` | Download-service timeout (default 120). |

For offline sandboxes, configure `service_endpoint` and keep `offline: true` (the default). Without a service, only language registries can be used and only with `offline: false`. Native OS packages always require the MCP download service.

```bash
# 1) Resolve dependencies against the detected Ubuntu/Debian target
curl -s -X POST "$SC_BASE/api/v1/packages/resolve-dependencies" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","packages":[{"name":"nginx","version":"1.24.0"}]}'

# 2) Download + transfer a verified offline bundle
curl -s -X POST "$SC_BASE/api/v1/packages/download" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","packages":[{"name":"nginx","version":"1.24.0"}],"offline":true'
# -> {"plan_id":"...","approval_token":"...","bundle":{"sha256":"..."}, ...}

# 3) Install only after explicit approval
curl -s -X POST "$SC_BASE/api/v1/packages/install" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","plan_id":"PLAN_ID","approval_token":"APPROVAL_TOKEN","verify_checksums":true}'

# 4) Inspect state
curl -s -X POST "$SC_BASE/api/v1/packages/status" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","package":"nginx","plan_id":"PLAN_ID"}'
```

Errors are stable: `incompatible_package_manager` (422), `download_service_not_configured` (409), `package_approval_required` (403), `package_bundle_error` (500), `package_install_failed` (502), and `package_already_installed` (409).

### 3.14 Friendly MCP endpoints (no bearer token)

AgentMesh offers two public JSON-RPC 2.0 shapes. Neither requires an AgentMesh bearer token — access is controlled by the integration on/off switch, the active provider connection, and per-tool toggles in the website (Connections). Turning an integration off there immediately returns a JSON-RPC `-32001` error; disabling one tool returns `-32003`. Human dashboard login is unaffected.

**Dedicated endpoints** expose one integration each:

| Path | Integration key | Requires server-side credentials |
|---|---|---|
| `/Collab/MCP` | `colab_gpu` | Yes |
| `/Sandbox/MCP` | `codesandbox_compute` | No (toggle only) |
| `/Package/MCP` | `package_downloader` | No (toggle only) |
| `/GitHub/MCP` | `github_mcp` | Yes |
| `/Drive/MCP` | `google_drive` | Yes |
| `/UniversalAPI/MCP` | `universal_api` | Yes |

**All-in-one endpoint**: `POST /MCP` (alias `/UniversalMCP`) exposes every tool from every enabled integration through a single URL. Each `tools/call` is routed to its owning integration and checked against that integration's toggle before execution. `tools/list` only returns tools whose integration is currently enabled, so the tool list is an exact reflection of website toggle state. `GET /MCP` reports each integration's `enabled` and `configured` flags plus its dedicated path.

Supported methods on all paths: `initialize`, `tools/list`, `tools/call`. A `GET` on any path returns a usage document.

```bash
BASE="https://agentmesh-aoq.pages.dev"

# Discover available tools for an integration
curl -s -X POST "$BASE/Collab/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'

# Run a command — no Authorization header required
curl -s -X POST "$BASE/Sandbox/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":2,
       "params":{"name":"sandbox_run","arguments":{"sandbox_id":"PROFILE_ID","command":"uname -a"}}}'

# Call a Colab tool (requires the Colab connection enabled + authorized on the website)
curl -s -X POST "$BASE/Collab/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":3,
       "params":{"name":"colab_check_gpu","arguments":{}}}'

# Call a Drive tool (requires the Google connection with Drive scopes + Drive toggle on)
curl -s -X POST "$BASE/Drive/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":7,
       "params":{"name":"drive_search_files","arguments":{"query":"title contains '\''Report'\''"}}}'

# Call a package tool (requires the Package Downloader toggle on)
curl -s -X POST "$BASE/Package/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":4,
       "params":{"name":"resolve_dependencies",
                  "arguments":{"target":{"os":"ubuntu","arch":"amd64"},"packages":[{"name":"curl"}]}}}'

# All-in-one: list only the tools whose integrations are enabled on the website
curl -s -X POST "$BASE/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":5}'

# All-in-one: the same call is routed to its owning integration and toggle
curl -s -X POST "$BASE/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":6,
       "params":{"name":"sandbox_list","arguments":{}}}'

# Inspect toggle/configuration state and the dedicated path for each integration
curl -s "$BASE/MCP"
```

Successful `tools/call` responses use MCP content blocks and also include `structuredContent` when the tool result is an object:

```json
{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"{...}"}],"structuredContent":{...}}}
```

JSON-RPC error codes: `-32600` invalid request, `-32601` method/tool not found, `-32602` invalid params, `-32603` internal error, `-32600` invalid request, `-32601` method/tool not found, `-32602` invalid params, `-32603` internal error, `-32000` application error (details in `error.data.code`), `-32001` integration disabled, `-32002` integration enabled but not authorized, `-32003` tool disabled in website tool-access controls.

### 3.15 Website owner accounts and provider connections

AgentMesh is a personal, single-owner website. The first visit to `/signup` creates the owner account; sign-up then closes and `/login` handles later sessions. Legacy `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD` HTTP Basic still works as a fallback, but is no longer required in production.

All provider credentials are managed in the website, not in `.env`:

1. Open **Connections** (`/connections`) and add a Google **Web application** OAuth client ID, secret, and redirect URI. The secret is Fernet-encrypted in the database. Leave the secret field blank on later saves to keep the stored value.
2. Enable the Colab API in Google Cloud and add the displayed redirect URI to the OAuth client. For Drive, also enable the Google Drive API and Drive MCP API, add the `drive.readonly` and `drive.file` scopes to the consent screen, and enable the OAuth client for AI-powered agents. Click **Connect Google account** once per Google account. Google authorization-code responses are verified with a short-lived session `state`; access and refresh tokens are encrypted at rest and refreshed automatically. One Google connection backs both the Colab and Drive bridges for that project.
3. Add one or more GitHub personal access tokens in the same page. Their `/user` identity is looked up when possible; the token is encrypted at rest.
4. Use **Make active** to choose which Colab or GitHub account the friendly MCP endpoints use. Only one connection per provider is active; inactive connections remain available as standby accounts.
5. Use **MCP tool access** to enable or disable every registered tool. Toggles apply to both the dedicated and all-in-one MCP paths and to the authenticated `/api/v1/*` tool routes. A disabled tool returns JSON-RPC `-32003` (or HTTP 403 on REST routes).

Legacy integration-config credentials still work as a fallback when no active website connection exists, so existing deployments keep working after the upgrade.

### 3.16 Google Drive MCP (server-side authorized)

When the `google_drive` integration is enabled, AgentMesh resolves the project's active website Google connection (the same credential as Colab) and proxies authorized calls to Google's official Drive MCP API (default `https://drivemcp.googleapis.com/mcp/v1`, Developer Preview). Legacy server-side integration config remains a fallback.

- `POST /Drive/MCP` — public JSON-RPC endpoint; no bearer token, gated by website toggles.
- `POST /{project_id}/Drive/MCP` — the same endpoint for a non-default project.
- `POST /api/v1/integrations/google-drive/tools/{tool_name}`
- `POST /api/v1/integrations/google-drive/call` with body `{ "tool": "drive_search_files", "arguments": { ... } }`

Tools (website names map 1:1 to the official upstream tools): `drive_search_files`, `drive_list_recent_files`, `drive_get_file_metadata`, `drive_get_file_permissions`, `drive_read_file_content`, `drive_download_file_content`, `drive_create_file`, `drive_copy_file`.

Requirements on the Google Cloud side: Drive API (`drive.googleapis.com`) and Drive MCP API (`drivemcp.googleapis.com`) enabled, OAuth consent screen scopes `https://www.googleapis.com/auth/drive.readonly` and `https://www.googleapis.com/auth/drive.file`, and an agent-enabled OAuth client. Connecting with the Drive scopes granted auto-enables the Drive bridge; the owner can still disable it or individual tools in Connections.

---

### 3.17 AgentMesh artifact management (storage cleanup)

To prevent storage from filling up, Gemini/agents can list, check stats, and delete artifacts.

**List artifacts:**

```http
GET /api/v1/agent/files?limit=50
```

Response includes token, filename, size_bytes, content_type, expires_at, created_at, expired flag.

**Storage stats:**

```http
POST /api/v1/agent/artifact_storage_stats
```

```json
{
  "count": 23,
  "total_bytes": 10485760,
  "expired_count": 5,
  "expired_bytes": 2097152,
  "truncated": false
}
```

**List artifacts with cleanup info:**

```http
POST /api/v1/agent/artifact_list
```

```json
{
  "count": 23,
  "truncated": false,
  "artifacts": [
    {
      "token": "d02d6d27...",
      "filename": "output.zip",
      "size_bytes": 4194304,
      "content_type": "application/octet-stream",
      "expires_at": "2026-12-17T09:30:00Z",
      "created_at": "2026-12-10T09:30:00Z",
      "expired": false
    }
  ]
}
```

**Delete artifact:**

```http
POST /api/v1/agent/artifact_delete
```

```json
{
  "token": "d02d6d27..."
}
```

Response:

```json
{
  "ok": true,
  "token": "d02d6d27...",
  "filename": "output.zip",
  "size_bytes": 4194304
}
```

**Cleanup expired artifacts (dry-run):**

```http
POST /api/v1/agent/artifact_cleanup_expired
```

```json
{
  "dry_run": true,
  "scanned": 200,
  "would_delete_count": 5,
  "would_delete": [
    {"token": "d02d6d27...", "filename": "output.zip", "size_bytes": 4194304, "expires_at": "2026-05-01T09:30:00Z"}
  ]
}
```

**Full cleanup (not dry-run):**

```http
POST /api/v1/agent/artifact_cleanup_expired
```

```json
{
  "ok": true,
  "scanned": 200,
  "deleted_count": 5,
  "deleted": [
    {"token": "d02d6d27...", "filename": "output.zip", "size_bytes": 4194304}
  ]
}
```

**Update artifact expiry:**

```http
POST /api/v1/agent/artifact_update_expiry
```

```json
{
  "token": "d02d6d27...",
  "expires_in": "30d"
}
```

Response:

```json
{
  "ok": true,
  "token": "d02d6d27...",
  "filename": "output.zip",
  "expires_at": "2026-12-10T09:30:00Z"
}
```

### 3.9 Integration registry and tool discovery

AgentMesh exposes a modular integration registry managed from the website. Provider credentials are stored encrypted server-side and never returned to MCP clients.

```http
GET /api/v1/integrations
GET /api/v1/integrations/tools
GET /api/v1/integrations/{key}
```

Use these endpoints to discover enabled integrations, status/health/configuration state (masked), and available tool metadata.

### 3.10 Google Colab GPU MCP (server-side authorized)

When the `colab_gpu` integration is enabled and configured in the website with server-side Colab/Google credentials, AgentMesh can proxy authorized tool calls to Google’s official Colab MCP endpoint (`https://colaboratory.googleapis.com/mcp` by default).

Endpoints:

- `POST /api/v1/integrations/colab/tools/{tool_name}`
- Convenience routes: `/start-runtime`, `/list-runtimes`, `/get-runtime`, `/check-gpu`, `/create-session`, `/execute-code`, `/get-execution`, `/install-packages`, `/upload-file`, `/download-file`, `/list-sessions`, `/delete-session`, `/stop-runtime`

Request body:

```json
{ "arguments": { "...": "tool-specific" } }
```

Notes:
- Actual runtime creation, GPU availability, and execution depend on Colab account/subscription, quota, and service capacity. AgentMesh does not simulate Colab GPUs.
- If not configured/authorized, requests return a clear configuration/authorization error without exposing secrets.

### 3.11 Universal API Bridge

The `universal_api` integration lets AgentMesh execute configured external HTTP API requests with server-side credentials.

- `GET /api/v1/integrations/universal-api/endpoints`
- `POST /api/v1/integrations/universal-api/call`
- `POST /api/v1/integrations/universal-api/health`

Call body (example):

```json
{
  "endpoint_name": "list_items",
  "query": {"limit": 10},
  "body": null
}
```

Configuration is managed in the website (e.g. `base_url`, `headers`, `bearer_token`/`api_key`, and named `endpoints`). Requests are executed server-side; upstream credentials are not exposed to MCP clients.

### 3.12 GitHub MCP

When the `github_mcp` integration is enabled, AgentMesh resolves the active website GitHub connection and proxies authorized calls to GitHub’s MCP service (default `https://api.githubcopilot.com/mcp/`). Legacy server-side integration config remains a fallback.

- `POST /GitHub/MCP` — public JSON-RPC endpoint; no bearer token, gated by website toggles.
- `POST /api/v1/integrations/github-mcp/tools/{tool_name}`
- `POST /api/v1/integrations/github-mcp/call` with body `{ "tool": "tool_name", "arguments": { ... } }`

The catalog covers all official GitHub MCP tools plus AgentMesh REST-backed tools for releases, release assets, Actions artifacts, repository archives and GitHub Packages. Website controls can set `X-MCP-Toolsets`, `X-MCP-Tools`, `X-MCP-Exclude-Tools`, read-only, lockdown, insiders and features headers. Package tools require a classic PAT with `read:packages`. See `docs/GITHUB_CONTROL_REFERENCE.md` for the full inventory and scope guidance.

### 3.13 Universal Package Downloader

A modular feature (integration key `package_downloader`) that installs OS and language packages in **online or fully offline** sandboxes. It uses the existing bridge for detection, chunked file transfer and installation; it does not run a second MCP server and the sandbox never needs internet access when an MCP download service is configured.

Supported package managers: **APT** (Ubuntu/Debian and derivatives, highest priority), **RPM** (Fedora/RHEL/Rocky/AlmaLinux), **APK** (Alpine), **pip/uv**, **npm/pnpm**, and **Cargo**. The manager is auto-detected from `/etc/os-release` and `uname -m`; an explicit `target` (`os`, `distro?`, `codename?`, `arch`, `manager?`) can be supplied when a sandbox cannot be queried.

**Workflow**

1. `resolve_dependencies` — dry-run resolution (MCP service, sandbox dry-run, or request-only when no sandbox/service exists).
2. `download_package` — fetches artifacts on the control plane, writes `manifest.json` + per-artifact SHA-256 sums into a `tar.gz` bundle, stores it in a private 0700 directory, and pushes it to the sandbox in base64 chunks through `fs/write`.
3. The response includes a **one-time `approval_token`** and a `plan_id`. Show the plan to a human before continuing.
4. `install_package` — re-verifies checksums, reassembles and extracts the bundle in the sandbox, verifies its SHA-256 there, then runs the manager's **offline-only** install command. Privileged commands use `sudo` when available.
5. `get_package_status` — read-only check of installed state and plan status.
6. `DELETE /api/v1/packages/plans/{plan_id}` — cleanup (or set `cleanup_after_install: true` on install).

Configuration on the `package_downloader` integration (MCP Connections dashboard):

| Config key | Purpose |
| --- | --- |
| `service_endpoint` | HTTPS URL of the internet-connected MCP download service (JSON-RPC `tools/call`). This value wins over any other configured endpoint for download-service calls. |
| `download_tool` | Service tool for artifact retrieval (default `download_package`). |
| `access_token` / `api_key` | Server-side credential for the download service. |
| `allowed_tools` / `denied_tools` | Tool allow/deny lists, enforced by the shared MCP gateway. |
| `allowed_repositories` | URL prefixes permitted for direct downloads; defaults to public Debian/Ubuntu/Fedora/Alpine/PyPI/npm/crates.io roots. |
| `require_approval` | Default `true`. Explicitly set `false` only for trusted automation. |
| `max_bundle_bytes` | Maximum bundle size in bytes (default 268435456). |
| `service_timeout_seconds` | Download-service timeout (default 120). |

For offline sandboxes, configure `service_endpoint` and keep `offline: true` (the default). Without a service, only language registries can be used and only with `offline: false`. Native OS packages always require the MCP download service.

```bash
# 1) Resolve dependencies against the detected Ubuntu/Debian target
curl -s -X POST "$SC_BASE/api/v1/packages/resolve-dependencies" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","packages":[{"name":"nginx","version":"1.24.0"}]}'

# 2) Download + transfer a verified offline bundle
curl -s -X POST "$SC_BASE/api/v1/packages/download" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","packages":[{"name":"nginx","version":"1.24.0"}],"offline":true}'
# -> {"plan_id":"...","approval_token":"...","bundle":{"sha256":"..."}, ...}

# 3) Install only after explicit approval
curl -s -X POST "$SC_BASE/api/v1/packages/install" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","plan_id":"PLAN_ID","approval_token":"APPROVAL_TOKEN","verify_checksums":true}'

# 4) Inspect state
curl -s -X POST "$SC_BASE/api/v1/packages/status" \
  -H "Authorization: Bearer $SC_TOKEN" -H 'Content-Type: application/json' \
  -d '{"sandbox_id":"PROFILE_ID","package":"nginx","plan_id":"PLAN_ID"}'
```

Example explicit target (no sandbox needed for planning):

```json
{"target": {"os": "alpine", "arch": "aarch64"}, "packages": [{"name": "curl"}], "offline": false}
```

Errors are stable: `incompatible_package_manager` (422), `download_service_not_configured` (409), `package_approval_required` (403), `package_bundle_error` (500), `package_install_failed` (502), and `package_already_installed` (409).

### 3.14 Friendly MCP endpoints (no bearer token)

AgentMesh offers two public JSON-RPC 2.0 shapes. Neither requires an AgentMesh bearer token — access is controlled by the integration on/off switch, the active provider connection, and per-tool toggles in the website (Connections). Turning an integration off there immediately returns a JSON-RPC `-32001` error; disabling one tool returns `-32003`. Human dashboard login is unaffected.

**Dedicated endpoints** expose one integration each:

| Path | Integration key | Requires server-side credentials |
| --- | --- | --- |
| `/Collab/MCP` | `colab_gpu` | Yes |
| `/Sandbox/MCP` | `codesandbox_compute` | No (toggle only) |
| `/Package/MCP` | `package_downloader` | No (toggle only) |
| `/GitHub/MCP` | `github_mcp` | Yes |
| `/Drive/MCP` | `google_drive` | Yes |
| `/UniversalAPI/MCP` | `universal_api` | Yes |

**All-in-one endpoint**: `POST /MCP` (alias `/UniversalMCP`) exposes every tool from every enabled integration through a single URL. Each `tools/call` is routed to its owning integration and checked against that integration's toggle before execution. `tools/list` only returns tools whose integration is currently enabled, so the tool list is an exact reflection of website toggle state. `GET /MCP` reports each integration's `enabled` and `configured` flags plus its dedicated path.

Supported methods on all paths: `initialize`, `tools/list`, `tools/call`. A `GET` on any path returns a usage document.

```bash
BASE="https://agentmesh-aoq.pages.dev"

# Discover available tools for an integration
curl -s -X POST "$BASE/Sandbox/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'

# Run a command — no Authorization header required
curl -s -X POST "$BASE/Sandbox/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":2,
       "params":{"name":"sandbox_run","arguments":{"sandbox_id":"PROFILE_ID","command":"uname -a"}}}'

# Call a Colab tool (requires the Colab connection enabled + authorized on the website)
curl -s -X POST "$BASE/Collab/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":3,
       "params":{"name":"colab_check_gpu","arguments":{}}}'

# Call a Drive tool (requires the Google connection with Drive scopes + Drive toggle on)
curl -s -X POST "$BASE/Drive/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":7,
       "params":{"name":"drive_search_files","arguments":{"query":"title contains '\''Report'\''"}}}'

# Call a package tool (requires the Package Downloader toggle on)
curl -s -X POST "$BASE/Package/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":4,
       "params":{"name":"resolve_dependencies",
                 "arguments":{"target":{"os":"ubuntu","arch":"amd64"},"packages":[{"name":"curl"}]}}}'

# All-in-one: list only the tools whose integrations are enabled on the website
curl -s -X POST "$BASE/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":5}'

# All-in-one: the same call is routed to its owning integration and toggle
curl -s -X POST "$BASE/MCP" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","method":"tools/call","id":6,
       "params":{"name":"sandbox_list","arguments":{}}}'

# Inspect toggle/configuration state and the dedicated path for each integration
curl -s "$BASE/MCP"
```

Successful `tools/call` responses use MCP content blocks and also include `structuredContent` when the tool result is an object:

```json
{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"{...}"}],"structuredContent":{...}}}
```

JSON-RPC error codes: `-32600` invalid request, `-32601` method/tool not found, `-32602` invalid params, `-32603` internal error, `-32000` application error (details in `error.data.code`), `-32001` integration disabled, `-32002` integration enabled but not authorized, `-32003` tool disabled in website tool-access controls.

### 3.15 Website owner accounts and provider connections

AgentMesh is a personal, single-owner website. The first visit to `/signup` creates the owner account; sign-up then closes and `/login` handles later sessions. Legacy `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD` HTTP Basic still works as a fallback, but is no longer required in production.

All provider credentials are managed in the website, not in `.env`:

1. Open **Connections** (`/connections`) and add a Google **Web application** OAuth client ID, secret, and redirect URI. The secret is Fernet-encrypted in the database. Leave the secret field blank on later saves to keep the stored value.
2. Enable the Colab API in Google Cloud and add the displayed redirect URI to the OAuth client. For Drive, also enable the Google Drive API and Drive MCP API, add the `drive.readonly` and `drive.file` scopes to the consent screen, and enable the OAuth client for AI-powered agents. Click **Connect Google account** once per Google account. Google authorization-code responses are verified with a short-lived session `state`; access and refresh tokens are encrypted at rest and refreshed automatically. One Google connection backs both the Colab and Drive bridges for that project.
3. Add one or more GitHub personal access tokens in the same page. Their `/user` identity is looked up when possible; the token is encrypted at rest.
4. Use **Make active** to choose which Colab or GitHub account the friendly MCP endpoints use. Only one connection per provider is active; inactive connections remain available as standby accounts.
5. Use **MCP tool access** to enable or disable every registered tool. Toggles apply to both the dedicated and all-in-one MCP paths and to the authenticated `/api/v1/*` tool routes. A disabled tool returns JSON-RPC `-32003` (or HTTP 403 on REST routes).

Legacy integration-config credentials still work as a fallback when no active website connection exists, so existing deployments keep working after the upgrade.

### 3.16 Google Drive MCP (server-side authorized)

When the `google_drive` integration is enabled, AgentMesh resolves the project's active website Google connection (the same credential as Colab) and proxies authorized calls to Google's official Drive MCP API (default `https://drivemcp.googleapis.com/mcp/v1`, Developer Preview). Legacy server-side integration config remains a fallback.

- `POST /Drive/MCP` — public JSON-RPC endpoint; no bearer token, gated by website toggles.
- `POST /{project_id}/Drive/MCP` — the same endpoint for a non-default project.
- `POST /api/v1/integrations/google-drive/tools/{tool_name}`
- `POST /api/v1/integrations/google-drive/call` with body `{ "tool": "drive_search_files", "arguments": { ... } }`

Tools (website names map 1:1 to the official upstream tools): `drive_search_files`, `drive_list_recent_files`, `drive_get_file_metadata`, `drive_get_file_permissions`, `drive_read_file_content`, `drive_download_file_content`, `drive_create_file`, `drive_copy_file`.

Requirements on the Google Cloud side: Drive API (`drive.googleapis.com`) and Drive MCP API (`drivemcp.googleapis.com`) enabled, OAuth consent screen scopes `https://www.googleapis.com/auth/drive.readonly` and `https://www.googleapis.com/auth/drive.file`, and an agent-enabled OAuth client. Connections authorized before the Drive scopes were added keep working for Colab; reconnect the Google account (Token Manager → Generate Google Refresh Token) to grant Drive access. Connecting with the Drive scopes granted auto-enables the Drive bridge; the owner can still disable it or individual tools in Connections.

---

## 4. Auto-wake semantics

CodeSandbox hibernates idle devboxes. AgentMesh handles this in two layers:

1. The Node bridge caches SDK sessions. If a session is hibernated or disconnected, it calls `sandboxes.resume()`, reconnects, and retries the operation once.
2. FastAPI catches a `sandbox_suspended`/`409` response, calls `POST /v1/resume`, and retries the operation once more.

The response includes `woke: true` when a wake happened. `GET .../status` is the only operation that intentionally does **not** wake a devbox.

If the sandbox was resumed but the agent session did not become ready in time, the API returns:

```json
{
  "error": {
    "code": "sandbox_suspended",
    "message": "The sandbox was resumed but did not become ready in time.",
    "details": { "sandbox_id": "d3b07384-d9a0-4f0d-8c1a-2c4a7d6b4c11" }
  }
}
```

Retry with backoff, or call `POST .../resume` explicitly.

---

## 5. Error contract

All application errors use one envelope:

```json
{
  "error": {
    "code": "sandbox_not_found",
    "message": "No sandbox profile exists with id '…'.",
    "details": {}
  }
}
```

| HTTP | Code | Meaning |
| --- | --- | --- |
| `422` | `invalid_request` | Bridge rejected a field |
| `401` | `http_401` | Missing/invalid control-plane token |
| `404` | `sandbox_not_found` | Unknown profile ID |
| `404` | `file_not_found` | Sandbox path does not exist |
| `409` | `sandbox_suspended` | Wake/readiness failed; retry later |
| `409` | `credential_error` | Stored CodeSandbox key cannot be decrypted; re-enter it |
| `413` | `upload_too_large` | Upload exceeds `MAX_UPLOAD_BYTES` |
| `422` | `validation_error` | Request body/path validation failed |
| `502` | `codesandbox_error` | Upstream CodeSandbox failure |
| `502` | `codesandbox_auth_failed` | CodeSandbox rejected the profile token |
| `503` | `bridge_unavailable` | Node bridge is down/unreachable |
| `504` | `bridge_timeout` | Bridge or CodeSandbox timed out |

A non-zero command exit is **not** in this table: it is a successful HTTP response with `exit_code != 0`.

---

## 6. MCP tool definitions

Use these definitions with an OpenAI-compatible tool-calling loop or adapt them for an MCP host. Replace `{BASE_URL}` with your deployment URL. The host should inject the bearer token; do not let the model choose or echo it.

```json
[
  {
    "type": "function",
    "function": {
      "name": "list_sandboxes",
      "description": "List CodeSandbox profiles available to this control plane.",
      "parameters": {
        "type": "object",
        "properties": {},
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "run_command",
      "description": "Run a shell command or Python snippet inside a sandbox.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id", "command"],
        "properties": {
          "sandbox_id": { "type": "string", "description": "Profile ID from list_sandboxes" },
          "command": { "type": "string" },
          "mode": { "type": "string", "enum": ["shell", "python"], "default": "shell" },
          "cwd": { "type": "string" },
          "env": { "type": "object", "additionalProperties": { "type": "string" } },
          "timeout_seconds": { "type": "integer", "minimum": 1, "maximum": 1800 }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "write_sandbox_file",
      "description": "Write a text or base64-encoded file inside a sandbox.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id", "path", "content"],
        "properties": {
          "sandbox_id": { "type": "string" },
          "path": { "type": "string" },
          "content": { "type": "string" },
          "encoding": { "type": "string", "enum": ["text", "base64"], "default": "text" },
          "create_dirs": { "type": "boolean", "default": true },
          "overwrite": { "type": "boolean", "default": true }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "read_sandbox_file",
      "description": "Read a file from a sandbox with a hard byte cap.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id", "path"],
        "properties": {
          "sandbox_id": { "type": "string" },
          "path": { "type": "string" },
          "encoding": { "type": "string", "enum": ["text", "base64"], "default": "text" },
          "max_bytes": { "type": "integer", "minimum": 1, "maximum": 5000000 }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "get_sandbox_specs",
      "description": "Return CPU, memory, and disk information for a sandbox.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id"],
        "properties": { "sandbox_id": { "type": "string" } },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "get_sandbox_status",
      "description": "Check whether a sandbox is active or sleeping without waking it.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id"],
        "properties": { "sandbox_id": { "type": "string" } },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "resume_sandbox",
      "description": "Wake a hibernated sandbox and wait for its agent session.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id"],
        "properties": { "sandbox_id": { "type": "string" } },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "hibernate_sandbox",
      "description": "Hibernate a sandbox while preserving its files.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id"],
        "properties": { "sandbox_id": { "type": "string" } },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "orchestrate_parallel",
      "description": "Distribute independent tasks across one or more sandboxes.",
      "parameters": {
        "type": "object",
        "required": ["tasks"],
        "properties": {
          "tasks": {
            "type": "array",
            "minItems": 1,
            "maxItems": 100,
            "items": {
              "type": "object",
              "required": ["action"],
              "properties": {
                "name": { "type": "string" },
                "sandbox_id": { "type": "string" },
                "action": { "type": "string", "enum": ["run", "fs_write", "fs_read", "specs"] },
                "command": { "type": "string" },
                "mode": { "type": "string", "enum": ["shell", "python"] },
                "cwd": { "type": "string" },
                "env": { "type": "object", "additionalProperties": { "type": "string" } },
                "timeout_seconds": { "type": "integer", "minimum": 1, "maximum": 1800 },
                "path": { "type": "string" },
                "content": { "type": "string" },
                "encoding": { "type": "string", "enum": ["text", "base64"] },
                "create_dirs": { "type": "boolean" }
              }
            }
          },
          "sandbox_ids": { "type": "array", "items": { "type": "string" }, "maxItems": 50 },
          "strategy": { "type": "string", "enum": ["round_robin", "least_loaded"] },
          "max_concurrency": { "type": "integer", "minimum": 1, "maximum": 20 }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "upload_artifact",
      "description": "Upload a generated file and return a public, expiring download URL.",
      "parameters": {
        "type": "object",
        "required": ["file_path"],
        "properties": {
          "file_path": {
            "type": "string",
            "description": "Host-side path of the file to upload with multipart/form-data"
          }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "list_artifacts",
      "description": "List non-expired uploaded artifacts and their download URLs.",
      "parameters": {
        "type": "object",
        "properties": {
          "limit": { "type": "integer", "minimum": 1, "maximum": 200, "default": 50 }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "delete_artifact",
      "description": "Delete an uploaded artifact immediately.",
      "parameters": {
        "type": "object",
        "required": ["token"],
        "properties": { "token": { "type": "string" } },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "download_package",
      "description": "Download packages/dependencies into a checksum-verified offline bundle and transfer it to a sandbox. Returns a plan_id and one-time approval_token.",
      "parameters": {
        "type": "object",
        "required": ["packages"],
        "properties": {
          "sandbox_id": { "type": "string", "description": "AgentMesh profile ID; omit only when 'target' is provided" },
          "target": {
            "type": "object",
            "description": "Explicit os/arch target when no sandbox is available",
            "properties": {
              "os": { "type": "string" },
              "distro": { "type": "string" },
              "codename": { "type": "string" },
              "arch": { "type": "string" },
              "manager": { "type": "string", "enum": ["apt", "rpm", "apk", "pip", "uv", "npm", "pnpm", "cargo"] }
            },
            "required": ["os", "arch"],
            "additionalProperties": false
          },
          "packages": {
            "type": "array",
            "minItems": 1,
            "maxItems": 200,
            "items": {
              "type": "object",
              "required": ["name"],
              "properties": {
                "name": { "type": "string" },
                "version": { "type": "string" },
                "arch": { "type": "string" }
              },
              "additionalProperties": false
            }
          },
          "manager": { "type": "string", "enum": ["apt", "rpm", "apk", "pip", "uv", "npm", "pnpm", "cargo"] },
          "offline": { "type": "boolean", "default": true },
          "include_dependencies": { "type": "boolean", "default": true },
          "service_tool": { "type": "string" }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "install_package",
      "description": "Install a prepared offline bundle after explicit approval-token confirmation.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id", "plan_id", "approval_token"],
        "properties": {
          "sandbox_id": { "type": "string" },
          "plan_id": { "type": "string" },
          "approval_token": { "type": "string", "description": "One-time token returned by download_package" },
          "verify_checksums": { "type": "boolean", "default": true },
          "cleanup_after_install": { "type": "boolean", "default": true },
          "timeout_seconds": { "type": "integer", "minimum": 60, "maximum": 1800, "default": 600 }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "resolve_dependencies",
      "description": "Dry-run dependency resolution for the detected distribution and package manager.",
      "parameters": {
        "type": "object",
        "required": ["packages"],
        "properties": {
          "sandbox_id": { "type": "string" },
          "target": { "type": "object", "description": "Explicit os/arch target" },
          "manager": { "type": "string", "enum": ["apt", "rpm", "apk", "pip", "uv", "npm", "pnpm", "cargo"] },
          "packages": { "type": "array", "minItems": 1, "maxItems": 200, "items": { "type": "object" } }
        },
        "additionalProperties": false
      }
    }
  },
  {
    "type": "function",
    "function": {
      "name": "get_package_status",
      "description": "Report whether a package is installed in a sandbox and optionally include plan status.",
      "parameters": {
        "type": "object",
        "required": ["sandbox_id", "package"],
        "properties": {
          "sandbox_id": { "type": "string" },
          "package": { "type": "string" },
          "manager": { "type": "string", "enum": ["apt", "rpm", "apk", "pip", "uv", "npm", "pnpm", "cargo"] },
          "plan_id": { "type": "string" }
        },
        "additionalProperties": false
      }
    }
  }
]
```

### Tool-to-endpoint map

| Tool | HTTP |
| --- | --- |
| `list_sandboxes` | `GET /api/v1/sandboxes` |
| `run_command` | `POST /api/v1/sandbox/{id}/run` |
| `write_sandbox_file` | `POST /api/v1/sandbox/{id}/fs/write` |
| `read_sandbox_file` | `POST /api/v1/sandbox/{id}/fs/read` |
| `get_sandbox_specs` | `GET /api/v1/sandbox/{id}/specs` |
| `get_sandbox_status` | `GET /api/v1/sandbox/{id}/status` |
| `resume_sandbox` | `POST /api/v1/sandbox/{id}/resume` |
| `hibernate_sandbox` | `POST /api/v1/sandbox/{id}/hibernate` |
| `orchestrate_parallel` | `POST /api/v1/orchestrate/parallel` |
| `upload_artifact` | `POST /api/v1/agent/upload` |
| `list_artifacts` | `GET /api/v1/agent/files` |
| `delete_artifact` | `DELETE /api/v1/agent/files/{token}` |
| `list_integrations` | `GET /api/v1/integrations` |
| `list_integration_tools` | `GET /api/v1/integrations/tools` |
| `colab_mcp_tool` | `POST /api/v1/integrations/colab/tools/{tool_name}` (or convenience routes) |
| `universal_api_call` | `POST /api/v1/integrations/universal-api/call` |
| `github_mcp_tool` | `POST /api/v1/integrations/github-mcp/tools/{tool_name}` or `/call` |
| `google_drive_mcp_tool` | `POST /api/v1/integrations/google-drive/tools/{tool_name}` or `/call` |
| `download_package` | `POST /api/v1/packages/download` |
| `install_package` | `POST /api/v1/packages/install` |
| `resolve_dependencies` | `POST /api/v1/packages/resolve-dependencies` |
| `get_package_status` | `POST /api/v1/packages/status` |

Each tool is also callable without a bearer token through its friendly JSON-RPC endpoint: Colab tools via `POST /Collab/MCP`, sandbox/orchestration tools via `POST /Sandbox/MCP`, package tools via `POST /Package/MCP`, GitHub tools via `POST /GitHub/MCP`, Drive tools via `POST /Drive/MCP`, and configured API tools via `POST /UniversalAPI/MCP`. All tools are additionally available through the all-in-one `POST /MCP` (alias `/UniversalMCP`). Every call is gated by its integration toggle (see §3.14).

---

## 7. Native MCP adapter

If your host only supports MCP stdio or streamable HTTP, wrap the REST calls in a thin adapter. The adapter should:

1. Read `SC_BASE` and `SC_TOKEN` from the environment.
2. Expose one MCP tool per row in the tool-to-endpoint map.
3. Translate tool arguments to JSON bodies and path parameters.
4. Return the JSON response as text content; preserve `isError: true` for HTTP errors.
5. Never expose the CodeSandbox API key or the control-plane token in tool output.

Minimal Python sketch using the official `mcp` package (install separately; it is not a runtime dependency of AgentMesh):

```python
import os
import httpx
from mcp.server.fastmcp import FastMCP

BASE = os.environ["SC_BASE"].rstrip("/")
TOKEN = os.environ["SC_TOKEN"]
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
mcp = FastMCP("agentmesh")

@mcp.tool()
async def list_sandboxes() -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{BASE}/api/v1/sandboxes", headers=HEADERS)
        r.raise_for_status()
        return r.json()

@mcp.tool()
async def run_command(sandbox_id: str, command: str, mode: str = "shell",
                      cwd: str | None = None, timeout_seconds: int = 120) -> dict:
    async with httpx.AsyncClient(timeout=timeout_seconds + 45) as client:
        r = await client.post(
            f"{BASE}/api/v1/sandbox/{sandbox_id}/run",
            headers=HEADERS,
            json={"command": command, "mode": mode, "cwd": cwd,
                  "timeout_seconds": timeout_seconds},
        )
        r.raise_for_status()
        return r.json()

if __name__ == "__main__":
    mcp.run()
```

Add the remaining tools by following the same pattern. Keep the adapter stateless; the control plane already tracks tasks and sessions.

---

## 8. Copy-paste agent prompt

The dashboard and `/agent-guide` expose a one-click **Copy agent prompt** button. The prompt below is the same contract. When a token is configured, the UI embeds it; treat the copied prompt as a secret.

```text
You are an AI engineering agent connected to AgentMesh, a unified MCP bridge platform.

BASE URL: {BASE_URL}
AUTH: Authorization: Bearer {CONTROL_API_TOKEN}

Rules:
1. Call GET {BASE_URL}/api/v1/sandboxes first. Use the returned `id` as `sandbox_id`; never guess.
2. Prefer a dedicated sandbox per job. Use absolute paths under /project/sandbox.
3. A non-zero exit code is still HTTP 200. Inspect exit_code, stdout, and stderr before claiming success.
4. Parallelize only independent tasks. Do not parallelize dependent steps.
5. For large generated files, upload to /api/v1/agent/upload and give the human the public download_url. Do not paste large base64.
6. Never expose CodeSandbox API keys. Use only the control-plane token.
7. Download links expire after the chosen retention (1 day, 1 week, 1 month, or never). Mention the expiry when handing over a link.
8. Package installs require explicit human approval. Show the `plan_id`, packages and checksum from `download_package`, then pass the one-time `approval_token` to `install_package`. Never auto-approve privileged installs.
9. For a simple JSON-RPC MCP client, use the public URLs below instead of the bearer-token API. They need no token: `POST {BASE_URL}/MCP` serves all tools, or use a dedicated path such as `{BASE_URL}/Collab/MCP`. Availability follows the website integration toggles; call `tools/list` first to see currently enabled tools.

Tools:
- GET  {BASE_URL}/api/v1/sandboxes
- POST {BASE_URL}/api/v1/sandbox/{sandbox_id}/run
- POST {BASE_URL}/api/v1/sandbox/{sandbox_id}/fs/write
- POST {BASE_URL}/api/v1/sandbox/{sandbox_id}/fs/read
- GET  {BASE_URL}/api/v1/sandbox/{sandbox_id}/specs
- GET  {BASE_URL}/api/v1/sandbox/{sandbox_id}/status
- POST {BASE_URL}/api/v1/sandbox/{sandbox_id}/resume
- POST {BASE_URL}/api/v1/sandbox/{sandbox_id}/hibernate
- POST {BASE_URL}/api/v1/orchestrate/parallel
- GET  {BASE_URL}/api/v1/integrations
- GET  {BASE_URL}/api/v1/integrations/tools
- POST {BASE_URL}/api/v1/integrations/colab/tools/{tool_name} (and convenience routes)
- POST {BASE_URL}/api/v1/integrations/universal-api/call
- POST {BASE_URL}/api/v1/integrations/github-mcp/tools/{tool_name} (or /call)
- POST {BASE_URL}/api/v1/integrations/google-drive/tools/{tool_name} (or /call)
- POST {BASE_URL}/api/v1/packages/resolve-dependencies
- POST {BASE_URL}/api/v1/packages/download
- POST {BASE_URL}/api/v1/packages/install
- POST {BASE_URL}/api/v1/packages/status
- GET/DELETE {BASE_URL}/api/v1/packages/plans/{plan_id}
- POST {BASE_URL}/api/v1/agent/upload
- GET  {BASE_URL}/api/v1/agent/files
- DELETE {BASE_URL}/api/v1/agent/files/{token}
- POST {BASE_URL}/MCP (all-in-one JSON-RPC; no token) — methods: initialize, tools/list, tools/call
- POST {BASE_URL}/Collab/MCP, /Sandbox/MCP, /Package/MCP, /GitHub/MCP, /Drive/MCP, /UniversalAPI/MCP (dedicated JSON-RPC; no token)

Errors: REST {"error":{"code":"...","message":"...","details":{}}}; JSON-RPC {"jsonrpc":"2.0","error":{"code":...,"message":"..."},"id":...}
Begin by discovering sandboxes/integrations, then use the smallest set of tools needed. Provider credentials for integrations are managed server-side by AgentMesh and never required in the client.
```

---

## 9. Operational notes

### Security

- `CONTROL_API_TOKEN` protects every agent endpoint. Set it in production. Dashboard-generated keys also work and can be expired or revoked per integration.
- The first `/signup` creates the single owner account; sign-up then closes. Password hashes use PBKDF2-HMAC-SHA256 with a random salt.
- `DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD` optionally protect the credential dashboard with legacy HTTP Basic. They are no longer required in production and no longer hold provider credentials.
- Google OAuth client secrets, Colab access/refresh tokens, GitHub tokens, and CodeSandbox API keys are encrypted with Fernet, derived from `SECRET_KEY`. Rotating `SECRET_KEY` invalidates saved secrets; re-enter them in the website.
- The Node bridge binds to `127.0.0.1` by default and requires `X-Bridge-Secret`.
- The public download token is a capability URL. Treat it like a password; anyone with the link can download the file until it expires.
- Put the service behind HTTPS. Set `PUBLIC_BASE_URL` and `COOKIE_SECURE=true`.

### Limits

| Limit | Default |
| --- | --- |
| Upload size | 2 GiB (`MAX_UPLOAD_BYTES`) |
| File retention | 1 day, 1 week, 1 month, or never (default 7 days via `FILE_TTL_DAYS`) |
| Cleanup interval | 1 hour (`CLEANUP_INTERVAL_SECONDS`) |
| Command timeout | 1800 s (`timeout_seconds`) |
| Read cap | 5,000,000 bytes |
| Parallel tasks | 100 per request |
| Parallel concurrency | 20 |
| Bridge command output | 4 MiB per stream |
| Bridge JSON body | 32 MiB |

### Health checks

- `GET /healthz` is public and returns `200` only when both SQLite and the bridge are reachable. It never includes secrets.
- `GET /api/v1/health` requires auth and returns bridge details.
- The dashboard polls `/dashboard/partials/system-status` every 20 seconds.

### Troubleshooting

| Symptom | Check |
| --- | --- |
| `bridge_unavailable` | Is `npm start` running in `bridge/`? Is `BRIDGE_URL` correct? |
| `bridge_unauthorized` | Do FastAPI and bridge share the same `BRIDGE_SHARED_SECRET`? |
| `codesandbox_auth_failed` | Re-enter the CodeSandbox API token in the dashboard. |
| `credential_error` | `SECRET_KEY` changed; re-enter the token. |
| `sandbox_suspended` | Call `POST .../resume`, then retry. |
| Upload `413` | Raise `MAX_UPLOAD_BYTES` or split the artifact. |
| Dashboard login loop | Sign in with the owner account created at `/signup`; if using legacy Basic, check `DASHBOARD_USERNAME`/`PASSWORD`. Behind HTTPS set `COOKIE_SECURE=true`. |
| MCP says integration unauthorized | Open **Connections**, add/activate a provider account, and confirm the integration master toggle is on in **Registry**. |
| MCP says tool disabled | Enable the tool in **Connections → MCP tool access**. |

---

## 10. OpenAPI

The live schema is at `GET /docs` (Swagger UI) and `GET /openapi.json`. The schema includes every agent endpoint, request model, response model, and error envelope. Use it to generate a typed client if your agent framework prefers one.
