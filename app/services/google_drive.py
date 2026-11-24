"""Google Drive tool execution via the regular Drive REST API.

The public MCP endpoint keeps the existing ``drive_*`` tool names and flat
Gemini-compatible schemas, but executes against Drive API v3 with the project's
active Google connection. This avoids the Google Workspace Developer Preview
and agent-enabled OAuth client requirements of the experimental Drive MCP
server, which rejected every tool call with "The caller does not have
permission" even when ``tools/list`` worked.

No provider credential is ever returned to an MCP client, stored in browser
storage, logged, or included in a URL.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from typing import Any
from urllib.parse import quote

import httpx

from app.exceptions import AppError
from app.models import Integration
from app.services.mcp_gateway import (
    UpstreamServiceError,
    call_mcp_http,
    load_config,
    require_enabled,
)

# Kept so old integration records can be recognised and upgraded. The
# experimental MCP server itself is no longer used for tool execution.
DRIVE_MCP_URL = "https://drivemcp.googleapis.com/mcp/v1"
DRIVE_REST_URL = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
DEFAULT_TIMEOUT = 60.0
FILE_TIMEOUT = 120.0

CANONICAL_TOOLS = (
    "search_files",
    "list_recent_files",
    "get_file_metadata",
    "get_file_permissions",
    "read_file_content",
    "download_file_content",
    "create_file",
    "copy_file",
    "delete_file",
)

# Website-facing names map 1:1 to canonical handler names and are the names
# used by the per-tool permission controls.
DRIVE_TOOL_ALIASES = {f"drive_{name}": name for name in CANONICAL_TOOLS}
SUPPORTED_TOOLS = frozenset(CANONICAL_TOOLS) | frozenset(DRIVE_TOOL_ALIASES)

# Tools that transfer file content get the longer file-transfer timeout.
_FILE_TOOLS = frozenset(
    {"read_file_content", "download_file_content", "create_file", "copy_file"}
)

_FILE_FIELDS_BASE = (
    "id,name,description,mimeType,createdTime,modifiedTime,size,parents,"
    "webViewLink,trashed,"
    "owners(displayName,emailAddress),"
    "permissions(id,type,role,emailAddress,displayName)"
)
_PERMISSION_FIELDS = (
    "id,type,role,emailAddress,displayName,allowFileDiscovery,"
    "expirationTime,deleted,photoLink"
)
_COMMENT_FIELDS = (
    "id,author(displayName,emailAddress),content,createdTime,modifiedTime,resolved"
)
_PERMISSION_LIST_FIELDS = f"nextPageToken,permissions({_PERMISSION_FIELDS})"
_COMMENT_LIST_FIELDS = f"nextPageToken,comments({_COMMENT_FIELDS})"
_GOOGLE_EXPORT_TYPES = {
    "application/vnd.google-apps.document": "text/plain",
    "application/vnd.google-apps.spreadsheet": "text/csv",
    "application/vnd.google-apps.presentation": "text/plain",
}


class DriveNotConfigured(AppError):
    status_code = 409
    code = "drive_not_configured"


def require_drive_ready(integration: Integration | None) -> dict[str, Any]:
    integration = require_enabled(integration, "Google Drive")
    config = load_config(integration)
    if not _token_from_config(config):
        raise DriveNotConfigured(
            "Google Drive integration is not authorized. Add a Google account in "
            "Connected accounts or configure server-side credentials in MCP Connections.",
            details={"required_config": ["access_token or bearer_token"]},
        )
    return config


def drive_catalog_tools() -> list[dict[str, Any]]:
    """Tool catalog for the integration registry and public tools/list."""

    descriptions = {
        "search_files": "Search Drive files with a structured query (name, fullText, mimeType, owner, ...).",
        "list_recent_files": "List recent Drive files sorted by recency or last modification.",
        "get_file_metadata": "Get metadata for a Drive file by file ID.",
        "get_file_permissions": "List the sharing permissions of a Drive file.",
        "read_file_content": "Read a Drive file's content as text.",
        "download_file_content": "Download a Drive file's content as base64.",
        "create_file": "Create a new file in Drive.",
        "copy_file": "Copy an existing Drive file.",
        "delete_file": "Permanently delete a Drive file by ID.",
    }
    return [
        {"name": f"drive_{name}", "description": descriptions[name]}
        for name in CANONICAL_TOOLS
    ]


def _token_from_config(config: dict[str, Any]) -> str:
    for key in ("access_token", "bearer_token"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _result(tool: str, payload: dict[str, Any] | list[Any]) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False)
    return {
        "ok": True,
        "integration": "google_drive",
        "tool": tool,
        "result": {"content": [{"type": "text", "text": text}]},
        "endpoint": DRIVE_REST_URL,
    }


def _response_payload(response: httpx.Response) -> dict[str, Any]:
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError:
        return {"raw": response.text[:4000]}
    return data if isinstance(data, dict) else {"raw": str(data)[:4000]}


def _raise_for_status(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    data = _response_payload(response)
    error = data.get("error") if isinstance(data.get("error"), dict) else data
    message = str(error.get("message") or "Google Drive request failed.")
    status_code = 502 if response.status_code >= 500 else 400
    if response.status_code in (401, 403):
        status_code = 403
    raise UpstreamServiceError(
        message,
        status_code=status_code,
        code="upstream_request_failed",
        details={
            "upstream_status": response.status_code,
            "upstream": data,
        },
    )


async def _request(
    integration: Integration,
    method: str,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float,
) -> httpx.Response:
    config = require_drive_ready(integration)
    headers = {
        "Authorization": f"Bearer {_token_from_config(config)}",
        "Accept": "application/json",
    }
    url = f"{DRIVE_REST_URL}{path}"
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        try:
            response = await client.request(
                method, url, params=params, json=json_body, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise UpstreamServiceError(
                "Timed out while contacting Google Drive.",
                status_code=504,
                code="upstream_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamServiceError(
                "Could not reach Google Drive.",
                details={"error": type(exc).__name__},
            ) from exc
    _raise_for_status(response)
    return response


def _file_fields(exclude_snippets: bool) -> str:
    # Kept as a separate helper so the public argument remains stable even
    # though Drive API v3 does not expose MCP-style generated snippets.
    _ = exclude_snippets
    return _FILE_FIELDS_BASE


def _list_fields(exclude_snippets: bool) -> str:
    # files.list returns a wrapper object; file fields must be nested under it.
    return f"nextPageToken,files({_file_fields(exclude_snippets)})"


def _page_size(arguments: dict[str, Any]) -> int:
    raw = arguments.get("pageSize", 100)
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise AppError(
            "pageSize must be a number.", status_code=400, code="drive_invalid_arguments"
        ) from exc
    return max(1, min(value, 1000))


def _page_params(
    arguments: dict[str, Any], *, fields: str, order_by: str = ""
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "pageSize": _page_size(arguments),
        "fields": fields,
        "includeItemsFromAllDrives": "true",
        "supportsAllDrives": "true",
    }
    if order_by:
        params["orderBy"] = order_by
    page_token = str(arguments.get("pageToken") or "").strip()
    if page_token:
        params["pageToken"] = page_token
    return params


def _normalize_query(query: Any) -> str:
    # Drive API v3 calls the visible file name "name"; the old MCP tool and its
    # examples used "title". Accept both spellings.
    return re.sub(r"\btitle\b", "name", str(query or "").strip())


def _order_by(arguments: dict[str, Any]) -> str:
    value = str(arguments.get("orderBy") or "recency").strip()
    return {
        "recency": "modifiedTime desc",
        "lastModified": "modifiedTime desc",
        "lastModifiedByMe": "modifiedByMeTime desc",
    }.get(value, value)


def _file_id(arguments: dict[str, Any]) -> str:
    file_id = str(arguments.get("fileId") or "").strip()
    if not file_id:
        raise AppError(
            "fileId is required.", status_code=400, code="drive_invalid_arguments"
        )
    return file_id


def _file_path(file_id: str) -> str:
    return f"/files/{quote(file_id, safe='')}"


async def _get_file(
    integration: Integration, file_id: str, *, timeout: float, exclude_snippets: bool = False
) -> dict[str, Any]:
    response = await _request(
        integration,
        "GET",
        _file_path(file_id),
        params={
            "fields": _file_fields(exclude_snippets),
            "supportsAllDrives": "true",
        },
        timeout=timeout,
    )
    return _response_payload(response)


def _export_mime(metadata: dict[str, Any], override: Any = None) -> str | None:
    mime = str(metadata.get("mimeType") or "")
    if not mime.startswith("application/vnd.google-apps."):
        return None
    if isinstance(override, str) and override.strip():
        return override.strip()
    return _GOOGLE_EXPORT_TYPES.get(mime, "text/plain")


async def _search_files(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    query = _normalize_query(arguments.get("query"))
    if not query:
        raise AppError(
            "query is required.", status_code=400, code="drive_invalid_arguments"
        )
    params = _page_params(
        arguments,
        fields=_list_fields(bool(arguments.get("excludeContentSnippets"))),
        order_by="modifiedTime desc",
    )
    params["q"] = query
    data = _response_payload(
        await _request(integration, "GET", "/files", params=params, timeout=timeout)
    )
    return _result(
        tool,
        {
            "files": data.get("files", []),
            "nextPageToken": data.get("nextPageToken", ""),
        },
    )


async def _list_recent_files(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    params = _page_params(
        arguments,
        fields=_list_fields(bool(arguments.get("excludeContentSnippets"))),
        order_by=_order_by(arguments),
    )
    data = _response_payload(
        await _request(integration, "GET", "/files", params=params, timeout=timeout)
    )
    return _result(
        tool,
        {
            "files": data.get("files", []),
            "nextPageToken": data.get("nextPageToken", ""),
        },
    )


async def _get_file_metadata(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    metadata = await _get_file(
        integration,
        _file_id(arguments),
        timeout=timeout,
        exclude_snippets=bool(arguments.get("excludeContentSnippets")),
    )
    return _result(tool, metadata)


async def _get_file_permissions(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    file_id = _file_id(arguments)
    data = _response_payload(
        await _request(
            integration,
            "GET",
            f"{_file_path(file_id)}/permissions",
            params={"fields": _PERMISSION_LIST_FIELDS, "pageSize": 100},
            timeout=timeout,
        )
    )
    return _result(tool, data.get("permissions", []))


async def _read_file_content(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    file_id = _file_id(arguments)
    metadata = await _get_file(integration, file_id, timeout=timeout)
    export_mime = _export_mime(metadata, arguments.get("exportMimeType"))
    if export_mime:
        response = await _request(
            integration,
            "GET",
            f"{_file_path(file_id)}/export",
            params={"mimeType": export_mime},
            timeout=timeout,
        )
        content_type = export_mime
    else:
        response = await _request(
            integration,
            "GET",
            _file_path(file_id),
            params={"alt": "media", "supportsAllDrives": "true"},
            timeout=timeout,
        )
        content_type = str(metadata.get("mimeType") or "text/plain")
    text = response.content.decode("utf-8", errors="replace")
    payload: dict[str, Any] = {
        "fileId": file_id,
        "name": metadata.get("name", ""),
        "mimeType": content_type,
        "content": text,
    }
    if arguments.get("includeComments"):
        comments = _response_payload(
            await _request(
                integration,
                "GET",
                f"{_file_path(file_id)}/comments",
                params={"fields": _COMMENT_LIST_FIELDS, "pageSize": 100},
                timeout=timeout,
            )
        )
        payload["comments"] = comments.get("comments", [])
    return _result(tool, payload)


async def _download_file_content(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    file_id = _file_id(arguments)
    metadata = await _get_file(integration, file_id, timeout=timeout)
    export_mime = _export_mime(metadata, arguments.get("exportMimeType"))
    if export_mime:
        response = await _request(
            integration,
            "GET",
            f"{_file_path(file_id)}/export",
            params={"mimeType": export_mime},
            timeout=timeout,
        )
        content_type = export_mime
    else:
        response = await _request(
            integration,
            "GET",
            _file_path(file_id),
            params={"alt": "media", "supportsAllDrives": "true"},
            timeout=timeout,
        )
        content_type = str(metadata.get("mimeType") or "application/octet-stream")
    return _result(
        tool,
        {
            "fileId": file_id,
            "name": metadata.get("name", ""),
            "mimeType": content_type,
            "encoding": "base64",
            "content": base64.b64encode(response.content).decode("ascii"),
        },
    )


async def _create_file(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    title = str(arguments.get("title") or "").strip()
    if not title:
        raise AppError(
            "title is required.", status_code=400, code="drive_invalid_arguments"
        )
    text_content = arguments.get("textContent")
    base64_content = arguments.get("base64Content")
    if text_content is not None and base64_content is not None:
        raise AppError(
            "Provide either textContent or base64Content, not both.",
            status_code=400,
            code="drive_invalid_arguments",
        )
    mime = str(arguments.get("contentMimeType") or "text/plain").strip()
    content: bytes | None = None
    if text_content is not None:
        content = str(text_content).encode("utf-8")
    elif base64_content is not None:
        try:
            content = base64.b64decode(str(base64_content), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise AppError(
                "base64Content is not valid base64.",
                status_code=400,
                code="drive_invalid_arguments",
            ) from exc
        mime = str(arguments.get("contentMimeType") or "application/octet-stream").strip()

    metadata: dict[str, Any] = {"name": title, "mimeType": mime or "text/plain"}
    parent_id = str(arguments.get("parentId") or "").strip()
    if parent_id:
        metadata["parents"] = [parent_id]

    if content is None:
        data = _response_payload(
            await _request(
                integration,
                "POST",
                "/files",
                params={
                    "fields": _FILE_FIELDS_BASE,
                    "supportsAllDrives": "true",
                },
                json_body=metadata,
                timeout=timeout,
            )
        )
    else:
        data = await _create_multipart_file(
            integration, metadata, content, metadata["mimeType"], timeout
        )
    return _result(tool, data)


async def _create_multipart_file(
    integration: Integration,
    metadata: dict[str, Any],
    content: bytes,
    mime: str,
    timeout: float,
) -> dict[str, Any]:
    config = require_drive_ready(integration)
    boundary = f"agentmesh{uuid.uuid4().hex}"
    body = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata, ensure_ascii=False)}\r\n"
        f"--{boundary}\r\n"
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    headers = {
        "Authorization": f"Bearer {_token_from_config(config)}",
        "Content-Type": f"multipart/related; boundary={boundary}",
        "Accept": "application/json",
    }
    url = DRIVE_UPLOAD_URL
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        try:
            response = await client.post(
                url,
                params={"uploadType": "multipart", "fields": _FILE_FIELDS_BASE},
                content=body,
                headers=headers,
            )
        except httpx.TimeoutException as exc:
            raise UpstreamServiceError(
                "Timed out while uploading to Google Drive.",
                status_code=504,
                code="upstream_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise UpstreamServiceError(
                "Could not reach Google Drive.",
                details={"error": type(exc).__name__},
            ) from exc
    _raise_for_status(response)
    return _response_payload(response)


async def _copy_file(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    file_id = _file_id(arguments)
    metadata: dict[str, Any] = {}
    title = str(arguments.get("title") or "").strip()
    if title:
        metadata["name"] = title
    parent_id = str(arguments.get("parentId") or "").strip()
    if parent_id:
        metadata["parents"] = [parent_id]
    data = _response_payload(
        await _request(
            integration,
            "POST",
            f"{_file_path(file_id)}/copy",
            params={"fields": _FILE_FIELDS_BASE, "supportsAllDrives": "true"},
            json_body=metadata,
            timeout=timeout,
        )
    )
    return _result(tool, data)


async def _delete_file(
    integration: Integration, tool: str, arguments: dict[str, Any], timeout: float
) -> dict[str, Any]:
    file_id = _file_id(arguments)
    await _request(
        integration,
        "DELETE",
        _file_path(file_id),
        params={"supportsAllDrives": "true"},
        timeout=timeout,
    )
    return _result(tool, {"fileId": file_id, "deleted": True})


_HANDLERS = {
    "search_files": _search_files,
    "list_recent_files": _list_recent_files,
    "get_file_metadata": _get_file_metadata,
    "get_file_permissions": _get_file_permissions,
    "read_file_content": _read_file_content,
    "download_file_content": _download_file_content,
    "create_file": _create_file,
    "copy_file": _copy_file,
    "delete_file": _delete_file,
}


async def call_drive_mcp(
    integration: Integration,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Legacy helper for the experimental Drive MCP endpoint.

    Kept for compatibility with older imports; public tool execution now uses
    the REST-backed handlers below.
    """

    require_drive_ready(integration)
    return await call_mcp_http(
        integration,
        tool_name,
        arguments,
        default_endpoint=DRIVE_MCP_URL,
        timeout=timeout,
        accept_header="application/json, text/event-stream",
    )


async def call_google_drive_tool(
    integration: Integration, tool_name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Dispatch a website/agent tool name to its Drive REST implementation.

    Prefixed website names (``drive_search_files``) and the canonical names
    (``search_files``) are both accepted.
    """

    if tool_name not in SUPPORTED_TOOLS:
        raise AppError(
            f"Unknown Drive tool: {tool_name}",
            status_code=404,
            code="drive_tool_unknown",
        )
    canonical = DRIVE_TOOL_ALIASES.get(tool_name, tool_name)
    require_drive_ready(integration)
    timeout = FILE_TIMEOUT if canonical in _FILE_TOOLS else DEFAULT_TIMEOUT
    return await _HANDLERS[canonical](
        integration, canonical, dict(arguments or {}), timeout
    )
