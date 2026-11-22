"""Google Colab MCP integration helpers.

This module provides server-side access to Google's official Colab MCP API
(`https://colaboratory.googleapis.com/mcp`) using credentials stored in the
AgentMesh integration registry or the website-managed Google connection. No
provider credentials are exposed to MCP clients.
"""

from __future__ import annotations

import base64
import copy
import json
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import AppError
from app.models import Integration
from app.security import decrypt_secret, encrypt_secret
from app.services.accounts import resolve_active_token
from app.services.mcp_gateway import call_mcp_http, load_config, require_enabled

COLAB_MCP_URL = "https://colaboratory.googleapis.com/mcp"
DEFAULT_TIMEOUT = 60.0
FILE_TIMEOUT = 120.0

# Canonical tools currently exposed by the official Colab MCP endpoint.
CANONICAL_TOOLS = (
    "create_runtime",
    "list_runtimes",
    "get_runtime",
    "delete_runtime",
    "create_session",
    "list_sessions",
    "delete_session",
    "execute_code",
    "get_subscription",
    "list_runtime_specs",
)

# Legacy website/MCP aliases are kept so existing routes, permissions, toggles
# and saved agent configurations keep working. They map onto today's tools.
LEGACY_TOOLS = (
    "colab_start_runtime",
    "colab_list_runtimes",
    "colab_get_runtime",
    "colab_check_gpu",
    "colab_create_session",
    "colab_execute_code",
    "colab_get_execution",
    "colab_install_packages",
    "colab_upload_file",
    "colab_download_file",
    "colab_list_sessions",
    "colab_delete_session",
    "colab_stop_runtime",
    "colab_create_runtime",
    "colab_delete_runtime",
    "colab_get_subscription",
    "colab_list_runtime_specs",
)

TOOL_ALIASES = {
    "colab_start_runtime": "create_runtime",
    "colab_create_runtime": "create_runtime",
    "colab_list_runtimes": "list_runtimes",
    "colab_get_runtime": "get_runtime",
    "colab_check_gpu": "list_runtime_specs",
    "colab_create_session": "create_session",
    "colab_execute_code": "execute_code",
    "colab_get_execution": "execute_code",
    "colab_install_packages": "__install_packages__",
    "colab_upload_file": "__upload_file__",
    "colab_download_file": "__download_file__",
    "colab_list_sessions": "list_sessions",
    "colab_delete_session": "delete_session",
    "colab_stop_runtime": "delete_runtime",
    "colab_delete_runtime": "delete_runtime",
    "colab_get_subscription": "get_subscription",
    "colab_list_runtime_specs": "list_runtime_specs",
}

SUPPORTED_TOOLS = frozenset(CANONICAL_TOOLS) | frozenset(LEGACY_TOOLS)


class ColabNotConfigured(AppError):
    status_code = 409
    code = "colab_not_configured"


def require_colab_ready(integration: Integration | None) -> dict[str, Any]:
    integration = require_enabled(integration, "Google Colab")
    config = load_config(integration)
    token = ""
    for key in ("access_token", "bearer_token"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip()
            break
    if not token:
        raise ColabNotConfigured(
            "Google Colab integration is not authorized. Add a Google account in Connected accounts or configure server-side credentials in MCP Connections.",
            details={"required_config": ["access_token or bearer_token"]},
        )
    return config


async def effective_colab_integration(
    db: AsyncSession, integration: Integration
) -> Integration:
    """Use the active website-managed Google connection when one exists.

    The legacy integration registry keeps working, but a connected Google
    account from /connections takes precedence and is refreshed when needed.
    """

    token, connection = await resolve_active_token(db, "colab")
    if not token or connection is None:
        return integration
    merged = load_config(integration)
    try:
        credential = json.loads(decrypt_secret(connection.credential_encrypted or ""))
    except Exception:
        credential = {}
    if isinstance(credential, dict):
        merged.update(credential)
    for key in ("access_token", "bearer_token", "token", "api_key"):
        merged.pop(key, None)
    merged["access_token"] = token
    effective = copy.copy(integration)
    effective.config_encrypted = encrypt_secret(json.dumps(merged, ensure_ascii=False))
    return effective


async def call_colab_mcp(
    integration: Integration,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Call a Colab MCP tool via the official MCP HTTP endpoint."""

    require_colab_ready(integration)
    return await call_mcp_http(
        integration,
        tool_name,
        arguments,
        default_endpoint=COLAB_MCP_URL,
        timeout=timeout,
    )


def _tool_payload(response: dict[str, Any]) -> dict[str, Any]:
    result = response.get("result", {}) if isinstance(response, dict) else {}
    if not isinstance(result, dict):
        return {}
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content")
    if isinstance(content, list) and content:
        item = content[0]
        if isinstance(item, dict) and item.get("type") == "text":
            try:
                parsed = json.loads(str(item.get("text") or ""))
            except ValueError:
                return {"text": str(item.get("text") or "")}
            return parsed if isinstance(parsed, dict) else {"text": str(parsed)}
    return result


def _runtime_name(arguments: dict[str, Any]) -> str:
    value = (
        arguments.get("name")
        or arguments.get("runtime")
        or arguments.get("runtime_name")
        or arguments.get("parent")
        or ""
    )
    name = str(value).strip()
    if not name:
        raise AppError("A runtime name is required.", status_code=400, code="colab_runtime_required")
    if "/" in name:
        name = name.rsplit("/", 1)[-1]
    return f"runtimes/{name}"


def _remote_path(arguments: dict[str, Any]) -> str:
    value = arguments.get("path") or arguments.get("file_path") or arguments.get("remote_path") or ""
    path = str(value).strip().replace("\\", "/").lstrip("/")
    if not path or path.startswith("..") or ".." in path.split("/"):
        raise AppError("A safe runtime file path is required.", status_code=400, code="colab_file_path_invalid")
    if not path.startswith("content/"):
        path = f"content/{path}"
    return path


async def _runtime_connection(integration: Integration, arguments: dict[str, Any]) -> tuple[str, str]:
    response = await call_colab_mcp(
        integration, "get_runtime", {"name": _runtime_name(arguments)}, timeout=DEFAULT_TIMEOUT
    )
    payload = _tool_payload(response)
    info = payload.get("connectionInfo")
    if not isinstance(info, dict):
        raise AppError("The runtime did not return connection information.", status_code=502, code="colab_connection_missing")
    url = str(info.get("url") or "").strip().rstrip("/")
    token = str(info.get("token") or "").strip()
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.lower().endswith(".colab.dev")
        or not token
    ):
        raise AppError("The runtime connection URL is not trusted.", status_code=502, code="colab_connection_unsafe")
    return url, token


async def _upload_file(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    path = _remote_path(arguments)
    base_url, proxy_token = await _runtime_connection(integration, arguments)
    content = arguments.get("content")
    if content is None and "content_base64" in arguments:
        content = arguments["content_base64"]
        file_format = "base64"
    else:
        file_format = str(arguments.get("format") or "text")
    if content is None:
        raise AppError("Upload content is required.", status_code=400, code="colab_upload_content_required")
    async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=False) as client:
        response = await client.put(
            f"{base_url}/api/contents/{path}",
            headers={"X-Colab-Runtime-Proxy-Token": proxy_token},
            json={"type": "file", "format": file_format, "content": content},
        )
    if response.status_code >= 400:
        raise AppError(
            f"Colab upload failed with HTTP {response.status_code}.",
            status_code=502,
            code="colab_upload_failed",
        )
    return {"ok": True, "path": f"/{path}", "status_code": response.status_code, "bytes_written": len(str(content))}


async def _download_file(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    path = _remote_path(arguments)
    base_url, proxy_token = await _runtime_connection(integration, arguments)
    encoding = str(arguments.get("encoding") or "text").lower()
    async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=False) as client:
        response = await client.get(
            f"{base_url}/files/{path}",
            headers={"X-Colab-Runtime-Proxy-Token": proxy_token},
        )
    if response.status_code >= 400:
        raise AppError(
            f"Colab download failed with HTTP {response.status_code}.",
            status_code=502,
            code="colab_download_failed",
        )
    if encoding == "base64":
        content: Any = base64.b64encode(response.content).decode("ascii")
    else:
        content = response.content.decode("utf-8", errors="replace")
    return {
        "ok": True,
        "path": f"/{path}",
        "encoding": encoding,
        "status_code": response.status_code,
        "bytes": len(response.content),
        "content": content,
    }


async def _install_packages(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    packages = arguments.get("packages") or arguments.get("package") or []
    if isinstance(packages, str):
        packages = [item.strip() for item in packages.split() if item.strip()]
    if not isinstance(packages, list) or not packages:
        raise AppError("Packages to install are required.", status_code=400, code="colab_packages_required")
    call_args = {
        key: value
        for key, value in arguments.items()
        if key in {"runtime", "session", "executionId"}
    }
    call_args["code"] = (
        "import subprocess, sys\n"
        f"packages = {json.dumps([str(p) for p in packages])}\n"
        'subprocess.check_call([sys.executable, "-m", "pip", "install", *packages])\n'
        "print('INSTALLED', ', '.join(packages))\n"
    )
    return await call_colab_mcp(integration, "execute_code", call_args, timeout=FILE_TIMEOUT)


async def call_colab_tool(
    integration: Integration, tool_name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Dispatch a website/agent tool name to the official Colab MCP tool.

    Legacy aliases and file transport are handled here so every old route and
    permission name remains valid while the actual calls use current tools.
    """

    if tool_name not in SUPPORTED_TOOLS:
        raise AppError(f"Unknown Colab tool: {tool_name}", status_code=404, code="colab_tool_unknown")
    args = dict(arguments or {})
    canonical = TOOL_ALIASES.get(tool_name, tool_name)
    if canonical == "__upload_file__":
        return await _upload_file(integration, args)
    if canonical == "__download_file__":
        return await _download_file(integration, args)
    if canonical == "__install_packages__":
        return await _install_packages(integration, args)
    if canonical == "create_session":
        # The live endpoint rejects a caller-supplied sessionId.
        args.pop("sessionId", None)
        args.pop("session_id", None)
    return await call_colab_mcp(integration, canonical, args)
