"""Integration registry and tool catalog for AgentMesh.

This module provides a modular registry for MCP/integration backends. It keeps
provider credentials encrypted at rest and exposes tool metadata for discovery.
Actual downstream execution is implemented per-integration; integrations that
require external credentials remain configurable but report unavailable until
authorized through the website.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Integration, utcnow
from app.project_context import get_project_id
from app.security import decrypt_secret, encrypt_secret
from app.services.github_catalog import github_catalog_tools
from app.services.google_drive import DRIVE_MCP_URL, DRIVE_REST_URL, drive_catalog_tools

# Built-in integration catalog. Keys are stable identifiers.
BUILTIN_INTEGRATIONS: list[dict[str, Any]] = [
    {
        "key": "codesandbox_compute",
        "name": "Sandbox (Colab-backed)",
        "type": "compute",
        "description": "Legacy sandbox_* tools backed by Google Colab runtimes/sessions (CodeSandbox bridge retired). Enable to use the /Sandbox/MCP endpoint.",
        "endpoint": "/api/v1/sandboxes",
        "tools": [
            {"name": "sandbox_list", "description": "List Colab runtimes (legacy sandbox aliases)."},
            {"name": "sandbox_run", "description": "Run shell or Python commands in a Colab session."},
            {"name": "sandbox_fs_read", "description": "Read a file from a Colab session."},
            {"name": "sandbox_fs_write", "description": "Write a file to a Colab session."},
            {"name": "sandbox_specs", "description": "List Colab runtime specs."},
            {"name": "sandbox_status", "description": "Check Colab runtime/session status."},
            {"name": "sandbox_resume", "description": "Ensure a Colab runtime/session exists."},
            {"name": "sandbox_hibernate", "description": "Delete a Colab session or stop a runtime."},
            {"name": "orchestrate_parallel", "description": "Run independent tasks in parallel Colab sessions."},
        ],
    },
    {
        "key": "colab_gpu",
        "name": "Google Colab GPU MCP",
        "type": "compute",
        "description": "Server-side bridge to Google\'s official Colab MCP API for managed notebook runtimes and Python/GPU execution.",
        "endpoint": "https://colaboratory.googleapis.com/mcp",
        "tools": [
            {"name": "colab_start_runtime", "description": "Start a Colab runtime."},
            {"name": "colab_list_runtimes", "description": "List available runtimes."},
            {"name": "colab_get_runtime", "description": "Retrieve runtime information."},
            {"name": "colab_check_gpu", "description": "Inspect GPU availability and specifications."},
            {"name": "colab_create_session", "description": "Create a Python execution session."},
            {"name": "colab_execute_code", "description": "Execute Python code."},
            {"name": "colab_get_execution", "description": "Retrieve execution status and results."},
            {"name": "colab_install_packages", "description": "Install Python packages in a runtime."},
            {"name": "colab_upload_file", "description": "Upload a small text or base64 file to a runtime (inline content)."},
            {"name": "colab_upload_file_from_agent_file", "description": "Upload an AgentMesh dropzone file into a runtime (safer for larger files)."},
            {"name": "colab_download_file", "description": "Download a runtime file; large files are saved to AgentMesh dropzone and returned as a link."},
            {"name": "colab_list_sessions", "description": "List active sessions."},
            {"name": "colab_delete_session", "description": "Delete a session."},
            {"name": "colab_stop_runtime", "description": "Stop a runtime."},
            {"name": "colab_get_subscription", "description": "Check the connected account's Colab subscription tier."},
            {"name": "colab_run_parallel", "description": "Run multiple independent code tasks in parallel across Colab runtimes/sessions."},
            {"name": "colab_execute_script", "description": "Resolve a script from inline code, an AgentMesh file or a URL and execute it on a runtime."},
            {"name": "colab_download_file_to_dropzone", "description": "Download a runtime file and force it into AgentMesh dropzone, returning a download URL."},
            {"name": "colab_upload_file_from_url", "description": "Download a file from a URL and upload it to a runtime path; large files go through AgentMesh dropzone."},
            {"name": "colab_list_files", "description": "List files in a Colab session directory (compact names/sizes only)."},
            {"name": "colab_file_info", "description": "File size + SHA-256 computed inside Colab (bytes never leave the runtime)."},
            {"name": "colab_read_range", "description": "Read a bounded byte range of a file (max 1 MB/call); page with offset/next_offset."},
            {"name": "colab_write_chunk", "description": "Write one chunk (append/overwrite/at-offset) inside Colab without moving whole files through the client."},
            {"name": "colab_manage_file", "description": "Copy, move, delete or mkdir inside a Colab session."},
            {"name": "colab_grep_files", "description": "Search file contents inside Colab; returns capped match previews only."},
            {"name": "colab_zip_files", "description": "Zip files/directories inside Colab; returns size + SHA-256 only."},
            {"name": "colab_unzip_file", "description": "Extract a zip inside Colab; returns entry names only."},
            {"name": "colab_system_info", "description": "Python/CPU/disk/memory/package info from inside Colab."},
            {"name": "colab_run_file", "description": "Execute an existing file in a Colab session without sending its contents."},
            {"name": "colab_upload_file_to_dropzone", "description": "Upload a Colab file straight to dropzone storage via direct PUT (any size; compact result)."},
            {"name": "colab_fetch_url_to_dropzone", "description": "Download a URL inside Colab and PUT it straight to dropzone storage (any size; compact result)."},
            {"name": "artifact_upload_init", "description": "Create a presigned direct upload URL (Tigris/S3). Upload bytes from Colab via HTTP PUT to upload.url (no Gemini curl, no backend proxy), then call artifact_upload_complete."},
            {"name": "artifact_upload_complete", "description": "Finalize a direct artifact upload and return compact artifact reference (token/download_url/sha256/size)."},
            {"name": "artifact_get_download_url", "description": "Get a direct presigned download URL for an artifact so Colab can download via HTTP GET (no backend proxy)."},
            {"name": "artifact_multipart_create", "description": "Start a multipart direct upload for very large files; returns presigned part URLs."},
            {"name": "artifact_multipart_complete", "description": "Assemble a multipart upload from part ETags collected by Colab."},
            {"name": "artifact_multipart_abort", "description": "Abort a multipart upload and delete its pending record."},
        ],
    },
    {
        "key": "universal_api",
        "name": "Universal API Bridge",
        "type": "api",
        "description": "Connect external HTTP APIs through AgentMesh with server-side credentials, reusable tools, and permission controls.",
        "endpoint": "/api/v1/integrations/universal-api",
        "tools": [
            {"name": "api_call", "description": "Execute a configured API request through AgentMesh."},
            {"name": "api_list_endpoints", "description": "List configured API endpoints/tools."},
            {"name": "api_health_check", "description": "Check connectivity for a configured API integration."},
        ],
    },
    {
        "key": "github_mcp",
        "name": "GitHub MCP",
        "type": "developer",
        "description": "GitHub repository, release, package and development controls through the official MCP service and server-side REST calls.",
        "endpoint": "https://api.githubcopilot.com/mcp/",
        "tools": github_catalog_tools(),
    },
    {
        "key": "package_downloader",
        "name": "Universal Package Downloader",
        "type": "package",
        "description": "Resolve, download and install OS and language packages in offline sandboxes through checksum-verified bundles. Deprecated since the CodeSandbox bridge retirement — use colab_install_packages.",
        "endpoint": "/api/v1/packages",
        "tools": [
            {"name": "download_package", "description": "Download packages/dependencies into a verified offline bundle."},
            {"name": "install_package", "description": "Install a prepared bundle with explicit approval."},
            {"name": "resolve_dependencies", "description": "Dry-run dependency resolution for the target distribution."},
            {"name": "get_package_status", "description": "Report installed package state and plan status."},
        ],
    },
    {
        "key": "google_drive",
        "name": "Google Drive MCP",
        "type": "productivity",
        "description": "Search, read, create, copy and delete files in Google Drive through Drive API v3 using this project's connected Google account.",
        "endpoint": DRIVE_REST_URL,
        "tools": drive_catalog_tools(),
    },
    {
        "key": "gmail",
        "name": "Gmail (Roadmap)",
        "type": "productivity",
        "description": "Planned modular integration for Gmail workflows.",
        "endpoint": "",
        "tools": [],
    },
    {
        "key": "cloudflare",
        "name": "Cloudflare (Roadmap)",
        "type": "infrastructure",
        "description": "Planned modular integration for Cloudflare services and automation.",
        "endpoint": "",
        "tools": [],
    },
]

# Give every catalog entry a stable group for the website's tool list.
for _integration_item in BUILTIN_INTEGRATIONS:
    for _tool_item in _integration_item.get("tools", []):
        if isinstance(_tool_item, dict):
            _tool_item.setdefault("toolset", _integration_item["key"])


def _builtin_by_key() -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in BUILTIN_INTEGRATIONS}


def integration_tools(record: Integration) -> list[dict[str, Any]]:
    builtin = _builtin_by_key().get(record.key, {})
    tools = builtin.get("tools")
    if isinstance(tools, list):
        return tools
    try:
        cfg = json.loads(record.permissions_json or "{}")
        extra = cfg.get("tools")
        if isinstance(extra, list):
            return extra
    except Exception:
        pass
    return []


def dump_config(record: Integration) -> dict[str, Any]:
    if not record.config_encrypted:
        return {}
    try:
        return json.loads(decrypt_secret(record.config_encrypted))
    except Exception:
        return {"_error": "unreadable"}


MASK_PLACEHOLDER = "***configured***"
_SENSITIVE_QUERY_KEYS = {
    "token",
    "access_token",
    "api_key",
    "key",
    "secret",
    "signature",
    "sig",
    "auth",
    "password",
    "code",
}


def redact_url(value: str) -> str:
    """Redact secret-looking query parameters from a URL before display."""

    try:
        from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

        parts = urlsplit(value)
        if not parts.scheme or not parts.netloc or not parts.query:
            return value
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        safe = [
            (key, MASK_PLACEHOLDER if key.lower() in _SENSITIVE_QUERY_KEYS else item)
            for key, item in pairs
        ]
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, urlencode(safe), parts.fragment)
        )
    except Exception:
        return value


def mask_config(config: dict[str, Any]) -> dict[str, Any]:
    masked: dict[str, Any] = {}
    for k, v in (config or {}).items():
        if k.startswith("_"):
            continue
        if _is_secret_field(k):
            masked[k] = MASK_PLACEHOLDER if v else ""
        elif isinstance(v, dict):
            masked[k] = mask_config(v)
        elif isinstance(v, list):
            masked[k] = [mask_config(item) if isinstance(item, dict) else item for item in v]
        elif isinstance(v, str) and v.lower().startswith(("http://", "https://")):
            masked[k] = redact_url(v)
        elif isinstance(v, str) and v.lower().startswith("bearer "):
            masked[k] = MASK_PLACEHOLDER
        else:
            masked[k] = v
    return masked


def _is_secret_field(key: str) -> bool:
    lk = key.lower()
    return any(
        s in lk
        for s in (
            "key",
            "token",
            "secret",
            "password",
            "passwd",
            "pwd",
            "credential",
            "refresh",
            "authorization",
            "auth",
            "cookie",
            "signature",
            "bearer",
        )
    )


def _merge_config_preserving_masks(new: Any, existing: Any, key_name: str | None = None) -> Any:
    """Merge submitted config into existing config.

    - Empty string/None removes a value.
    - A masked placeholder for a secret field preserves the existing secret.
    - Dicts are merged recursively.
    """

    if isinstance(new, dict):
        existing_dict = existing if isinstance(existing, dict) else {}
        merged: dict[str, Any] = {}
        # Start from existing so omitted keys can be preserved when user posts partial? 
        # But form posts full JSON; easier to merge new over existing for nested updates.
        merged.update(existing_dict)
        for k, v in new.items():
            if v == "" or v is None:
                merged.pop(k, None)
                continue
            prev = existing_dict.get(k)
            merged_val = _merge_config_preserving_masks(v, prev, k)
            if merged_val is None and v is not None:
                merged.pop(k, None)
            else:
                merged[k] = merged_val
        return merged

    if key_name and _is_secret_field(key_name) and new == MASK_PLACEHOLDER:
        return existing
    return new


async def ensure_builtin_integrations(db: AsyncSession) -> None:
    project_id = get_project_id(db)
    existing = {
        row.key: row
        for row in (
            await db.scalars(
                select(Integration).where(Integration.project_id == project_id)
            )
        ).all()
    }
    changed = False
    for item in BUILTIN_INTEGRATIONS:
        if item["key"] in existing:
            # Keep existing credentials, toggles and custom tools, but add any
            # newly supported built-in tools so old deployments gain them.
            record = existing[item["key"]]
            try:
                permissions = json.loads(record.permissions_json or "{}")
            except ValueError:
                permissions = {}
            if not isinstance(permissions, dict):
                permissions = {}
            tools = permissions.get("tools")
            if not isinstance(tools, list):
                tools = []
            known = {
                str(tool.get("name"))
                for tool in tools
                if isinstance(tool, dict) and tool.get("name")
            }
            missing = [
                dict(tool)
                for tool in item.get("tools", [])
                if tool.get("name") not in known
            ]
            if missing:
                permissions["tools"] = [*tools, *missing]
                record.permissions_json = json.dumps(permissions, ensure_ascii=False)
                changed = True
            # Upgrade old Drive placeholders and deprecated MCP endpoints in
            # place so existing deployments show the REST-backed endpoint.
            # Credentials and toggles are never touched here.
            if item["key"] == "google_drive" and (
                not record.endpoint
                or "Roadmap" in (record.name or "")
                or record.endpoint == DRIVE_MCP_URL
            ):
                record.name = item["name"]
                record.description = item["description"]
                record.endpoint = item.get("endpoint") or ""
                changed = True
            continue
        rec = Integration(
            project_id=project_id,
            key=item["key"],
            name=item["name"],
            type=item["type"],
            description=item["description"],
            endpoint=item.get("endpoint") or "",
            enabled=1 if item["key"] in {"codesandbox_compute", "package_downloader"} else 0,
            status="active"
            if item["key"] in {"codesandbox_compute", "package_downloader"}
            else "disconnected",
            permissions_json=json.dumps({"tools": item.get("tools", [])}, ensure_ascii=False),
            health_json=json.dumps({"state": "unknown"}, ensure_ascii=False),
        )
        db.add(rec)
        changed = True
    if changed:
        await db.commit()


async def list_integrations(db: AsyncSession) -> list[Integration]:
    await ensure_builtin_integrations(db)
    project_id = get_project_id(db)
    return list(
        (
            await db.scalars(
                select(Integration)
                .where(Integration.project_id == project_id)
                .order_by(Integration.name)
            )
        ).all()
    )


async def get_integration(db: AsyncSession, key: str) -> Integration | None:
    await ensure_builtin_integrations(db)
    project_id = get_project_id(db)
    return await db.scalar(
        select(Integration).where(
            Integration.project_id == project_id, Integration.key == key
        )
    )


def integration_public(record: Integration) -> dict[str, Any]:
    config = dump_config(record)
    return {
        "key": record.key,
        "name": record.name,
        "type": record.type,
        "description": record.description,
        "endpoint": record.endpoint,
        "enabled": bool(record.enabled),
        "status": record.status,
        "tools": integration_tools(record),
        "config": mask_config(config),
        "configured": bool(config and "_error" not in config),
        "health": safe_json(record.health_json),
        "permissions": safe_json(record.permissions_json),
        "last_error": record.last_error,
        "last_checked_at": record.last_checked_at.isoformat() if record.last_checked_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def safe_json(value: str | None) -> Any:
    if not value:
        return {}
    try:
        return json.loads(value)
    except Exception:
        return {}


async def set_integration_enabled(db: AsyncSession, key: str, enabled: bool) -> Integration | None:
    rec = await get_integration(db, key)
    if rec is None:
        return None
    rec.enabled = 1 if enabled else 0
    if not enabled:
        rec.status = "disabled"
    elif rec.key == "codesandbox_compute":
        rec.status = "active"
    elif rec.status == "disabled":
        rec.status = "configured" if rec.config_encrypted else "disconnected"
    rec.updated_at = utcnow()
    await db.commit()
    await db.refresh(rec)
    return rec


async def update_integration_config(db: AsyncSession, key: str, config: dict[str, Any]) -> Integration | None:
    rec = await get_integration(db, key)
    if rec is None:
        return None
    # Merge with existing, dropping empty strings so users can keep secrets.
    existing = dump_config(rec)
    if "_error" in existing:
        existing = {}
    merged = _merge_config_preserving_masks(config, existing)
    if not isinstance(merged, dict):
        merged = {}
    rec.config_encrypted = encrypt_secret(json.dumps(merged, ensure_ascii=False)) if merged else None
    if rec.enabled and rec.key != "codesandbox_compute":
        rec.status = "configured" if merged else "disconnected"
    rec.last_error = None
    rec.updated_at = utcnow()
    rec.last_checked_at = utcnow()
    rec.health_json = json.dumps({"state": "configured" if merged else "unconfigured", "checked_at": utcnow().isoformat()}, ensure_ascii=False)
    await db.commit()
    await db.refresh(rec)
    return rec


async def record_integration_result(
    db: AsyncSession,
    key: str,
    *,
    ok: bool,
    message: str | None = None,
    details: dict[str, Any] | None = None,
) -> Integration | None:
    rec = await get_integration(db, key)
    if rec is None:
        return None
    rec.last_checked_at = utcnow()
    rec.updated_at = utcnow()
    if ok:
        rec.last_error = None
        if rec.enabled and rec.status in {"disconnected", "error", "configured"}:
            rec.status = "active" if rec.key == "codesandbox_compute" else "configured"
        rec.health_json = json.dumps({"state": "ok", "checked_at": utcnow().isoformat(), **(details or {})}, ensure_ascii=False)
    else:
        rec.last_error = (message or "Integration check failed")[:2000]
        if rec.enabled:
            rec.status = "error"
        rec.health_json = json.dumps({"state": "error", "checked_at": utcnow().isoformat(), "message": rec.last_error, **(details or {})}, ensure_ascii=False)
    await db.commit()
    await db.refresh(rec)
    return rec


async def test_integration(db: AsyncSession, key: str) -> Integration | None:
    """Best-effort configuration/connectivity check with safe defaults."""
    rec = await get_integration(db, key)
    if rec is None:
        return None
    if not rec.enabled:
        return await record_integration_result(db, key, ok=False, message="Integration is disabled.", details={"test": "skipped"})

    if key == "codesandbox_compute":
        # Actual connectivity depends on bridge/profiles; registry entry is considered active when enabled.
        return await record_integration_result(db, key, ok=True, message=None, details={"test": "registry"})

    config = dump_config(rec)
    if key == "universal_api":
        base_url = str(config.get("base_url") or "").strip()
        if not base_url:
            return await record_integration_result(db, key, ok=False, message="Universal API not configured: base_url is required.", details={"test": "config"})
        # Perform a safe optional health call only if explicitly configured.
        health_path = str(config.get("health_path") or "").strip()
        if health_path or (isinstance(config.get("endpoints"), dict) and "health" in config.get("endpoints", {})):
            try:
                from app.services.mcp_gateway import call_configured_api
                await call_configured_api(
                    rec,
                    endpoint_name="health" if not health_path else None,
                    method="GET",
                    path=health_path or None,
                    allow_server_path=bool(health_path),
                )
                return await record_integration_result(db, key, ok=True, details={"test": "health_call"})
            except Exception as exc:
                return await record_integration_result(db, key, ok=False, message=str(exc), details={"test": "health_call"})
        return await record_integration_result(db, key, ok=True, details={"test": "config"})

    if key == "colab_gpu":
        token = str(config.get("access_token") or config.get("bearer_token") or "").strip()
        if not token:
            return await record_integration_result(db, key, ok=False, message="Colab not authorized: configure access_token/bearer_token in server-side integration settings.", details={"test": "config"})
        # Avoid speculative tool calls that may create runtimes/cost; report configured readiness.
        return await record_integration_result(db, key, ok=True, details={"test": "config", "note": "Credentials configured. Runtime/GPU availability depends on Colab account, quota, and capacity."})

    if key == "github_mcp":
        token = str(config.get("access_token") or config.get("token") or config.get("bearer_token") or "").strip()
        if not token:
            return await record_integration_result(db, key, ok=False, message="GitHub MCP not authorized: configure access_token/token in server-side integration settings.", details={"test": "config"})
        return await record_integration_result(db, key, ok=True, details={"test": "config"})

    if key == "google_drive":
        # The active website Google connection is the preferred credential.
        from app.services.accounts import has_active_connection

        if await has_active_connection(db, key):
            return await record_integration_result(db, key, ok=True, details={"test": "connection", "note": "Uses the project's active Google account. Drive MCP requires the drive.readonly and drive.file scopes."})
        token = str(config.get("access_token") or config.get("bearer_token") or "").strip()
        if not token:
            return await record_integration_result(db, key, ok=False, message="Google Drive not authorized: connect a Google account in Connected accounts or configure access_token/bearer_token in server-side integration settings.", details={"test": "config"})
        return await record_integration_result(db, key, ok=True, details={"test": "config"})

    # Roadmap/other integrations: basic presence check.
    if rec.config_encrypted:
        return await record_integration_result(db, key, ok=True, details={"test": "config"})
    return await record_integration_result(db, key, ok=False, message="Integration is not configured.", details={"test": "config"})
