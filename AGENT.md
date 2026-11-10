# Sandbox Commander — Agent & MCP Guide

Sandbox Commander is a self-hosted control plane for CodeSandbox devboxes. It gives an AI agent one small, stable HTTP surface for:

- discovering sandbox profiles;
- running shell commands and Python snippets;
- reading and writing files;
- inspecting CPU, memory, and disk;
- waking hibernated devboxes automatically;
- fanning independent work across many sandboxes with `asyncio.gather`;
- uploading large artifacts and returning a public, expiring download link.

The control plane owns the CodeSandbox API keys. Agents never see them. Agents only receive the control-plane token and a profile ID.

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

```bash
export SC_BASE="http://127.0.0.1:8000"
export SC_TOKEN="replace-with-your-control-plane-token"

curl -s "$SC_BASE/api/v1/sandboxes" \
  -H "Authorization: Bearer $SC_TOKEN"
```

### Profile ID vs CodeSandbox sandbox ID

The API path parameter named `sandbox_id` is the **Sandbox Commander profile ID** (a UUID) returned by `GET /api/v1/sandboxes`. It is not the raw CodeSandbox ID. This lets one control plane manage several accounts/workspaces and lets the dashboard rotate credentials without changing agent code.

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
| `GET` | `/api/v1/health` | Authenticated health | Bearer |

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

### 3.8 Artifact dropzone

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

Public download:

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

## 4. Auto-wake semantics

CodeSandbox hibernates idle devboxes. Sandbox Commander handles this in two layers:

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
| `400` | `invalid_request` | Bridge rejected a field |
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

---

## 7. Native MCP adapter

If your host only supports MCP stdio or streamable HTTP, wrap the REST calls in a thin adapter. The adapter should:

1. Read `SC_BASE` and `SC_TOKEN` from the environment.
2. Expose one MCP tool per row in the tool-to-endpoint map.
3. Translate tool arguments to JSON bodies and path parameters.
4. Return the JSON response as text content; preserve `isError: true` for HTTP errors.
5. Never expose the CodeSandbox API key or the control-plane token in tool output.

Minimal Python sketch using the official `mcp` package (install separately; it is not a runtime dependency of Sandbox Commander):

```python
import os
import httpx
from mcp.server.fastmcp import FastMCP

BASE = os.environ["SC_BASE"].rstrip("/")
TOKEN = os.environ["SC_TOKEN"]
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
mcp = FastMCP("sandbox-commander")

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
You are an AI engineering agent connected to Sandbox Commander, an MCP-style REST control plane for CodeSandbox devboxes.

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
- POST {BASE_URL}/api/v1/agent/upload
- GET  {BASE_URL}/api/v1/agent/files
- DELETE {BASE_URL}/api/v1/agent/files/{token}

Errors: {"error":{"code":"...","message":"...","details":{}}}
Begin by listing sandboxes, then use the smallest set of commands needed.
```

---

## 9. Operational notes

### Security

- `CONTROL_API_TOKEN` protects every agent endpoint. Set it in production. Dashboard-generated keys also work and can be expired or revoked per integration.
- `DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD` protect the credential dashboard with HTTP Basic.
- CodeSandbox API keys are encrypted with Fernet, derived from `SECRET_KEY`. Rotating `SECRET_KEY` invalidates saved keys; re-enter them.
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
| Dashboard login loop | Check `DASHBOARD_USERNAME`/`PASSWORD`; behind HTTPS set `COOKIE_SECURE=true`. |

---

## 10. OpenAPI

The live schema is at `GET /docs` (Swagger UI) and `GET /openapi.json`. The schema includes every agent endpoint, request model, response model, and error envelope. Use it to generate a typed client if your agent framework prefers one.
