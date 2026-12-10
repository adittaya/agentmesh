"""Google Colab MCP integration helpers.

This module provides server-side access to Google's official Colab MCP API
(`https://colaboratory.googleapis.com/mcp`) using credentials stored in the
AgentMesh integration registry or the website-managed Google connection. No
provider credentials are exposed to MCP clients.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.exceptions import AppError
from app.models import AgentFile, Integration
from app.security import decrypt_secret, encrypt_secret
from app.services.accounts import resolve_active_token
from app.services.files import (
    build_download_url,
    create_presigned_upload,
    make_stored_name,
    make_token,
    resolve_file_expiry,
    safe_content_type,
    safe_original_name,
)
from app.services.mcp_gateway import call_mcp_http, load_config, require_enabled

COLAB_MCP_URL = "https://colaboratory.googleapis.com/mcp"
DEFAULT_TIMEOUT = 60.0
FILE_TIMEOUT = 120.0
MAX_INLINE_FILE_BYTES = 5 * 1024 * 1024  # inline MCP responses above this are unsafe/slow
CHUNK_BYTES = 1024 * 1024
DEFAULT_MAX_PARALLEL = 4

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
    "colab_upload_file_from_agent_file",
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
    "colab_upload_file_from_agent_file": "__upload_file_from_agent_file__",
    "colab_download_file": "__download_file__",
    "colab_list_sessions": "list_sessions",
    "colab_delete_session": "delete_session",
    "colab_stop_runtime": "delete_runtime",
    "colab_delete_runtime": "delete_runtime",
    "colab_get_subscription": "get_subscription",
    "colab_list_runtime_specs": "list_runtime_specs",
    # Advanced tools dispatch to server-side handlers.
    "colab_run_parallel": "__run_parallel__",
    "colab_execute_script": "__execute_script__",
    "colab_download_file_to_dropzone": "__download_file__",
    "colab_upload_file_from_url": "__upload_file_from_url__",
    # Advanced server-side file management for clients with small payload
    # limits (e.g. Gemini): everything runs inside Colab and only compact
    # JSON (metadata, ranges, hashes, match previews) crosses the MCP boundary.
    "colab_list_files": "__list_files__",
    "colab_file_info": "__file_info__",
    "colab_read_range": "__read_range__",
    "colab_write_chunk": "__write_chunk__",
    "colab_manage_file": "__manage_file__",
    "colab_grep_files": "__grep_files__",
    "colab_zip_files": "__zip_files__",
    "colab_unzip_file": "__unzip_file__",
    "colab_system_info": "__system_info__",
    "colab_run_file": "__run_file__",
    "colab_upload_file_to_dropzone": "__upload_to_dropzone__",
    "colab_fetch_url_to_dropzone": "__fetch_url_to_dropzone__",
}

# Advanced server-side tools that extend the upstream Colab MCP toolset for
# long-running tasks, long scripts, high-volume downloads and parallel runs.
ADVANCED_TOOLS = (
    "colab_run_parallel",
    "colab_execute_script",
    "colab_download_file_to_dropzone",
    "colab_upload_file_from_url",
    "colab_list_files",
    "colab_file_info",
    "colab_read_range",
    "colab_write_chunk",
    "colab_manage_file",
    "colab_grep_files",
    "colab_zip_files",
    "colab_unzip_file",
    "colab_system_info",
    "colab_run_file",
    "colab_upload_file_to_dropzone",
    "colab_fetch_url_to_dropzone",
)

SUPPORTED_TOOLS = frozenset(CANONICAL_TOOLS) | frozenset(LEGACY_TOOLS) | frozenset(ADVANCED_TOOLS)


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
    attempts = 3 if tool_name == "execute_code" else 1
    for attempt in range(attempts):
        try:
            return await call_mcp_http(
                integration,
                tool_name,
                arguments,
                default_endpoint=COLAB_MCP_URL,
                timeout=timeout,
            )
        except AppError as exc:
            # Colab free quota rejects bursts with 429 (Execute Code requests
            # per minute), and the upstream also returns transient 400s under
            # load. The call was rejected before execution, so a backoff
            # retry is safe for execute_code.
            if getattr(exc, "code", "") != "upstream_request_failed" or attempt == attempts - 1:
                raise
            await asyncio.sleep(3 if attempt == 0 else 10)
    raise AssertionError("unreachable")  # pragma: no cover


def _artifact_ref(token: str, download_url: str, filename: str, size_bytes: int, sha256: str = "", expires_at: str = "") -> dict[str, Any]:
    return {
        "token": token,
        "artifact_id": token,
        "download_url": download_url,
        "filename": filename,
        "size_bytes": size_bytes,
        "sha256": sha256,
        "expires_at": expires_at,
    }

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
        or arguments.get("session")
        or ""
    )
    name = str(value).strip()
    if not name:
        raise AppError("A runtime name is required.", status_code=400, code="colab_runtime_required")
    parts = [part for part in name.split("/") if part]
    if "runtimes" in parts:
        index = parts.index("runtimes")
        if index + 1 < len(parts):
            return f"runtimes/{parts[index + 1]}"
    return f"runtimes/{parts[-1]}" if parts else name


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


def _safe_runtime_filename(path: str) -> str:
    name = path.rsplit("/", 1)[-1].strip() or "colab-download.bin"
    return "".join(ch for ch in name if ch.isprintable() and ch not in {'"', "\\", "/"})[:200] or "colab-download.bin"


def _content_type_for_name(name: str) -> str:
    lowered = name.lower()
    if lowered.endswith((".txt", ".log", ".md", ".py", ".json", ".csv", ".yaml", ".yml", ".toml", ".xml", ".html", ".js", ".ts")):
        return "text/plain; charset=utf-8"
    if lowered.endswith((".png",)):
        return "image/png"
    if lowered.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lowered.endswith((".pdf",)):
        return "application/pdf"
    if lowered.endswith((".zip",)):
        return "application/zip"
    return "application/octet-stream"


async def _runtime_request(
    integration: Integration,
    arguments: dict[str, Any],
    method: str,
    path_suffix: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> httpx.Response:
    base_url, proxy_token = await _runtime_connection(integration, arguments)
    async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=False) as client:
        request = getattr(client, "request", None)
        if request is not None:
            response = await request(
                method,
                f"{base_url}{path_suffix}",
                headers={"X-Colab-Runtime-Proxy-Token": proxy_token},
                json=json_body,
            )
        else:
            fn = getattr(client, method.lower())
            kwargs = {"headers": {"X-Colab-Runtime-Proxy-Token": proxy_token}}
            if json_body is not None:
                kwargs["json"] = json_body
            response = await fn(f"{base_url}{path_suffix}", **kwargs)
    return response


async def _upload_file(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    path = _remote_path(arguments)
    content = arguments.get("content")
    if content is None and "content_base64" in arguments:
        content = arguments["content_base64"]
        file_format = "base64"
    else:
        file_format = str(arguments.get("format") or "text")
    if content is None:
        raise AppError("Upload content is required.", status_code=400, code="colab_upload_content_required")
    payload = str(content)
    if len(payload.encode("utf-8", errors="ignore")) > MAX_INLINE_FILE_BYTES:
        raise AppError(
            "Inline upload content is too large for MCP tool calls. Use colab_upload_file_from_agent_file or colab_upload_file_from_url for larger files.",
            status_code=413,
            code="colab_upload_too_large",
            details={"max_inline_bytes": MAX_INLINE_FILE_BYTES},
        )
    response = await _runtime_request(
        integration,
        arguments,
        "PUT",
        f"/api/contents/{path}",
        json_body={"type": "file", "format": file_format, "content": content},
    )
    if response.status_code >= 400:
        raise AppError(
            f"Colab upload failed with HTTP {response.status_code}.",
            status_code=502,
            code="colab_upload_failed",
        )
    return {"ok": True, "path": f"/{path}", "status_code": response.status_code, "bytes_written": len(payload)}


async def _download_file(
    integration: Integration,
    arguments: dict[str, Any],
    *,
    db: Any | None = None,
    request_base_url: str | None = None,
) -> dict[str, Any]:
    path = _remote_path(arguments)
    base_url, proxy_token = await _runtime_connection(integration, arguments)
    encoding = str(arguments.get("encoding") or "text").lower()
    # Default to dropzone when DB context exists: returns compact artifact ref
    # (download_url/token) instead of large inline MCP payloads.
    save_to_dropzone = bool(arguments.get("save_to_dropzone")) or db is not None
    expires_in = str(arguments.get("expires_in") or "7d")

    temp_path = None
    size = 0
    sha256 = None
    content_bytes = bytearray()
    fd, name = tempfile.mkstemp(prefix="colab-download-", suffix=".bin")
    os.close(fd)
    temp_path = Path(name)
    hasher = hashlib.sha256()
    async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=False) as client:
        stream_ctx = getattr(client, "stream", None)
        try:
            if stream_ctx is not None:
                async with stream_ctx(
                    "GET",
                    f"{base_url}/files/{path}",
                    headers={"X-Colab-Runtime-Proxy-Token": proxy_token},
                ) as response:
                    if response.status_code >= 400:
                        body = await response.aread()
                        raise AppError(
                            f"Colab download failed with HTTP {response.status_code}.",
                            status_code=502,
                            code="colab_download_failed",
                            details={"body_preview": body[:300].decode("utf-8", errors="replace")},
                        )
                    with temp_path.open("wb") as handle:
                        async for chunk in response.aiter_bytes(CHUNK_BYTES):
                            if not chunk:
                                continue
                            size += len(chunk)
                            hasher.update(chunk)
                            handle.write(chunk)
                            if not save_to_dropzone and size <= MAX_INLINE_FILE_BYTES:
                                content_bytes.extend(chunk)
            else:
                response = await client.get(
                    f"{base_url}/files/{path}",
                    headers={"X-Colab-Runtime-Proxy-Token": proxy_token},
                )
                if response.status_code >= 400:
                    body = getattr(response, "content", b"")
                    raise AppError(
                        f"Colab download failed with HTTP {response.status_code}.",
                        status_code=502,
                        code="colab_download_failed",
                        details={"body_preview": bytes(body)[:300].decode("utf-8", errors="replace")},
                    )
                body = getattr(response, "content", b"") or b""
                size = len(body)
                hasher.update(body)
                temp_path.write_bytes(body)
                if not save_to_dropzone and size <= MAX_INLINE_FILE_BYTES:
                    content_bytes.extend(body)
            sha256 = hasher.hexdigest()
        except Exception:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise

    too_large_for_inline = size > MAX_INLINE_FILE_BYTES
    if save_to_dropzone or too_large_for_inline:
        if db is None:
            if temp_path:
                temp_path.unlink(missing_ok=True)
            raise AppError(
                "Downloaded file is too large for an inline MCP response. Retry with save_to_dropzone=true.",
                status_code=413,
                code="colab_download_too_large",
                details={"bytes": size, "max_inline_bytes": MAX_INLINE_FILE_BYTES},
            )
        try:
            result = await _save_downloaded_file(
                db,
                temp_path,
                path,
                request_base_url=request_base_url or "",
                expires_in=expires_in,
            )
        except Exception:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
        # Compact preview for Gemini/MCP (no large payloads)
        preview = None
        if content_bytes:
            try:
                preview = bytes(content_bytes[:2048]).decode("utf-8", errors="replace")
            except Exception:
                preview = None
        result["artifact"] = {
            "artifact_id": result.get("token"),
            "token": result.get("token"),
            "download_url": result.get("download_url"),
            "filename": result.get("stored_as"),
            "size_bytes": result.get("bytes"),
            "sha256": result.get("sha256"),
            "expires_at": result.get("expires_at"),
        }
        if preview:
            result["preview"] = preview
            result["preview_truncated"] = size > len(content_bytes[:2048])
        return result

    if temp_path and temp_path.exists():
        temp_path.unlink(missing_ok=True)
    if encoding == "base64":
        content: Any = base64.b64encode(bytes(content_bytes)).decode("ascii")
    else:
        content = bytes(content_bytes).decode("utf-8", errors="replace")
    return {
        "ok": True,
        "path": f"/{path}",
        "encoding": encoding,
        "status_code": 200,
        "bytes": size,
        "sha256": sha256,
        "content": content,
    }


async def _load_agent_file(db: Any, token: str) -> Any:
    """Load an AgentMesh dropzone file record for the current project."""

    from sqlalchemy import select

    from app.models import AgentFile, as_utc, utcnow
    from app.project_context import get_project_id

    record = await db.scalar(
        select(AgentFile).where(
            AgentFile.token == token,
            AgentFile.project_id == get_project_id(db),
        )
    )
    if record is None:
        raise AppError("Agent file not found for this project.", status_code=404, code="agent_file_not_found")
    if as_utc(record.expires_at) <= utcnow():
        raise AppError("Agent file has expired.", status_code=410, code="agent_file_expired")
    return record


async def _load_agent_file_bytes(db: Any, token: str) -> bytes:
    """Agent-file bytes via DB record, falling back to the public edge URL.

    Edge-created artifacts (worker presign) exist only in D1/Tigris, so a DB
    miss falls back to fetching through the public download endpoint.
    """

    try:
        record = await _load_agent_file(db, token)
    except AppError as exc:
        if getattr(exc, "code", "") != "agent_file_not_found":
            raise
        base = (settings.public_base_url or "").rstrip("/")
        if not base:
            raise
        async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=True) as client:
            response = await client.get(f"{base}/api/v1/agent/download/{token}")
        if response.status_code >= 400:
            raise AppError(
                "Agent file not found for this project.",
                status_code=404,
                code="agent_file_not_found",
            ) from None
        return response.content
    return await _read_agent_file_bytes(record)


async def _read_agent_file_bytes(record: Any) -> bytes:
    """Read stored agent file bytes from local storage or Supabase."""

    from app.services.files import create_download_url, storage_path

    if settings.supabase_storage_enabled:
        signed = await create_download_url(record.stored_name)
        async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=True) as client:
            response = await client.get(signed)
        if response.status_code >= 400:
            raise AppError("Could not fetch stored agent file.", status_code=502, code="agent_file_fetch_failed")
        return response.content
    file_path = storage_path(record.stored_name)
    return file_path.read_bytes()


async def _store_temp_file(
    db: Any,
    source_path: Path,
    original_name: str,
    content_type: str,
    *,
    expires_in: str = "7d",
    request_base_url: str = "",
) -> dict[str, Any]:
    """Store an existing local temp file in AgentMesh dropzone."""

    from app.models import AgentFile
    from app.project_context import get_project_id
    from app.services.execution import iso_utc as _iso_utc
    from app.services.files import (
        build_download_url,
        make_stored_name,
        make_token,
        resolve_file_expiry,
        store_file_path,
    )
    from app.services.files import (
        expires_in_days as _expires_in_days,
    )

    token = make_token()
    stored_name = make_stored_name(original_name, token)
    try:
        expires_at = resolve_file_expiry(expires_in, default_days=settings.file_ttl_days)
    except ValueError as exc:
        raise AppError(str(exc), status_code=400, code="invalid_expiry") from exc
    stored_size, stored_sha = await store_file_path(
        source_path, stored_name, content_type, max_bytes=None
    )
    record = AgentFile(
        project_id=get_project_id(db),
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=content_type,
        size_bytes=stored_size,
        sha256=stored_sha,
        expires_at=expires_at,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return {
        "token": token,
        "stored_name": stored_name,
        "size_bytes": stored_size,
        "sha256": stored_sha,
        "download_url": build_download_url(request_base_url, token),
        "expires_at": _iso_utc(record.expires_at) or "",
        "expires_in_days": _expires_in_days(record.expires_at),
    }


async def _save_downloaded_file(
    db: Any,
    temp_path: Path,
    path: str,
    *,
    request_base_url: str = "",
    expires_in: str = "7d",
) -> dict[str, Any]:
    """Store a downloaded runtime file in dropzone and build the response."""

    from app.services.files import safe_content_type

    original_name = _safe_runtime_filename(path)
    content_type = safe_content_type(_content_type_for_name(original_name))
    stored = await _store_temp_file(
        db,
        temp_path,
        original_name,
        content_type,
        expires_in=expires_in,
        request_base_url=request_base_url,
    )
    return {
        "ok": True,
        "path": f"/{path}",
        "encoding": "dropzone",
        "status_code": 200,
        "bytes": stored["size_bytes"],
        "sha256": stored["sha256"],
        "token": stored["token"],
        "download_url": stored["download_url"],
        "expires_at": stored["expires_at"],
        "expires_in_days": stored["expires_in_days"],
        "stored_as": original_name,
        "notice": "File was saved to AgentMesh dropzone to avoid MCP/JSON size limits.",
    }


async def _upload_file_from_agent_file(
    integration: Integration,
    arguments: dict[str, Any],
    *,
    db: Any | None = None,
) -> dict[str, Any]:
    if db is None:
        raise AppError("Database context is required for agent-file uploads.", status_code=500, code="colab_context_missing")
    token = str(arguments.get("file_token") or arguments.get("token") or "").strip()
    if not token:
        raise AppError("file_token is required.", status_code=400, code="colab_file_token_required")
    try:
        record = await _load_agent_file(db, token)
    except AppError as exc:
        if getattr(exc, "code", "") != "agent_file_not_found":
            raise
        record = None
    path = _remote_path(arguments)
    if record is None:
        # Edge-created artifacts live in D1/Tigris, not this DB: fetch straight
        # from the public edge download URL inside Colab (no backend bytes,
        # no inline size cap).
        base = (settings.public_base_url or "").rstrip("/")
        if not base:
            raise AppError(
                "Agent file not found for this project.",
                status_code=404,
                code="agent_file_not_found",
            ) from None
        dest = _normalize_colab_path(str(arguments.get("path") or "content/download.bin"))
        download_url = f"{base}/api/v1/agent/download/{token}"
        body = (
            "import hashlib, json, os, urllib.request\n"
            f"_dest = {dest!r}\n"
            f"_url = {download_url!r}\n"
            "os.makedirs(os.path.dirname(_dest) or '/content', exist_ok=True)\n"
            "_h = hashlib.sha256(); _size = 0\n"
            "_req0 = urllib.request.Request(_url, headers={'User-Agent': 'AgentMesh-Colab/1.0'})\n"
            "with urllib.request.urlopen(_req0, timeout=120) as _r, open(_dest, 'wb') as _f:\n"
            "    while True:\n"
            "        _c = _r.read(1024 * 1024)\n"
            "        if not _c: break\n"
            "        _f.write(_c); _h.update(_c); _size += len(_c)\n"
            "_out = {'sha256': _h.hexdigest(), 'size': _size, 'path': _dest}\n"
            "print('AGENTMESH_RESULT=' + json.dumps(_out))\n"
        )
        meta = await _exec_snippet(integration, arguments, body, timeout=900.0)
        return {
            "ok": True,
            "path": dest,
            "bytes_uploaded": int(meta.get("size") or 0),
            "sha256": meta.get("sha256"),
            "source_file_token": token,
            "via": "edge-download",
        }
    max_bytes = int(arguments.get("max_bytes") or MAX_INLINE_FILE_BYTES)
    data = await _read_agent_file_bytes(record)
    if len(data) > max_bytes:
        raise AppError(
            "Stored file is too large for single-request Colab upload. Use a smaller file or a Drive/URL relay workflow.",
            status_code=413,
            code="colab_upload_too_large",
            details={"bytes": len(data), "max_bytes": max_bytes},
        )
    payload = base64.b64encode(data).decode("ascii")
    response = await _runtime_request(
        integration,
        arguments,
        "PUT",
        f"/api/contents/{path}",
        json_body={"type": "file", "format": "base64", "content": payload},
    )
    if response.status_code >= 400:
        raise AppError(
            f"Colab upload failed with HTTP {response.status_code}.",
            status_code=502,
            code="colab_upload_failed",
        )
    return {
        "ok": True,
        "path": f"/{path}",
        "status_code": response.status_code,
        "bytes_uploaded": len(data),
        "source_file_token": token,
        "source_filename": record.original_name,
    }


async def _upload_file_from_url(
    integration: Integration,
    arguments: dict[str, Any],
    *,
    db: Any | None = None,
    request_base_url: str | None = None,
) -> dict[str, Any]:
    """Download a file from a URL and upload it to a runtime path."""

    url = str(arguments.get("url") or "").strip()
    if not url:
        raise AppError("url is required.", status_code=400, code="colab_url_required")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise AppError("A safe http(s) URL is required.", status_code=400, code="colab_url_invalid")
    path = _remote_path(arguments)
    fd, name = tempfile.mkstemp(prefix="colab-url-", suffix=".bin")
    os.close(fd)
    temp_path = Path(name)
    try:
        async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=True) as client:
            response = await client.get(url)
            if response.status_code >= 400:
                raise AppError(
                    f"Could not download the URL (HTTP {response.status_code}).",
                    status_code=502,
                    code="colab_url_fetch_failed",
                )
            with temp_path.open("wb") as handle:
                async for chunk in response.aiter_bytes(CHUNK_BYTES):
                    if chunk:
                        handle.write(chunk)
        size = temp_path.stat().st_size
        if size > MAX_INLINE_FILE_BYTES:
            if db is None:
                raise AppError(
                    "Downloaded file is too large for a single upload request. "
                    "Database context is required to store it in AgentMesh dropzone first.",
                    status_code=500,
                    code="colab_context_missing",
                )
            from app.services.files import safe_content_type

            original_name = _safe_runtime_filename(path)
            stored = await _store_temp_file(
                db,
                temp_path,
                original_name,
                safe_content_type(_content_type_for_name(original_name)),
                request_base_url=request_base_url or "",
            )
            result = await _upload_file_from_agent_file(
                integration,
                {**arguments, "file_token": stored["token"]},
                db=db,
            )
            result["source_url"] = url
            result["source_file_token"] = stored["token"]
            result["source_filename"] = original_name
            result["stored_as"] = original_name
            return result
        data = temp_path.read_bytes()
        payload = base64.b64encode(data).decode("ascii")
        response = await _runtime_request(
            integration,
            arguments,
            "PUT",
            f"/api/contents/{path}",
            json_body={"type": "file", "format": "base64", "content": payload},
        )
        if response.status_code >= 400:
            raise AppError(
                f"Colab upload failed with HTTP {response.status_code}.",
                status_code=502,
                code="colab_upload_failed",
            )
        return {
            "ok": True,
            "path": f"/{path}",
            "status_code": response.status_code,
            "bytes_uploaded": len(data),
            "source_url": url,
            "inline": True,
        }
    finally:
        temp_path.unlink(missing_ok=True)


def _task_target_and_call_args(
    task: dict[str, Any],
    default_target: Any,
) -> tuple[Any, dict[str, Any]]:
    """Resolve the execution target for one parallel task."""

    target = task.get("session") or task.get("runtime") or task.get("target") or default_target
    call_args: dict[str, Any] = {}
    if target is not None:
        if task.get("session"):
            call_args["session"] = target
        elif task.get("runtime"):
            call_args["runtime"] = target
        else:
            key = "session" if str(target).startswith("runtimes/") and "/sessions/" in str(target) else "runtime"
            call_args[key] = target
    return target, call_args


async def _run_parallel(
    integration: Integration,
    arguments: dict[str, Any],
    *,
    db: Any | None = None,
) -> dict[str, Any]:
    """Run multiple independent code tasks concurrently."""

    tasks = arguments.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise AppError("tasks must be a non-empty list.", status_code=400, code="colab_parallel_tasks_required")
    default_target = arguments.get("runtime") or arguments.get("session") or arguments.get("target")
    max_concurrency = int(arguments.get("max_concurrency") or DEFAULT_MAX_PARALLEL)
    if max_concurrency < 1:
        raise AppError("max_concurrency must be at least 1.", status_code=400, code="colab_parallel_invalid_concurrency")
    default_timeout = arguments.get("timeout")
    if default_timeout is not None and not isinstance(default_timeout, (int, float)):
        raise AppError("timeout must be a number of seconds.", status_code=400, code="colab_task_timeout_invalid")

    # Validate every task before running anything.
    for index, task in enumerate(tasks):
        if not isinstance(task, dict):
            raise AppError(f"Task {index + 1} must be an object.", status_code=400, code="colab_parallel_task_invalid")
        name = str(task.get("name") or f"Task {index + 1}")
        has_code = isinstance(task.get("code"), str) or isinstance(task.get("script"), str)
        has_token = bool(str(task.get("file_token") or "").strip())
        if not has_code and not has_token:
            raise AppError(f"Task {name} needs 'code' or 'file_token'.", status_code=400, code="colab_task_source_required")
        timeout = task.get("timeout") if isinstance(task.get("timeout"), (int, float)) else default_timeout
        if timeout is not None and timeout <= 0:
            raise AppError(f"Task {name} has an invalid timeout.", status_code=400, code="colab_task_timeout_invalid")

    semaphore = asyncio.Semaphore(max_concurrency)

    async def run_one(index: int, task: dict[str, Any]) -> dict[str, Any]:
        name = str(task.get("name") or f"Task {index + 1}")
        started = time.perf_counter()
        timeout = task.get("timeout") if isinstance(task.get("timeout"), (int, float)) else default_timeout
        try:
            if isinstance(task.get("code"), str):
                code: str = task["code"]
            elif isinstance(task.get("script"), str):
                code = task["script"]
            else:
                token = str(task.get("file_token") or "").strip()
                if db is None:
                    raise AppError("Database context is required for file_token tasks.", status_code=500, code="colab_context_missing")
                record = await _load_agent_file(db, token)
                data = await _read_agent_file_bytes(record)
                try:
                    code = data.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise AppError("Task source must be text.", status_code=400, code="colab_task_source_not_text") from exc
            _, call_args = _task_target_and_call_args(task, default_target)

            async def execute() -> dict[str, Any]:
                for attempt in range(2):
                    try:
                        response = await call_colab_mcp(
                            integration, "execute_code", {"code": code, **call_args}
                        )
                        break
                    except AppError as exc:
                        if getattr(exc, "code", "") != "upstream_request_failed" or attempt == 1:
                            raise
                        await asyncio.sleep(2)
                if isinstance(response, dict):
                    return _tool_payload(response)
                return {"result": response}

            if timeout is not None:
                async with semaphore:
                    result = await asyncio.wait_for(execute(), timeout=float(timeout))
            else:
                async with semaphore:
                    result = await execute()
            return {
                "name": name,
                "index": index,
                "status": "success",
                "result": result,
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }
        except (asyncio.TimeoutError, TimeoutError):
            return {
                "name": name,
                "index": index,
                "status": "timeout",
                "error": f"Timed out after {timeout}s.",
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }
        except Exception as exc:
            return {
                "name": name,
                "index": index,
                "status": "error",
                "error": str(exc) or type(exc).__name__,
                "duration_ms": int((time.perf_counter() - started) * 1000),
            }

    results = await asyncio.gather(*(run_one(index, task) for index, task in enumerate(tasks)))
    return {"ok": True, "count": len(results), "results": list(results), "max_concurrency": max_concurrency}


async def _fetch_url_text(url: str) -> str:
    """Fetch a URL and return its text content."""

    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise AppError("A safe http(s) URL is required.", status_code=400, code="colab_url_invalid")
    async with httpx.AsyncClient(timeout=FILE_TIMEOUT, follow_redirects=True) as client:
        response = await client.get(url)
        if response.status_code >= 400:
            raise AppError(
                f"Could not download the URL (HTTP {response.status_code}).",
                status_code=502,
                code="colab_url_fetch_failed",
            )
        return response.text


async def _execute_script(
    integration: Integration,
    arguments: dict[str, Any],
    *,
    db: Any | None = None,
) -> dict[str, Any]:
    """Resolve a script source (inline, agent file or URL) and run it."""

    code = arguments.get("code") if isinstance(arguments.get("code"), str) else None
    script = arguments.get("script") if isinstance(arguments.get("script"), str) else None
    file_token = str(arguments.get("file_token") or "").strip()
    url = str(arguments.get("url") or "").strip()
    if code is None and script is None and not file_token and not url:
        raise AppError("Provide 'code', 'script', 'file_token' or 'url'.", status_code=400, code="colab_script_source_required")
    source: str
    source_kind: str
    if code is not None:
        source, source_kind = code, "code"
    elif script is not None:
        source, source_kind = script, "script"
    elif file_token:
        if db is None:
            raise AppError("Database context is required for file_token sources.", status_code=500, code="colab_context_missing")
        data = await _load_agent_file_bytes(db, file_token)
        try:
            source = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AppError("Script source must be text.", status_code=400, code="colab_script_not_text") from exc
        source_kind = "file_token"
    else:
        source = await _fetch_url_text(url)
        source_kind = "url"

    path_value = arguments.get("path") or arguments.get("file_path") or arguments.get("remote_path")
    remote_path = _remote_path(arguments) if path_value else None
    if remote_path is not None:
        response = await _runtime_request(
            integration,
            arguments,
            "PUT",
            f"/api/contents/{remote_path}",
            json_body={"type": "file", "format": "text", "content": source},
        )
        if response.status_code >= 400:
            raise AppError(
                f"Colab upload failed with HTTP {response.status_code}.",
                status_code=502,
                code="colab_upload_failed",
            )

    target = arguments.get("session") or arguments.get("runtime") or arguments.get("target") or arguments.get("name")
    call_args: dict[str, Any] = {"code": source}
    if target is not None:
        if arguments.get("session"):
            call_args["session"] = target
        elif arguments.get("runtime"):
            call_args["runtime"] = target
        else:
            key = "session" if str(target).startswith("runtimes/") and "/sessions/" in str(target) else "runtime"
            call_args[key] = target

    response = await call_colab_mcp(integration, "execute_code", call_args)
    payload = _tool_payload(response) if isinstance(response, dict) else {}
    result: dict[str, Any] = {
        "ok": True,
        "source": source_kind,
        "bytes": len(source.encode("utf-8")),
        "execution": payload,
    }
    if remote_path is not None:
        result["path"] = f"/{remote_path}"
    return result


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


# ── Advanced server-side file tools (compact payloads for small-limit clients) ──
# Everything runs inside the Colab session; only compact JSON (metadata,
# ranges, hashes, previews) crosses the MCP boundary, so clients with ~10 MB
# tool-payload caps can manage arbitrarily large files.

_FS_SNIPPET_HEADER = (
    "import base64, hashlib, json, os, re, shutil, zipfile\n"
    "def _p(p):\n"
    "    p = str(p or '')\n"
    "    if p.startswith('~/'):\n"
    "        p = p[2:]\n"
    "    if p == 'content':\n"
    "        p = ''\n"
    "    elif p.startswith('content/'):\n"
    "        p = p[len('content/'):]\n"
    "    base = '/content'\n"
    "    full = os.path.normpath(os.path.join(base, p.lstrip('/')))\n"
    "    if full != base and not full.startswith(base + '/'):\n"
    "        raise ValueError('path escapes /content')\n"
    "    return full\n"
)

_MAX_RANGE_BYTES = 1_000_000
_MAX_CHUNK_BYTES = 4 * 1024 * 1024


def _snippet(body: str) -> str:
    # The result footer (file write + tiny path marker) is appended by
    # _exec_snippet, which fetches the payload over the files API so large
    # results are not constrained by streamed-stdout truncation.
    return _FS_SNIPPET_HEADER + body


def _normalize_colab_path(value: str) -> str:
    p = str(value or "").strip()
    if p.startswith("~/"):
        p = p[2:]
    if p in {"", "content"}:
        return "/content"
    if p.startswith("content/"):
        return "/" + p
    if p.startswith("/"):
        return p
    return "/content/" + p


def _extract_json_object(text: str, start: int) -> dict[str, Any] | None:
    """Extract the first complete JSON object at/after ``start`` (brace-balanced)."""

    begin = text.find("{", start)
    if begin == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(begin, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(text[begin : index + 1])
                except ValueError:
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None


def _parse_marker(stdout: str) -> dict[str, Any] | None:
    # The marker JSON may appear several times (progress chunks + a possibly
    # truncated final stdout copy); try occurrences from last to first.
    marker = "AGENTMESH_RESULT="
    index = stdout.rfind(marker)
    while index != -1:
        parsed = _extract_json_object(stdout, index + len(marker))
        if parsed is not None:
            return parsed
        index = stdout.rfind(marker, 0, index)
    return None


def _stream_objects(text: str) -> list[Any]:
    """Split a concatenated JSON stream (progress notifications + result)."""

    decoder = json.JSONDecoder()
    objects: list[Any] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index] not in "{[":
            index += 1
        if index >= len(text):
            break
        try:
            obj, end = decoder.raw_decode(text, index)
        except ValueError:
            index += 1
            continue
        objects.append(obj)
        index = end
    return objects


def _stdout_of(response: Any) -> str:
    payload = _tool_payload(response) if isinstance(response, dict) else {}
    if isinstance(payload, dict):
        if isinstance(payload.get("stdout"), str) and payload["stdout"]:
            return payload["stdout"]
        raw = payload.get("raw")
        if isinstance(raw, str) and raw.strip():
            # execute_code streams progress notifications (which may carry
            # the printed output, chunked across messages for large prints)
            # followed by the final result object. Reassemble in order.
            parts: list[str] = []
            for obj in _stream_objects(raw):
                if not isinstance(obj, dict):
                    continue
                inner = _tool_payload(obj)
                if isinstance(inner, dict) and isinstance(inner.get("stdout"), str) and inner["stdout"]:
                    parts.append(inner["stdout"])
                    continue
                params = obj.get("params")
                message = params.get("message") if isinstance(params, dict) else None
                if isinstance(message, str) and message:
                    parts.append(message)
            return "".join(parts)
    return ""


async def _fetch_result_file(
    integration: Integration,
    arguments: dict[str, Any],
    response: Any,
    path: str,
) -> dict[str, Any] | None:
    """Fetch a snippet result JSON file from inside the Colab runtime."""

    fetch_args = dict(arguments)
    if not any(
        fetch_args.get(key)
        for key in ("name", "runtime", "runtime_name", "parent", "session")
    ):
        payload = _tool_payload(response) if isinstance(response, dict) else {}
        session = payload.get("session") if isinstance(payload, dict) else None
        if isinstance(session, str) and session:
            fetch_args["name"] = session
    resp = await _runtime_request(
        integration, fetch_args, "GET", f"/files/{path.lstrip('/')}"
    )
    if resp.status_code >= 400:
        return None
    try:
        parsed = json.loads(resp.content.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def _exec_snippet(
    integration: Integration,
    arguments: dict[str, Any],
    code: str,
    *,
    timeout: float = FILE_TIMEOUT,
) -> dict[str, Any]:
    """Execute a snippet in Colab and return its AGENTMESH_RESULT payload."""

    call_args: dict[str, Any] = {
        key: value
        for key, value in arguments.items()
        if key in {"runtime", "session", "executionId"}
    }
    if "session" not in call_args and "runtime" not in call_args:
        target = (
            arguments.get("session")
            or arguments.get("runtime")
            or arguments.get("target")
            or arguments.get("name")
        )
        if target:
            call_args["session" if "/sessions/" in str(target) else "runtime"] = target
    result_path = f"/content/.agentmesh-result-{uuid.uuid4().hex}.json"
    wrapped_code = (
        code
        + f"\nwith open({result_path!r}, 'w') as _rf:\n"
        + "    json.dump(_out, _rf)\n"
        + f"print('AGENTMESH_RESULT=' + json.dumps({{'path': {result_path!r}}}))\n"
    )
    call_args["code"] = wrapped_code
    response: Any = None
    for attempt in range(2):
        try:
            response = await call_colab_mcp(
                integration, "execute_code", call_args, timeout=timeout
            )
            break
        except AppError as exc:
            # Transient upstream 400s on execute_code are common under load;
            # one retry with backoff makes snippet tools much more reliable.
            if getattr(exc, "code", "") != "upstream_request_failed" or attempt == 1:
                raise
            await asyncio.sleep(2)
    stdout = _stdout_of(response)
    parsed = _parse_marker(stdout)
    result: dict[str, Any] | None = None
    if (
        isinstance(parsed, dict)
        and isinstance(parsed.get("path"), str)
        and parsed["path"].startswith("/content/.agentmesh-result-")
    ):
        try:
            result = await _fetch_result_file(integration, arguments, response, parsed["path"])
        except Exception:
            result = None
    if result is None:
        result = parsed
    if result is None:
        payload = _tool_payload(response) if isinstance(response, dict) else {}
        raise AppError(
            "Colab execution did not return a result marker.",
            status_code=502,
            code="colab_exec_marker_missing",
            details={
                "stdout_preview": stdout[:500],
                "payload_preview": str(payload)[:800],
            },
        )
    if result.get("error"):
        raise AppError(
            str(result["error"])[:500], status_code=400, code="colab_tool_error"
        )
    return result


async def _list_files(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    path = str(arguments.get("path") or "content")
    body = (
        f"_path = _p({path!r})\n"
        "if os.path.isfile(_path):\n"
        "    _out = {'path': _path, 'entries': [{'name': os.path.basename(_path), "
        "'size': os.path.getsize(_path), 'type': 'file'}], 'total': 1, 'truncated': False}\n"
        "elif os.path.isdir(_path):\n"
        "    _ents = []\n"
        "    for _e in sorted(os.scandir(_path), key=lambda e: e.name):\n"
        "        _ents.append({'name': _e.name, "
        "'size': (_e.stat().st_size if not _e.is_dir() else None), "
        "'type': 'dir' if _e.is_dir() else 'file'})\n"
        "    _out = {'path': _path, 'entries': _ents[:200], 'total': len(_ents), "
        "'truncated': len(_ents) > 200}\n"
        "else:\n"
        "    _out = {'path': _path, 'entries': [], 'total': 0, 'truncated': False, 'exists': False}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _file_info(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    path = str(arguments.get("path") or "")
    if not path.strip():
        raise AppError("path is required.", status_code=400, code="colab_file_path_required")
    body = (
        f"_path = _p({path!r})\n"
        "if not os.path.exists(_path):\n"
        "    _out = {'path': _path, 'exists': False}\n"
        "elif os.path.isdir(_path):\n"
        "    _out = {'path': _path, 'exists': True, 'is_dir': True, 'size': None}\n"
        "else:\n"
        "    _h = hashlib.sha256(); _size = 0\n"
        "    with open(_path, 'rb') as _f:\n"
        "        for _chunk in iter(lambda: _f.read(1024 * 1024), b''):\n"
        "            _h.update(_chunk); _size += len(_chunk)\n"
        "    _out = {'path': _path, 'exists': True, 'is_dir': False, 'size': _size, "
        "'sha256': _h.hexdigest()}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _read_range(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    path = str(arguments.get("path") or "")
    if not path.strip():
        raise AppError("path is required.", status_code=400, code="colab_file_path_required")
    try:
        offset = int(arguments.get("offset") or 0)
        max_bytes = int(arguments.get("max_bytes") or 262_144)
    except (TypeError, ValueError):
        raise AppError(
            "offset and max_bytes must be integers.", status_code=400, code="colab_range_invalid"
        ) from None
    if offset < 0:
        raise AppError("offset must be >= 0.", status_code=400, code="colab_range_invalid")
    if max_bytes < 1 or max_bytes > _MAX_RANGE_BYTES:
        raise AppError(
            f"max_bytes must be between 1 and {_MAX_RANGE_BYTES}.",
            status_code=400,
            code="colab_range_too_large",
        )
    encoding = str(arguments.get("encoding") or "text").lower()
    if encoding not in {"text", "base64"}:
        raise AppError(
            "encoding must be 'text' or 'base64'.", status_code=400, code="colab_range_encoding"
        )
    body = (
        f"_path = _p({path!r})\n"
        f"_offset = {offset!r}\n"
        f"_max = {max_bytes!r}\n"
        f"_enc = {encoding!r}\n"
        "_size = os.path.getsize(_path)\n"
        "with open(_path, 'rb') as _f:\n"
        "    _f.seek(_offset)\n"
        "    _data = _f.read(_max)\n"
        "_content = _data.decode('utf-8', 'replace') if _enc == 'text' "
        "else base64.b64encode(_data).decode('ascii')\n"
        "_out = {'path': _path, 'size': _size, 'offset': _offset, "
        "'next_offset': _offset + len(_data), 'truncated': _offset + len(_data) < _size, "
        "'encoding': _enc, 'content': _content, "
        "'range_sha256': hashlib.sha256(_data).hexdigest()}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _write_chunk(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    path = str(arguments.get("path") or "")
    if not path.strip():
        raise AppError("path is required.", status_code=400, code="colab_file_path_required")
    mode = str(arguments.get("mode") or "append").lower()
    if mode not in {"append", "overwrite", "offset"}:
        raise AppError(
            "mode must be 'append', 'overwrite' or 'offset'.",
            status_code=400,
            code="colab_chunk_mode_invalid",
        )
    content = arguments.get("content")
    content_b64 = arguments.get("content_base64")
    if content is None and content_b64 is None:
        raise AppError(
            "Provide 'content' or 'content_base64'.", status_code=400, code="colab_chunk_required"
        )
    if content is not None and content_b64 is not None:
        raise AppError(
            "Provide only one of 'content' and 'content_base64'.",
            status_code=400,
            code="colab_chunk_ambiguous",
        )
    if content_b64 is not None:
        approx = max(0, len(str(content_b64)) * 3 // 4)
        if approx > _MAX_CHUNK_BYTES:
            raise AppError(
                "Chunk too large for one MCP call; use colab_fetch_url_to_dropzone "
                "or the artifact tools for large transfers.",
                status_code=413,
                code="colab_chunk_too_large",
            )
        payload_expr = f"base64.b64decode({str(content_b64)!r})"
    else:
        if len(str(content).encode()) > _MAX_CHUNK_BYTES:
            raise AppError(
                "Chunk too large for one MCP call; use colab_fetch_url_to_dropzone "
                "or the artifact tools for large transfers.",
                status_code=413,
                code="colab_chunk_too_large",
            )
        payload_expr = f"{str(content)!r}.encode()"
    try:
        offset = int(arguments.get("offset") or 0)
    except (TypeError, ValueError):
        raise AppError("offset must be an integer.", status_code=400, code="colab_chunk_invalid") from None
    if offset < 0:
        raise AppError("offset must be >= 0.", status_code=400, code="colab_chunk_invalid")
    body = (
        f"_path = _p({path!r})\n"
        f"_data = {payload_expr}\n"
        f"_mode = {mode!r}\n"
        f"_offset = {offset!r}\n"
        "os.makedirs(os.path.dirname(_path) or '/content', exist_ok=True)\n"
        "if _mode == 'append':\n"
        "    with open(_path, 'ab') as _f: _f.write(_data)\n"
        "elif _mode == 'overwrite':\n"
        "    with open(_path, 'wb') as _f: _f.write(_data)\n"
        "else:\n"
        "    if not os.path.exists(_path): open(_path, 'wb').close()\n"
        "    with open(_path, 'r+b') as _f:\n"
        "        _f.seek(_offset); _f.write(_data)\n"
        "_out = {'path': _path, 'size': os.path.getsize(_path), 'written': len(_data), "
        "'mode': _mode, 'chunk_sha256': hashlib.sha256(_data).hexdigest()}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _manage_file(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    action = str(arguments.get("action") or "").lower()
    if action not in {"copy", "move", "delete", "mkdir"}:
        raise AppError(
            "action must be 'copy', 'move', 'delete' or 'mkdir'.",
            status_code=400,
            code="colab_manage_action_invalid",
        )
    source = str(arguments.get("source") or arguments.get("path") or "")
    if not source.strip():
        raise AppError("source is required.", status_code=400, code="colab_manage_source_required")
    dest = str(arguments.get("dest") or arguments.get("destination") or "")
    if action in {"copy", "move"} and not dest.strip():
        raise AppError(
            "dest is required for copy/move.", status_code=400, code="colab_manage_dest_required"
        )
    body = (
        f"_action = {action!r}\n"
        f"_src = _p({source!r})\n"
        f"_dst = _p({dest!r}) if {dest!r} else None\n"
        "if _action == 'mkdir':\n"
        "    os.makedirs(_src, exist_ok=True)\n"
        "    _out = {'action': _action, 'path': _src, 'exists': os.path.exists(_src)}\n"
        "elif _action == 'delete':\n"
        "    if os.path.isdir(_src):\n"
        "        shutil.rmtree(_src)\n"
        "    elif os.path.exists(_src):\n"
        "        os.remove(_src)\n"
        "    _out = {'action': _action, 'path': _src, 'exists_after': os.path.exists(_src)}\n"
        "elif _action == 'copy':\n"
        "    os.makedirs(os.path.dirname(_dst) or '/content', exist_ok=True)\n"
        "    if os.path.isdir(_src): shutil.copytree(_src, _dst, dirs_exist_ok=True)\n"
        "    else: shutil.copy2(_src, _dst)\n"
        "    _out = {'action': _action, 'source': _src, 'dest': _dst, "
        "'size': (os.path.getsize(_dst) if os.path.isfile(_dst) else None)}\n"
        "else:\n"
        "    os.makedirs(os.path.dirname(_dst) or '/content', exist_ok=True)\n"
        "    shutil.move(_src, _dst)\n"
        "    _out = {'action': _action, 'source': _src, 'dest': _dst, "
        "'exists_after': os.path.exists(_dst)}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _grep_files(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    pattern = str(arguments.get("pattern") or "")
    if not pattern:
        raise AppError("pattern is required.", status_code=400, code="colab_grep_pattern_required")
    raw_paths = arguments.get("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        raw_paths = [arguments.get("path") or "content"]
    paths = [str(p) for p in raw_paths if str(p).strip()][:20]
    case_sensitive = bool(arguments.get("case_sensitive", True))
    max_matches = int(arguments.get("max_matches") or 50)
    max_matches = max(1, min(max_matches, 100))
    body = (
        f"_pattern = {pattern!r}\n"
        f"_case = {case_sensitive!r}\n"
        f"_max = {max_matches!r}\n"
        f"_raw_paths = {paths!r}\n"
        "try:\n"
        "    _rx = re.compile(_pattern, 0 if _case else re.IGNORECASE)\n"
        "except re.error as _e:\n"
        "    _out = {'error': f'invalid regex: {_e}'}\n"
        "else:\n"
        "    _matches = []; _scanned = 0; _skipped = 0\n"
        "    for _raw in _raw_paths:\n"
        "        _root = _p(_raw)\n"
        "        if os.path.isfile(_root):\n"
        "            _files = [_root]\n"
        "        elif os.path.isdir(_root):\n"
        "            _files = []\n"
        "            for _dp, _dn, _fn in os.walk(_root):\n"
        "                _dn.sort()\n"
        "                for _fn1 in sorted(_fn):\n"
        "                    _files.append(os.path.join(_dp, _fn1))\n"
        "        else:\n"
        "            continue\n"
        "        for _fp in _files:\n"
        "            if len(_matches) >= _max: break\n"
        "            try:\n"
        "                if os.path.getsize(_fp) > 2 * 1024 * 1024:\n"
        "                    _skipped += 1; continue\n"
        "                _scanned += 1\n"
        "                with open(_fp, 'r', encoding='utf-8', errors='ignore') as _fh:\n"
        "                    for _ln, _line in enumerate(_fh, 1):\n"
        "                        if _rx.search(_line):\n"
        "                            _matches.append({'file': _fp, 'line': _ln, "
        "'text': _line.strip()[:300]})\n"
        "                            if len(_matches) >= _max: break\n"
        "            except OSError:\n"
        "                _skipped += 1\n"
        "    _out = {'matches': _matches, 'truncated': len(_matches) >= _max, "
        "'files_scanned': _scanned, 'skipped': _skipped}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _zip_files(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    sources = arguments.get("sources")
    if not isinstance(sources, list) or not sources:
        raise AppError(
            "sources must be a non-empty list.", status_code=400, code="colab_zip_sources_required"
        )
    dest = str(arguments.get("dest") or "content/archive.zip")
    body = (
        f"_sources = {[str(s) for s in sources]!r}\n"
        f"_dest = _p({dest!r})\n"
        "os.makedirs(os.path.dirname(_dest) or '/content', exist_ok=True)\n"
        "_used = set(); _entries = []\n"
        "with zipfile.ZipFile(_dest, 'w', zipfile.ZIP_DEFLATED) as _z:\n"
        "    for _raw in _sources:\n"
        "        _src = _p(_raw)\n"
        "        if os.path.isfile(_src):\n"
        "            _arc = os.path.relpath(_src, '/content')\n"
        "            _n = 2\n"
        "            while _arc in _used:\n"
        "                _arc = f\"{os.path.relpath(_src, '/content')} ({_n})\"; _n += 1\n"
        "            _used.add(_arc); _z.write(_src, _arc); _entries.append(_arc)\n"
        "        elif os.path.isdir(_src):\n"
        "            for _dp, _dn, _fn in os.walk(_src):\n"
        "                _dn.sort()\n"
        "                for _fn1 in sorted(_fn):\n"
        "                    _full = os.path.join(_dp, _fn1)\n"
        "                    _arc = os.path.relpath(_full, '/content')\n"
        "                    _used.add(_arc); _z.write(_full, _arc); _entries.append(_arc)\n"
        "_h = hashlib.sha256()\n"
        "with open(_dest, 'rb') as _f:\n"
        "    for _c in iter(lambda: _f.read(1024 * 1024), b''): _h.update(_c)\n"
        "_out = {'dest': _dest, 'size': os.path.getsize(_dest), "
        "'sha256': _h.hexdigest(), 'entries': _entries[:200], 'total': len(_entries)}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _unzip_file(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    archive = str(arguments.get("archive") or arguments.get("path") or "")
    if not archive.strip():
        raise AppError("archive is required.", status_code=400, code="colab_unzip_archive_required")
    dest_dir = str(arguments.get("dest_dir") or arguments.get("dest") or "content/extracted")
    body = (
        f"_arc = _p({archive!r})\n"
        f"_dest = _p({dest_dir!r})\n"
        "os.makedirs(_dest, exist_ok=True)\n"
        "with zipfile.ZipFile(_arc) as _z:\n"
        "    _names = _z.namelist()\n"
        "    _z.extractall(_dest)\n"
        "_out = {'dest_dir': _dest, 'entries': _names[:200], 'total': len(_names), "
        "'truncated': len(_names) > 200}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _system_info(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    body = (
        "import importlib.metadata, platform, shutil, sys\n"
        "try:\n"
        "    _usage = shutil.disk_usage('/content')\n"
        "    _disk = {'total': _usage.total, 'used': _usage.used, 'free': _usage.free}\n"
        "except Exception:\n"
        "    _disk = {}\n"
        "_mem = {}\n"
        "try:\n"
        "    with open('/proc/meminfo') as _f:\n"
        "        for _line in _f:\n"
        "            _k, _, _v = _line.partition(':')\n"
        "            if _k in {'MemTotal', 'MemAvailable'}:\n"
        "                _mem[_k] = int(_v.split()[0])\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    _pkgs = sorted(\n"
        "        (d.metadata.get('Name') or '') for d in importlib.metadata.distributions()\n"
        "    )\n"
        "    _pkgs = [p for p in _pkgs if p]\n"
        "except Exception:\n"
        "    _pkgs = []\n"
        "_out = {'python': platform.python_version(), 'executable': sys.executable, "
        "'cpu_count': os.cpu_count(), "
        "'disk': _disk, "
        "'memory_kb': _mem, 'packages': _pkgs[:500], 'package_count': len(_pkgs)}\n"
    )
    return await _exec_snippet(integration, arguments, _snippet(body))


async def _run_file(integration: Integration, arguments: dict[str, Any]) -> dict[str, Any]:
    raw_path = str(arguments.get("path") or "").strip()
    if not raw_path:
        raise AppError("path is required.", status_code=400, code="colab_run_file_path_required")
    normalized = _normalize_colab_path(raw_path)
    argv_args = arguments.get("args") if isinstance(arguments.get("args"), list) else []
    argv = ["agentmesh"] + [str(a) for a in argv_args][:100]
    code = (
        "import sys\n"
        f"sys.argv = {argv!r}\n"
        f"exec(compile(open({normalized!r}).read(), {normalized!r}, 'exec'), "
        f"{{'__name__': '__main__', '__file__': {normalized!r}}})\n"
    )
    call_args: dict[str, Any] = {
        key: value
        for key, value in arguments.items()
        if key in {"runtime", "session", "executionId"}
    }
    if "session" not in call_args and "runtime" not in call_args:
        target = (
            arguments.get("session")
            or arguments.get("runtime")
            or arguments.get("target")
            or arguments.get("name")
        )
        if target:
            call_args["session" if "/sessions/" in str(target) else "runtime"] = target
    call_args["code"] = code
    response = await call_colab_mcp(integration, "execute_code", call_args)
    payload = _tool_payload(response) if isinstance(response, dict) else {}
    return {"ok": True, "path": normalized, "execution": payload}


async def _edge_artifact_call(method_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call our own edge-handled artifact MCP tools via the public URL.

    Used when this backend has no presign-capable storage configured: the
    Cloudflare worker owns Tigris presigning, so loop back through it.
    """

    base = (settings.public_base_url or "").rstrip("/")
    if not base:
        raise AppError(
            "Direct upload unavailable: no storage backend configured and no "
            "public base URL for edge presign.",
            status_code=502,
            code="colab_presign_failed",
        )
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": method_name, "arguments": arguments},
    }
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(f"{base}/Collab/MCP", json=payload)
    resp.raise_for_status()
    body = resp.json()
    if isinstance(body, dict) and body.get("error"):
        raise AppError(
            f"Edge presign failed: {body['error']}", status_code=502, code="colab_presign_failed"
        )
    result = body.get("result") if isinstance(body, dict) else None
    content = result.get("content") if isinstance(result, dict) else None
    text = str(content[0].get("text") or "") if content and isinstance(content[0], dict) else ""
    try:
        parsed = json.loads(text)
    except ValueError:
        raise AppError(
            "Edge presign returned an invalid response.",
            status_code=502,
            code="colab_presign_failed",
        ) from None
    return parsed if isinstance(parsed, dict) else {}


async def _edge_artifact_init(filename: str, content_type: str, expires_in: str) -> tuple[str, str, str]:
    data = await _edge_artifact_call(
        "artifact_upload_init",
        {"filename": filename, "content_type": content_type, "expires_in": expires_in},
    )
    url = str((data.get("upload") or {}).get("url") or "")
    token = str(data.get("token") or "")
    if not token or not url:
        raise AppError(
            "Edge presign did not return an upload URL.",
            status_code=502,
            code="colab_presign_failed",
        )
    return token, url, str(data.get("download_url") or "")


async def _edge_artifact_complete(token: str, size: int, sha256: str) -> None:
    await _edge_artifact_call(
        "artifact_upload_complete",
        {"token": token, "size_bytes": size, "sha256": sha256},
    )


async def _direct_put_from_colab(
    integration: Integration,
    arguments: dict[str, Any],
    *,
    db: Any | None,
    request_base_url: str | None,
    mode: str,
) -> dict[str, Any]:
    """Transfer a Colab file (or a URL fetched in Colab) straight to storage.

    The file bytes go Colab -> presigned storage URL directly; only the
    size/SHA-256 marker crosses the MCP boundary back to the handler.
    """

    if db is None:
        raise AppError(
            "Database context is required to create a dropzone artifact.",
            status_code=500,
            code="colab_context_missing",
        )
    url = str(arguments.get("url") or "").strip()
    raw_path = str(arguments.get("path") or "").strip()
    if mode == "fetch":
        if not url or urlsplit(url).scheme not in {"http", "https"}:
            raise AppError(
                "url must be an http(s) URL.", status_code=400, code="colab_fetch_url_required"
            )
        if not raw_path:
            base = unquote(urlsplit(url).path.rsplit("/", 1)[-1]) or "download.bin"
            raw_path = f"content/{base}"
    elif not raw_path:
        raise AppError("path is required.", status_code=400, code="colab_file_path_required")
    filename_hint = str(arguments.get("filename") or raw_path.rsplit("/", 1)[-1] or "file.bin")
    original = safe_original_name(filename_hint)
    content_type = safe_content_type(str(arguments.get("content_type") or "application/octet-stream"))
    expires_arg = str(arguments.get("expires_in") or "7d")
    try:
        expires_at = resolve_file_expiry(expires_arg, default_days=settings.file_ttl_days)
    except ValueError as exc:
        raise AppError(str(exc), status_code=400, code="colab_expiry_invalid") from exc
    token = ""
    stored_name = ""
    presigned_url = ""
    edge_download_url = ""
    record: AgentFile | None = None
    try:
        token = make_token()
        stored_name = make_stored_name(original, token)
        upload = create_presigned_upload(stored_name, content_type)
        presigned_url = str(upload.get("url") or "") if isinstance(upload, dict) else ""
        if not presigned_url:
            raise RuntimeError("Storage did not return an upload URL.")
        record = AgentFile(
            project_id=getattr(integration, "project_id", None) or "default",
            token=token,
            original_name=original,
            stored_name=stored_name,
            content_type=content_type,
            size_bytes=0,
            sha256="",
            expires_at=expires_at,
        )
        db.add(record)
        await db.commit()
    except Exception:
        # No local presign backend (e.g. Render without S3 env): loop back
        # through the public edge worker, which owns Tigris presigning.
        token, presigned_url, edge_download_url = await _edge_artifact_init(
            original, content_type, expires_arg
        )
        record = None
    dest = _normalize_colab_path(raw_path)
    if mode == "upload":
        body = (
            "import hashlib, json, os, urllib.request\n"
            f"_src = {dest!r}\n"
            f"_url = {presigned_url!r}\n"
            "_size = os.path.getsize(_src)\n"
            "_h = hashlib.sha256()\n"
            "with open(_src, 'rb') as _f:\n"
            "    for _c in iter(lambda: _f.read(1024 * 1024), b''):\n"
            "        _h.update(_c)\n"
            "_req = urllib.request.Request(_url, data=open(_src, 'rb'), method='PUT', "
            "headers={'Content-Length': str(_size)})\n"
            "with urllib.request.urlopen(_req, timeout=600) as _r:\n"
            "    _st = _r.status\n"
            "_out = {'sha256': _h.hexdigest(), 'size': _size, 'status': _st}\n"
            "print('AGENTMESH_RESULT=' + json.dumps(_out))\n"
        )
    else:
        body = (
            "import hashlib, json, os, urllib.request\n"
            f"_src_url = {url!r}\n"
            f"_dest = {dest!r}\n"
            f"_put_url = {presigned_url!r}\n"
            "os.makedirs(os.path.dirname(_dest) or '/content', exist_ok=True)\n"
            "_h = hashlib.sha256(); _size = 0\n"
            "_req0 = urllib.request.Request(_src_url, headers={'User-Agent': 'AgentMesh-Colab/1.0'})\n"
            "with urllib.request.urlopen(_req0, timeout=120) as _r, open(_dest, 'wb') as _f:\n"
            "    while True:\n"
            "        _c = _r.read(1024 * 1024)\n"
            "        if not _c: break\n"
            "        _f.write(_c); _h.update(_c); _size += len(_c)\n"
            "_req = urllib.request.Request(_put_url, data=open(_dest, 'rb'), method='PUT', "
            "headers={'Content-Length': str(_size)})\n"
            "with urllib.request.urlopen(_req, timeout=900) as _r2:\n"
            "    _st = _r2.status\n"
            "_out = {'sha256': _h.hexdigest(), 'size': _size, 'status': _st, 'path': _dest}\n"
            "print('AGENTMESH_RESULT=' + json.dumps(_out))\n"
        )
    try:
        meta = await _exec_snippet(integration, arguments, body, timeout=900.0)
    except Exception:
        if record is not None:
            try:
                await db.delete(record)
                await db.commit()
            except Exception:
                pass
        raise
    size = int(meta.get("size") or 0)
    sha256 = str(meta.get("sha256") or "")[:64]
    if record is not None:
        record.size_bytes = size
        record.sha256 = sha256
        await db.commit()
        await db.refresh(record)
        expires_iso = record.expires_at.isoformat() if record.expires_at else ""
    else:
        await _edge_artifact_complete(token, size, sha256)
        expires_iso = expires_at.isoformat() if expires_at else ""
    base = (request_base_url or settings.public_base_url or "").rstrip("/")
    download_url = edge_download_url or (
        build_download_url(base, token) if base else f"/api/v1/agent/download/{token}"
    )
    return {
        "ok": True,
        "token": token,
        "artifact_id": token,
        "filename": original,
        "size_bytes": size,
        "sha256": sha256,
        "download_url": download_url,
        "expires_at": expires_iso,
        "path": dest,
        "provider": "colab-direct",
    }


async def call_colab_tool(
    integration: Integration,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    db: Any | None = None,
    request_base_url: str | None = None,
) -> dict[str, Any]:
    """Dispatch a website/agent tool name to the official Colab MCP tool.

    Legacy aliases and file transport are handled here so every old route and
    permission name remains valid while the actual calls use current tools.
    """

    if tool_name not in SUPPORTED_TOOLS:
        raise AppError(f"Unknown Colab tool: {tool_name}", status_code=404, code="colab_tool_unknown")
    args = dict(arguments or {})
    canonical = TOOL_ALIASES.get(tool_name, tool_name)
    if tool_name == "colab_download_file_to_dropzone":
        # Explicit dropzone save: never inline a large download.
        args["save_to_dropzone"] = True
    if canonical == "__upload_file__":
        return await _upload_file(integration, args)
    if canonical == "__upload_file_from_agent_file__":
        return await _upload_file_from_agent_file(integration, args, db=db)
    if canonical == "__download_file__":
        if tool_name == "colab_download_file_to_dropzone" and db is None:
            raise AppError(
                "Database context is required to save the file to dropzone.",
                status_code=500,
                code="colab_context_missing",
            )
        return await _download_file(integration, args, db=db, request_base_url=request_base_url)
    if canonical == "__install_packages__":
        return await _install_packages(integration, args)
    if canonical == "__run_parallel__":
        return await _run_parallel(integration, args, db=db)
    if canonical == "__execute_script__":
        return await _execute_script(integration, args, db=db)
    if canonical == "__upload_file_from_url__":
        return await _upload_file_from_url(integration, args, db=db)
    if canonical == "__list_files__":
        return await _list_files(integration, args)
    if canonical == "__file_info__":
        return await _file_info(integration, args)
    if canonical == "__read_range__":
        return await _read_range(integration, args)
    if canonical == "__write_chunk__":
        return await _write_chunk(integration, args)
    if canonical == "__manage_file__":
        return await _manage_file(integration, args)
    if canonical == "__grep_files__":
        return await _grep_files(integration, args)
    if canonical == "__zip_files__":
        return await _zip_files(integration, args)
    if canonical == "__unzip_file__":
        return await _unzip_file(integration, args)
    if canonical == "__system_info__":
        return await _system_info(integration, args)
    if canonical == "__run_file__":
        return await _run_file(integration, args)
    if canonical == "__upload_to_dropzone__":
        return await _direct_put_from_colab(
            integration, args, db=db, request_base_url=request_base_url, mode="upload"
        )
    if canonical == "__fetch_url_to_dropzone__":
        return await _direct_put_from_colab(
            integration, args, db=db, request_base_url=request_base_url, mode="fetch"
        )
    if canonical == "create_session":
        # The live endpoint rejects a caller-supplied sessionId.
        args.pop("sessionId", None)
        args.pop("session_id", None)
    if canonical == "execute_code":
        # Optional server-side timeout for long-running executions.
        timeout_value = args.get("timeout_seconds")
        if timeout_value is None:
            timeout_value = args.get("timeout")
        if isinstance(timeout_value, (int, float)):
            args.pop("timeout", None)
            args.pop("timeout_seconds", None)
            return await call_colab_mcp(integration, canonical, args, timeout=float(timeout_value))
    return await call_colab_mcp(integration, canonical, args)
