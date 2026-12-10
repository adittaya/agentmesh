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
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.exceptions import AppError
from app.models import Integration
from app.security import decrypt_secret, encrypt_secret
from app.services.accounts import resolve_active_token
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
}

# Advanced server-side tools that extend the upstream Colab MCP toolset for
# long-running tasks, long scripts, high-volume downloads and parallel runs.
ADVANCED_TOOLS = (
    "colab_run_parallel",
    "colab_execute_script",
    "colab_download_file_to_dropzone",
    "colab_upload_file_from_url",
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
    return await call_mcp_http(
        integration,
        tool_name,
        arguments,
        default_endpoint=COLAB_MCP_URL,
        timeout=timeout,
    )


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
        create_presigned_download,
        create_presigned_upload,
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
    record = await _load_agent_file(db, token)
    path = _remote_path(arguments)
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
                response = await call_colab_mcp(integration, "execute_code", {"code": code, **call_args})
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
        record = await _load_agent_file(db, file_token)
        data = await _read_agent_file_bytes(record)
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
