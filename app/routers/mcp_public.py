"""Public, toggle-gated MCP endpoints at friendly paths.

These routes accept JSON-RPC 2.0 ``tools/call`` (and ``tools/list`` /
``initialize``) so an MCP client can reach AgentMesh tools with a single URL::

    POST https://<domain>/{project_id}/Collab/MCP

The default project may omit the prefix (``/Collab/MCP``) for compatibility.

They intentionally do **not** require an AgentMesh bearer token. Access is
controlled by the website's integration on/off switch, the active provider
connection, and per-tool toggles: disabling an integration or tool in
Connections immediately disables its public MCP endpoint. The human dashboard
uses its own owner session login (with optional legacy Basic fallback).

All tool execution is delegated to the same service functions used by the
authenticated ``/api/v1/*`` endpoints, so behaviour, task tracking, approval
rules and error handling stay identical.
"""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass
from typing import Annotated, Any, Awaitable, Callable

from fastapi import APIRouter, Depends
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.exceptions import AppError
from app.features.packages import service as package_service
from app.features.packages.schemas import (
    DownloadPackageRequest,
    GetPackageStatusRequest,
    InstallPackageRequest,
    ResolveDependenciesRequest,
)
from app.models import AgentFile, Integration, as_utc, utcnow
from app.project_context import get_project_id
from app.routers import api as api_router
from app.routers import orchestrate as orchestrate_router
from app.routers import universal_api as universal_router
from app.schemas import FsReadRequest, FsWriteRequest, ParallelRequest, RunCommandRequest
from app.security import decrypt_secret, encrypt_secret
from app.services.accounts import (
    PROVIDER_BY_INTEGRATION,
    active_connection,
    is_tool_enabled,
    resolve_active_token,
)
from app.services.bridge import BridgeClient, get_bridge_client
from app.services.colab import call_colab_tool
from app.services.execution import iso_utc
from app.services.files import (
    create_presigned_download,
    create_presigned_upload,
    expires_in_days,
    make_stored_name,
    make_token,
    resolve_file_expiry,
    safe_content_type,
    safe_original_name,
)
from app.services.github_catalog import github_catalog_tools
from app.services.github_mcp import call_github_mcp
from app.services.github_rest import call_github_rest_tool
from app.services.google_drive import call_google_drive_tool, drive_catalog_tools
from app.services.integrations import (
    get_integration,
    integration_tools,
    record_integration_result,
)
from app.services.mcp_gateway import load_config
from app.services.tool_schemas import input_schema

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Public MCP"])

DbDep = Annotated[AsyncSession, Depends(get_db)]
BridgeDep = Annotated[BridgeClient, Depends(get_bridge_client)]

# JSON-RPC 2.0 standard error codes plus a small application-specific range.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
APP_ERROR = -32000
INTEGRATION_DISABLED = -32001
INTEGRATION_NOT_CONFIGURED = -32002
TOOL_NOT_PERMITTED = -32003

SERVER_INFO = {
    "name": "AgentMesh Public MCP",
    "version": "1.0.0",
    "protocolVersion": "2024-11-05",
    "capabilities": {"tools": {}},
}


class JsonRpcRequest(BaseModel):
    """Minimal JSON-RPC 2.0 request envelope accepted by all friendly paths."""

    jsonrpc: str = "2.0"
    method: str
    params: dict[str, Any] | None = None
    id: Any = None


class _RpcError(Exception):
    """Internal signal carrying a JSON-RPC error code."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


ToolHandler = Callable[
    [str, dict[str, Any], AsyncSession, BridgeClient, Integration], Awaitable[Any]
]


@dataclass(frozen=True)
class _Endpoint:
    integration_key: str
    require_configured: bool
    handlers: dict[str, ToolHandler]
    fallback: ToolHandler | None = None


def _arg(arguments: dict[str, Any], key: str) -> str:
    """Return a required string argument or raise a JSON-RPC invalid-params error."""

    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise _RpcError(INVALID_PARAMS, f"'{key}' is required and must be a non-empty string.")
    return value.strip()


def _without_sandbox_id(arguments: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in arguments.items() if key != "sandbox_id"}


# ── Sandbox / compute tools ───────────────────────────────────────────────────


async def _sandbox_list(
    _name: str, _args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    return jsonable_encoder(await api_router.list_sandboxes(db))


async def _sandbox_run(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    body = RunCommandRequest(**_without_sandbox_id(args))
    return jsonable_encoder(await api_router.run_command(sandbox_id, body, db, bridge))


async def _sandbox_fs_read(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    body = FsReadRequest(**_without_sandbox_id(args))
    return jsonable_encoder(await api_router.read_file(sandbox_id, body, db, bridge))


async def _sandbox_fs_write(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    body = FsWriteRequest(**_without_sandbox_id(args))
    return jsonable_encoder(await api_router.write_file(sandbox_id, body, db, bridge))


async def _sandbox_specs(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    return jsonable_encoder(await api_router.get_specs(_arg(args, "sandbox_id"), db, bridge))


async def _sandbox_status(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    return jsonable_encoder(await api_router.get_status(_arg(args, "sandbox_id"), db, bridge))


async def _sandbox_resume(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    return jsonable_encoder(await api_router.resume_sandbox(_arg(args, "sandbox_id"), db, bridge))


async def _sandbox_hibernate(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    return jsonable_encoder(await api_router.hibernate_sandbox(_arg(args, "sandbox_id"), db, bridge))


async def _orchestrate_parallel(
    _name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    body = ParallelRequest(**args)
    return jsonable_encoder(await orchestrate_router.orchestrate_parallel(body, db, bridge))


# ── Colab tools ───────────────────────────────────────────────────────────────


async def _colab_tool(
    name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    try:
        try:
            result = await call_colab_tool(
                integration,
                name,
                args,
                db=db,
                request_base_url=settings.public_base_url or "",
            )
        except TypeError:
            result = await call_colab_tool(integration, name, args)
    except Exception as exc:
        await record_integration_result(db, "colab_gpu", ok=False, message=str(exc))
        raise
    await record_integration_result(db, "colab_gpu", ok=True, details={"last_tool": name})
    return result


# ── GitHub tools ──────────────────────────────────────────────────────────────


async def _github_tool(
    name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    try:
        result = await call_github_mcp(integration, name, args)
    except Exception as exc:
        await record_integration_result(db, "github_mcp", ok=False, message=str(exc))
        raise
    await record_integration_result(db, "github_mcp", ok=True, details={"last_tool": name})
    return result


async def _github_rest_tool(
    name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    try:
        result = await call_github_rest_tool(name, args, db, integration)
    except Exception as exc:
        await record_integration_result(db, "github_mcp", ok=False, message=str(exc))
        raise
    await record_integration_result(db, "github_mcp", ok=True, details={"last_tool": name})
    return result


# ── Google Drive tools ────────────────────────────────────────────────────────


async def _drive_tool(
    name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    try:
        result = await call_google_drive_tool(integration, name, args)
    except Exception as exc:
        await record_integration_result(db, "google_drive", ok=False, message=str(exc))
        raise
    await record_integration_result(db, "google_drive", ok=True, details={"last_tool": name})
    return result


# ── Universal API tools ───────────────────────────────────────────────────────


async def _universal_tool(
    name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    if name in {"api_list_endpoints", "list_endpoints"}:
        return jsonable_encoder(await universal_router.list_configured_endpoints(db))
    body = universal_router.ApiCallRequest(**args)
    if name in {"api_health_check", "health_check"}:
        return jsonable_encoder(await universal_router.health_check(body, db))
    return jsonable_encoder(await universal_router.execute_api_call(body, db))


# ── Package tools ─────────────────────────────────────────────────────────────


async def _package_tool(
    name: str, args: dict[str, Any], db: AsyncSession, bridge: BridgeClient, _integration: Integration
) -> Any:
    if name == "resolve_dependencies":
        return await package_service.resolve_dependencies(
            db, bridge, ResolveDependenciesRequest(**args)
        )
    if name == "download_package":
        return await package_service.download_package(db, bridge, DownloadPackageRequest(**args))
    if name == "install_package":
        return await package_service.install_package(db, bridge, InstallPackageRequest(**args))
    if name == "get_package_status":
        return await package_service.get_package_status(db, bridge, GetPackageStatusRequest(**args))
    raise _RpcError(METHOD_NOT_FOUND, f"Unknown package tool: {name}")


# ── Endpoint registry ─────────────────────────────────────────────────────────


COLAB_TOOL_NAMES = {
    "colab_start_runtime": _colab_tool,
    "colab_create_runtime": _colab_tool,
    "colab_list_runtimes": _colab_tool,
    "colab_get_runtime": _colab_tool,
    "colab_check_gpu": _colab_tool,
    "colab_list_runtime_specs": _colab_tool,
    "colab_create_session": _colab_tool,
    "colab_execute_code": _colab_tool,
    "colab_get_execution": _colab_tool,
    "colab_install_packages": _colab_tool,
    "colab_upload_file": _colab_tool,
    "colab_upload_file_from_agent_file": _colab_tool,
    "colab_download_file": _colab_tool,
    "colab_list_sessions": _colab_tool,
    "colab_delete_session": _colab_tool,
    "colab_stop_runtime": _colab_tool,
    "colab_delete_runtime": _colab_tool,
    "colab_get_subscription": _colab_tool,
    "colab_run_parallel": _colab_tool,
    "colab_execute_script": _colab_tool,
    "colab_download_file_to_dropzone": _colab_tool,
    "colab_upload_file_from_url": _colab_tool,
    # Short aliases for the advanced Colab tools.
    "run_parallel": _colab_tool,
    "execute_script": _colab_tool,
    "parallel": _colab_tool,
    "download_file_to_dropzone": _colab_tool,
    "upload_file_from_url": _colab_tool,
    # Native Colab MCP names can also be called directly. They share the same
    # website permission rows as the legacy aliases below.
    "create_runtime": _colab_tool,
    "list_runtimes": _colab_tool,
    "get_runtime": _colab_tool,
    "delete_runtime": _colab_tool,
    "create_session": _colab_tool,
    "list_sessions": _colab_tool,
    "delete_session": _colab_tool,
    "execute_code": _colab_tool,
    "get_subscription": _colab_tool,
    "list_runtime_specs": _colab_tool,
}

SANDBOX_TOOL_NAMES: dict[str, ToolHandler] = {
    "sandbox_list": _sandbox_list,
    "list_sandboxes": _sandbox_list,
    "sandbox_run": _sandbox_run,
    "run_command": _sandbox_run,
    "sandbox_fs_read": _sandbox_fs_read,
    "fs_read": _sandbox_fs_read,
    "sandbox_fs_write": _sandbox_fs_write,
    "fs_write": _sandbox_fs_write,
    "sandbox_specs": _sandbox_specs,
    "specs": _sandbox_specs,
    "sandbox_status": _sandbox_status,
    "status": _sandbox_status,
    "sandbox_resume": _sandbox_resume,
    "resume": _sandbox_resume,
    "sandbox_hibernate": _sandbox_hibernate,
    "hibernate": _sandbox_hibernate,
    "orchestrate_parallel": _orchestrate_parallel,
    "parallel": _orchestrate_parallel,
}

_REST_GITHUB_TOOLS = {
    str(item["name"]) for item in github_catalog_tools() if item.get("toolset") == "files_and_packages"
}

GITHUB_TOOL_NAMES: dict[str, ToolHandler] = {
    str(item["name"]): (
        _github_rest_tool if str(item["name"]) in _REST_GITHUB_TOOLS else _github_tool
    )
    for item in github_catalog_tools()
}

DRIVE_TOOL_NAMES: dict[str, ToolHandler] = {
    str(item["name"]): _drive_tool for item in drive_catalog_tools()
}

UNIVERSAL_TOOL_NAMES: dict[str, ToolHandler] = {
    "api_call": _universal_tool,
    "universal_api_call": _universal_tool,
    "api_list_endpoints": _universal_tool,
    "list_endpoints": _universal_tool,
    "api_health_check": _universal_tool,
    "health_check": _universal_tool,
}

PACKAGE_TOOL_NAMES: dict[str, ToolHandler] = {
    "download_package": _package_tool,
    "install_package": _package_tool,
    "resolve_dependencies": _package_tool,
    "get_package_status": _package_tool,
}

# ── Artifact / file dropzone tools (compact refs; direct-to-storage) ──────────

async def _artifact_upload_init(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    filename = _arg(args, "filename")
    content_type = safe_content_type(str(args.get("content_type") or "application/octet-stream"))
    expires_in = str(args.get("expires_in") or "7d")
    size_bytes = args.get("size_bytes")
    try:
        expires_at = resolve_file_expiry(expires_in, default_days=settings.file_ttl_days)
    except ValueError as exc:
        raise _RpcError(INVALID_PARAMS, str(exc))
    if size_bytes is not None and int(size_bytes) > settings.max_upload_bytes:
        raise _RpcError(INVALID_PARAMS, f"size_bytes exceeds {settings.max_upload_bytes} limit")

    token = make_token()
    original_name = safe_original_name(filename)
    stored_name = make_stored_name(original_name, token)
    try:
        upload = create_presigned_upload(stored_name, content_type)
    except Exception as exc:
        raise _RpcError(APP_ERROR, f"Direct upload unavailable: {exc}")

    record = AgentFile(
        project_id=get_project_id(db),
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=content_type,
        size_bytes=int(size_bytes or 0),
        sha256="",
        expires_at=expires_at,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    base = (settings.public_base_url or "").rstrip("/")
    download_url = f"{base}/api/v1/agent/download/{token}" if base else f"/api/v1/agent/download/{token}"
    return {
        "ok": True,
        "artifact_id": token,
        "token": token,
        "filename": original_name,
        "download_url": download_url,
        "expires_at": iso_utc(record.expires_at) or "",
        "expires_in_days": expires_in_days(record.expires_at),
        "upload": upload,
        "note": "Upload bytes directly to upload.url via HTTP PUT from Colab (not Gemini shell). Then call artifact_upload_complete.",
    }


async def _artifact_upload_complete(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    token = _arg(args, "token")
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db)))
    if record is None:
        raise _RpcError(INVALID_PARAMS, "Artifact token not found.")
    if args.get("size_bytes") is not None:
        record.size_bytes = int(args["size_bytes"])
    if args.get("sha256"):
        record.sha256 = str(args["sha256"])[:64]
    await db.commit()
    await db.refresh(record)
    base = (settings.public_base_url or "").rstrip("/")
    download_url = f"{base}/api/v1/agent/download/{token}" if base else f"/api/v1/agent/download/{token}"
    return {
        "ok": True,
        "artifact_id": record.token,
        "token": record.token,
        "filename": record.original_name,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "download_url": download_url,
        "expires_at": iso_utc(record.expires_at) or "",
    }


async def _artifact_get_download_url(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    token = _arg(args, "token")
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
    if record is None:
        raise _RpcError(INVALID_PARAMS, "Artifact not found.")
    if as_utc(record.expires_at) <= utcnow():
        raise _RpcError(APP_ERROR, "Artifact has expired.")
    direct = create_presigned_download(record.stored_name)
    base = (settings.public_base_url or "").rstrip("/")
    fallback = f"{base}/api/v1/agent/download/{token}" if base else f"/api/v1/agent/download/{token}"
    return {
        "ok": True,
        "artifact_id": record.token,
        "token": record.token,
        "filename": record.original_name,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "content_type": record.content_type,
        "download_url": direct or fallback,
        "direct": bool(direct),
        "expires_at": iso_utc(record.expires_at) or "",
    }


ARTIFACT_TOOL_NAMES: dict[str, ToolHandler] = {
    "artifact_upload_init": _artifact_upload_init,
    "artifact_upload_complete": _artifact_upload_complete,
    "artifact_get_download_url": _artifact_get_download_url,
}

# Expose artifact tools through Collab MCP too (same endpoint Gemini uses).
COLAB_TOOL_NAMES = {**COLAB_TOOL_NAMES, **ARTIFACT_TOOL_NAMES}

ENDPOINTS: dict[str, _Endpoint] = {
    "/Collab/MCP": _Endpoint("colab_gpu", True, COLAB_TOOL_NAMES),
    "/Sandbox/MCP": _Endpoint("codesandbox_compute", False, SANDBOX_TOOL_NAMES),
    "/Package/MCP": _Endpoint("package_downloader", False, PACKAGE_TOOL_NAMES),
    "/GitHub/MCP": _Endpoint("github_mcp", True, GITHUB_TOOL_NAMES, _github_tool),
    "/Drive/MCP": _Endpoint("google_drive", True, DRIVE_TOOL_NAMES),
    "/UniversalAPI/MCP": _Endpoint("universal_api", True, UNIVERSAL_TOOL_NAMES),
}

# Public tool aliases map back to the canonical names used by the website's
# per-tool permission controls. Unknown names fall through to the website
# default (enabled) so legacy GitHub fallback calls keep working.
TOOL_ALIASES: dict[str, dict[str, str]] = {
    "colab_gpu": {
        "create_runtime": "colab_start_runtime",
        "list_runtimes": "colab_list_runtimes",
        "get_runtime": "colab_get_runtime",
        "delete_runtime": "colab_stop_runtime",
        "colab_delete_runtime": "colab_stop_runtime",
        "colab_create_runtime": "colab_start_runtime",
        "colab_list_runtime_specs": "colab_check_gpu",
        "create_session": "colab_create_session",
        "list_sessions": "colab_list_sessions",
        "delete_session": "colab_delete_session",
        "execute_code": "colab_execute_code",
        "get_subscription": "colab_get_subscription",
        "list_runtime_specs": "colab_check_gpu",
        "run_parallel": "colab_run_parallel",
        "execute_script": "colab_execute_script",
        "parallel": "colab_run_parallel",
        "colab_run_parallel": "colab_run_parallel",
        "colab_execute_script": "colab_execute_script",
        "colab_download_file_to_dropzone": "colab_download_file_to_dropzone",
        "colab_upload_file_from_url": "colab_upload_file_from_url",
        "download_file_to_dropzone": "colab_download_file_to_dropzone",
        "upload_file_from_url": "colab_upload_file_from_url",
    },
    "codesandbox_compute": {
        "list_sandboxes": "sandbox_list",
        "run_command": "sandbox_run",
        "fs_read": "sandbox_fs_read",
        "fs_write": "sandbox_fs_write",
        "specs": "sandbox_specs",
        "status": "sandbox_status",
        "resume": "sandbox_resume",
        "hibernate": "sandbox_hibernate",
        "parallel": "orchestrate_parallel",
    },
    "universal_api": {
        "universal_api_call": "api_call",
        "list_endpoints": "api_list_endpoints",
        "health_check": "api_health_check",
    },
}


def _canonical_tool_name(integration_key: str, name: str) -> str:
    return TOOL_ALIASES.get(integration_key, {}).get(name, name)


# Flat tool registry for the all-in-one endpoint. Dedicated endpoints keep their
# own (possibly aliased) names; the universal endpoint uses canonical names.
UNIVERSAL_TOOLS: dict[str, tuple[_Endpoint, ToolHandler]] = {}
for _ep in ENDPOINTS.values():
    for _tool_name, _handler in _ep.handlers.items():
        UNIVERSAL_TOOLS.setdefault(_tool_name, (_ep, _handler))


def _result_response(rpc_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "result": result, "id": rpc_id}


def _error_response(rpc_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = jsonable_encoder(data)
    return {"jsonrpc": "2.0", "error": error, "id": rpc_id}


def _mcp_content(result: Any) -> dict[str, Any]:
    payload = jsonable_encoder(result)
    text = json.dumps(payload, ensure_ascii=False, default=str)
    content: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if isinstance(payload, dict):
        content["structuredContent"] = payload
    return content


async def _effective_integration(
    integration: Integration, db: AsyncSession
) -> Integration:
    """Use the website-managed active connection when one exists.

    Colab and GitHub can be connected multiple times from the website. The
    active connection overrides the legacy integration config so old deployments
    keep working while new credentials are managed entirely in the database.
    """

    provider = PROVIDER_BY_INTEGRATION.get(integration.key)
    if not provider:
        return integration
    token, connection = await resolve_active_token(db, provider)
    if not token or connection is None:
        return integration
    # Merge instead of replace: website-managed toolsets, headers and endpoints
    # must survive credential rotation through the active connection.
    merged = load_config(integration)
    try:
        credential = json.loads(decrypt_secret(connection.credential_encrypted or ""))
        if not isinstance(credential, dict):
            credential = {}
    except Exception:
        credential = {}
    for key in ("access_token", "token", "bearer_token", "api_key"):
        merged.pop(key, None)
    merged.update(credential)
    merged["access_token"] = token
    effective = copy.copy(integration)
    effective.config_encrypted = encrypt_secret(json.dumps(merged, ensure_ascii=False))
    return effective


async def _gate(endpoint: _Endpoint, db: AsyncSession) -> Integration:
    """Enforce website toggles and resolve the active provider connection."""

    integration = await get_integration(db, endpoint.integration_key)
    if integration is None or not integration.enabled:
        raise _RpcError(
            INTEGRATION_DISABLED,
            "This MCP integration is disabled. Enable it in MCP Connections.",
            {"integration": endpoint.integration_key},
        )
    integration = await _effective_integration(integration, db)
    if endpoint.require_configured and not integration.config_encrypted:
        raise _RpcError(
            INTEGRATION_NOT_CONFIGURED,
            "This MCP integration is enabled but not authorized. "
            "Connect a provider account in Connections, or configure its "
            "server-side credentials in the integration registry.",
            {"integration": endpoint.integration_key},
        )
    return integration


async def _execute_tool(
    rpc_id: Any,
    endpoint: _Endpoint,
    name: str,
    arguments: dict[str, Any],
    db: AsyncSession,
    bridge: BridgeClient,
    integration: Integration,
) -> dict[str, Any]:
    """Run one tool and translate failures into JSON-RPC errors."""

    handler = endpoint.handlers.get(name) or endpoint.fallback
    if handler is None:
        return _error_response(rpc_id, METHOD_NOT_FOUND, f"Unknown tool: {name}")

    canonical_name = _canonical_tool_name(endpoint.integration_key, name)
    if not await is_tool_enabled(db, endpoint.integration_key, canonical_name):
        return _error_response(
            rpc_id,
            TOOL_NOT_PERMITTED,
            f"Tool '{canonical_name}' is disabled in MCP Connections.",
            {"integration": endpoint.integration_key, "tool": canonical_name},
        )

    try:
        result = await handler(name, arguments, db, bridge, integration)
    except _RpcError as exc:
        return _error_response(rpc_id, exc.code, exc.message, exc.data)
    except ValidationError as exc:
        return _error_response(rpc_id, INVALID_PARAMS, "Invalid tool arguments.", exc.errors())
    except AppError as exc:
        return _error_response(
            rpc_id,
            APP_ERROR,
            exc.message,
            {"code": exc.code, "status_code": exc.status_code, "details": exc.details},
        )
    except Exception as exc:
        logger.exception("Public MCP tool %s failed", name)
        return _error_response(
            rpc_id, INTERNAL_ERROR, "Tool execution failed.", {"type": type(exc).__name__}
        )
    return _result_response(rpc_id, _mcp_content(result))


async def _dispatch(
    endpoint: _Endpoint,
    body: JsonRpcRequest,
    db: AsyncSession,
    bridge: BridgeClient,
) -> dict[str, Any]:
    rpc_id = body.id
    if body.jsonrpc != "2.0":
        return _error_response(rpc_id, INVALID_REQUEST, "jsonrpc must be '2.0'.")

    if body.method == "initialize":
        return _result_response(rpc_id, dict(SERVER_INFO))

    try:
        integration = await _gate(endpoint, db)

        if body.method == "tools/list":
            tools: list[dict[str, Any]] = []
            for item in integration_tools(integration):
                tool_name = item.get("name")
                if not tool_name or not await is_tool_enabled(
                    db, endpoint.integration_key, str(tool_name)
                ):
                    continue
                tools.append(
                    {
                        "name": tool_name,
                        "description": item.get("description", ""),
                        "inputSchema": input_schema(endpoint.integration_key, str(item["name"])),
                    }
                )
            return _result_response(rpc_id, {"tools": tools})

        if body.method != "tools/call":
            return _error_response(
                rpc_id, METHOD_NOT_FOUND, f"Unsupported method: {body.method}"
            )

        params = body.params or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not name:
            return _error_response(rpc_id, INVALID_PARAMS, "'name' is required in params.")
        if not isinstance(arguments, dict):
            return _error_response(rpc_id, INVALID_PARAMS, "'arguments' must be an object.")

        return await _execute_tool(rpc_id, endpoint, name, arguments, db, bridge, integration)
    except _RpcError as exc:
        return _error_response(rpc_id, exc.code, exc.message, exc.data)
    except AppError as exc:
        return _error_response(
            rpc_id,
            APP_ERROR,
            exc.message,
            {"code": exc.code, "status_code": exc.status_code, "details": exc.details},
        )


async def _dispatch_universal(
    body: JsonRpcRequest,
    db: AsyncSession,
    bridge: BridgeClient,
) -> dict[str, Any]:
    """All-in-one dispatcher: route each tool to its own toggled integration."""

    rpc_id = body.id
    if body.jsonrpc != "2.0":
        return _error_response(rpc_id, INVALID_REQUEST, "jsonrpc must be '2.0'.")

    if body.method == "initialize":
        return _result_response(rpc_id, dict(SERVER_INFO))

    try:
        if body.method == "tools/list":
            tools: list[dict[str, Any]] = []
            seen: set[str] = set()
            for endpoint in ENDPOINTS.values():
                integration = await get_integration(db, endpoint.integration_key)
                if integration is None or not integration.enabled:
                    continue
                for item in integration_tools(integration):
                    name = item.get("name")
                    if (
                        not name
                        or name in seen
                        or not await is_tool_enabled(db, endpoint.integration_key, str(name))
                    ):
                        continue
                    seen.add(name)
                    tools.append(
                        {
                            "name": name,
                            "description": item.get("description", ""),
                            "integration": endpoint.integration_key,
                            "inputSchema": input_schema(endpoint.integration_key, str(name)),
                        }
                    )
            return _result_response(rpc_id, {"tools": tools})

        if body.method != "tools/call":
            return _error_response(rpc_id, METHOD_NOT_FOUND, f"Unsupported method: {body.method}")

        params = body.params or {}
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not name:
            return _error_response(rpc_id, INVALID_PARAMS, "'name' is required in params.")
        if not isinstance(arguments, dict):
            return _error_response(rpc_id, INVALID_PARAMS, "'arguments' must be an object.")

        entry = UNIVERSAL_TOOLS.get(name)
        if entry is None:
            return _error_response(rpc_id, METHOD_NOT_FOUND, f"Unknown tool: {name}")
        endpoint, _handler = entry
        integration = await _gate(endpoint, db)
        return await _execute_tool(rpc_id, endpoint, name, arguments, db, bridge, integration)
    except _RpcError as exc:
        return _error_response(rpc_id, exc.code, exc.message, exc.data)
    except AppError as exc:
        return _error_response(
            rpc_id,
            APP_ERROR,
            exc.message,
            {"code": exc.code, "status_code": exc.status_code, "details": exc.details},
        )


async def _universal_info(db: AsyncSession, project_prefix: str = "") -> dict[str, Any]:
    integrations: list[dict[str, Any]] = []
    for path, endpoint in ENDPOINTS.items():
        public_path = f"{project_prefix}{path}"
        record = await get_integration(db, endpoint.integration_key)
        provider = PROVIDER_BY_INTEGRATION.get(endpoint.integration_key)
        configured = bool(record and record.config_encrypted)
        if provider and await active_connection(db, provider) is not None:
            configured = True
        integrations.append(
            {
                "integration": endpoint.integration_key,
                "dedicated_path": public_path,
                "enabled": bool(record and record.enabled),
                "configured": configured,
            }
        )
    return {
        "endpoint": f"{project_prefix}/MCP" if project_prefix else "/MCP",
        "project_id": project_prefix.strip("/") or None,
        "protocol": "jsonrpc-2.0",
        "mode": "universal",
        "methods": ["initialize", "tools/list", "tools/call"],
        "integrations": integrations,
        "example": {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "<tool_name>", "arguments": {}},
            "id": 1,
        },
        "note": "No bearer token required. Tools use the website's active provider connection and are gated by integration and per-tool toggles in Connections.",
    }


def _info(integration_key: str, path: str, project_id: str | None = None) -> dict[str, Any]:
    return {
        "endpoint": path,
        "project_id": project_id,
        "integration": integration_key,
        "protocol": "jsonrpc-2.0",
        "methods": ["initialize", "tools/list", "tools/call"],
        "example": {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": "<tool_name>", "arguments": {}},
            "id": 1,
        },
        "note": "No bearer token required. Enable the integration and choose its active provider account in Connections.",
    }


@router.post("/Collab/MCP")
async def collab_mcp(body: JsonRpcRequest, db: DbDep, bridge: BridgeDep) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Collab/MCP"], body, db, bridge)


@router.get("/Collab/MCP", include_in_schema=False)
async def collab_mcp_info() -> dict[str, Any]:
    return _info("colab_gpu", "/Collab/MCP")


@router.post("/Sandbox/MCP")
async def sandbox_mcp(body: JsonRpcRequest, db: DbDep, bridge: BridgeDep) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Sandbox/MCP"], body, db, bridge)


@router.get("/Sandbox/MCP", include_in_schema=False)
async def sandbox_mcp_info() -> dict[str, Any]:
    return _info("codesandbox_compute", "/Sandbox/MCP")


@router.post("/Package/MCP")
async def package_mcp(body: JsonRpcRequest, db: DbDep, bridge: BridgeDep) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Package/MCP"], body, db, bridge)


@router.get("/Package/MCP", include_in_schema=False)
async def package_mcp_info() -> dict[str, Any]:
    return _info("package_downloader", "/Package/MCP")


@router.post("/GitHub/MCP")
async def github_mcp(body: JsonRpcRequest, db: DbDep, bridge: BridgeDep) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/GitHub/MCP"], body, db, bridge)


@router.get("/GitHub/MCP", include_in_schema=False)
async def github_mcp_info() -> dict[str, Any]:
    return _info("github_mcp", "/GitHub/MCP")


@router.post("/Drive/MCP")
async def drive_mcp(body: JsonRpcRequest, db: DbDep, bridge: BridgeDep) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Drive/MCP"], body, db, bridge)


@router.get("/Drive/MCP", include_in_schema=False)
async def drive_mcp_info() -> dict[str, Any]:
    return _info("google_drive", "/Drive/MCP")


@router.post("/UniversalAPI/MCP")
async def universal_api_mcp(
    body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/UniversalAPI/MCP"], body, db, bridge)


@router.get("/UniversalAPI/MCP", include_in_schema=False)
async def universal_api_mcp_info() -> dict[str, Any]:
    return _info("universal_api", "/UniversalAPI/MCP")


@router.post("/MCP")
@router.post("/UniversalMCP", include_in_schema=False)
async def universal_mcp(body: JsonRpcRequest, db: DbDep, bridge: BridgeDep) -> dict[str, Any]:
    return await _dispatch_universal(body, db, bridge)


@router.get("/MCP", include_in_schema=False)
@router.get("/UniversalMCP", include_in_schema=False)
async def universal_mcp_info(db: DbDep) -> dict[str, Any]:
    return await _universal_info(db)


# ── Project-scoped endpoints ──────────────────────────────────────────────────
# Each project is an isolated workspace: the path project id selects the
# provider connections, tool permissions and integration settings used below.


@router.post("/{project_id}/Collab/MCP")
async def project_collab_mcp(
    project_id: str, body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Collab/MCP"], body, db, bridge)


@router.get("/{project_id}/Collab/MCP", include_in_schema=False)
async def project_collab_mcp_info(project_id: str, db: DbDep) -> dict[str, Any]:
    path = f"/{project_id}/Collab/MCP"
    return _info("colab_gpu", path, project_id)


@router.post("/{project_id}/Sandbox/MCP")
async def project_sandbox_mcp(
    project_id: str, body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Sandbox/MCP"], body, db, bridge)


@router.get("/{project_id}/Sandbox/MCP", include_in_schema=False)
async def project_sandbox_mcp_info(project_id: str, db: DbDep) -> dict[str, Any]:
    path = f"/{project_id}/Sandbox/MCP"
    return _info("codesandbox_compute", path, project_id)


@router.post("/{project_id}/Package/MCP")
async def project_package_mcp(
    project_id: str, body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Package/MCP"], body, db, bridge)


@router.get("/{project_id}/Package/MCP", include_in_schema=False)
async def project_package_mcp_info(project_id: str, db: DbDep) -> dict[str, Any]:
    path = f"/{project_id}/Package/MCP"
    return _info("package_downloader", path, project_id)


@router.post("/{project_id}/GitHub/MCP")
async def project_github_mcp(
    project_id: str, body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/GitHub/MCP"], body, db, bridge)


@router.get("/{project_id}/GitHub/MCP", include_in_schema=False)
async def project_github_mcp_info(project_id: str, db: DbDep) -> dict[str, Any]:
    path = f"/{project_id}/GitHub/MCP"
    return _info("github_mcp", path, project_id)


@router.post("/{project_id}/Drive/MCP")
async def project_drive_mcp(
    project_id: str, body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/Drive/MCP"], body, db, bridge)


@router.get("/{project_id}/Drive/MCP", include_in_schema=False)
async def project_drive_mcp_info(project_id: str, db: DbDep) -> dict[str, Any]:
    path = f"/{project_id}/Drive/MCP"
    return _info("google_drive", path, project_id)


@router.post("/{project_id}/UniversalAPI/MCP")
async def project_universal_api_mcp(
    project_id: str, body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch(ENDPOINTS["/UniversalAPI/MCP"], body, db, bridge)


@router.get("/{project_id}/UniversalAPI/MCP", include_in_schema=False)
async def project_universal_api_mcp_info(project_id: str, db: DbDep) -> dict[str, Any]:
    path = f"/{project_id}/UniversalAPI/MCP"
    return _info("universal_api", path, project_id)


@router.post("/{project_id}/MCP")
@router.post("/{project_id}/UniversalMCP", include_in_schema=False)
async def project_universal_mcp(
    project_id: str, body: JsonRpcRequest, db: DbDep, bridge: BridgeDep
) -> dict[str, Any]:
    return await _dispatch_universal(body, db, bridge)


@router.get("/{project_id}/MCP", include_in_schema=False)
@router.get("/{project_id}/UniversalMCP", include_in_schema=False)
async def project_universal_mcp_info(project_id: str, db: DbDep) -> dict[str, Any]:
    return await _universal_info(db, f"/{project_id}")
