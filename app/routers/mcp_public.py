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
rules and error handling stay identical. Exception: the legacy sandbox_*
tools are backed by Google Colab (the CodeSandbox bridge was retired).
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
import uuid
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
    delete_agent_file,
    expires_in_days,
    make_stored_name,
    make_token,
    resolve_file_expiry,
    s3_multipart_abort,
    s3_multipart_complete,
    s3_multipart_init,
    s3_multipart_part_url,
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


# ── Sandbox / compute tools (Colab-backed) ────────────────────────────────────
# CodeSandbox's bridge was retired in Dec 2026 (free VM credits ended; Google
# Colab MCP is the sandbox system now). These legacy sandbox_* tools keep their
# names/schemas for existing MCP configs but execute on Colab runtimes/sessions.
# ``sandbox_id`` may be a Colab resource name (``runtimes/{id}`` or
# ``runtimes/{id}/sessions/{id}``); any other value (e.g. an old CodeSandbox
# profile ID) is ignored and the default runtime/session is resolved instead.

_SANDBOX_REMAP_NOTE = (
    "CodeSandbox retired: this sandbox tool is backed by Google Colab "
    "runtimes/sessions. Prefer the colab_* tools on /Collab/MCP."
)


def _colab_payload(result: Any) -> dict[str, Any]:
    """Extract the structured payload from any Colab tool-result layering."""

    def _search(node: Any) -> dict[str, Any]:
        if not isinstance(node, dict):
            return {}
        structured = node.get("structuredContent")
        if isinstance(structured, dict) and structured:
            return structured
        nested = node.get("result")
        if isinstance(nested, dict):
            found = _search(nested)
            if found:
                return found
        content = node.get("content")
        if isinstance(content, list) and content and isinstance(content[0], dict):
            text = str(content[0].get("text") or "")
            try:
                parsed = json.loads(text)
            except ValueError:
                return {"text": text} if text else {}
            if isinstance(parsed, dict):
                return _search(parsed) or parsed
            return {"text": str(parsed)}
        raw = node.get("raw")
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError:
                return {}
            if isinstance(parsed, dict):
                return _search(parsed) or parsed
        return {}

    if isinstance(result, dict) and "result" not in result and "structuredContent" not in result:
        # Advanced Colab helpers return plain payload dicts already.
        return result
    return _search(result)


def _is_session_resource(value: str) -> bool:
    return value.startswith("runtimes/") and "/sessions/" in value


def _is_runtime_resource(value: str) -> bool:
    return value.startswith("runtimes/") and "/sessions/" not in value


async def _colab_integration(db: AsyncSession, integration: Integration) -> Integration:
    row = await db.scalar(
        select(Integration).where(
            Integration.project_id == integration.project_id,
            Integration.key == "colab_gpu",
        )
    )
    if row is None or not row.enabled:
        raise AppError(
            "Google Colab integration is not enabled for this project. Connect "
            "Google in the AgentMesh console, then retry.",
            status_code=409,
            code="colab_not_configured",
        )
    return row


async def _colab_call(
    db: AsyncSession, colab_integration: Integration, tool_name: str, arguments: dict[str, Any]
) -> Any:
    return await call_colab_tool(
        colab_integration,
        tool_name,
        arguments,
        db=db,
        request_base_url=settings.public_base_url or "",
    )


async def _list_runtime_names(db: AsyncSession, colab_integration: Integration) -> list[str]:
    payload = _colab_payload(await _colab_call(db, colab_integration, "list_runtimes", {}))
    names: list[str] = []
    items = payload.get("runtimes") or payload.get("runtime") or []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
            elif isinstance(item, str):
                names.append(item)
    return names


async def _create_runtime(db: AsyncSession, colab_integration: Integration) -> str:
    result = await _colab_call(
        db,
        colab_integration,
        "create_runtime",
        {
            "runtime": {
                "runtimeSpec": {
                    "variant": "VARIANT_CPU",
                    "accelerator": "NONE",
                    "shape": "SHAPE_STANDARD",
                }
            },
            "requestId": str(uuid.uuid4()),
        },
    )
    name = _colab_payload(result).get("name")
    if not isinstance(name, str) or not name:
        raise AppError(
            "Colab did not return a runtime name.", status_code=502, code="colab_runtime_failed"
        )
    return name


async def _create_session(
    db: AsyncSession, colab_integration: Integration, runtime_name: str
) -> str:
    result = await _colab_call(
        db, colab_integration, "create_session", {"parent": runtime_name}
    )
    name = _colab_payload(result).get("name")
    if not isinstance(name, str) or not name:
        raise AppError(
            "Colab did not return a session name.", status_code=502, code="colab_session_failed"
        )
    return name


async def _ensure_runtime(
    db: AsyncSession, colab_integration: Integration, preferred: str
) -> str:
    if _is_runtime_resource(preferred):
        return preferred
    if _is_session_resource(preferred):
        return preferred.split("/sessions/")[0]
    names = await _list_runtime_names(db, colab_integration)
    if names:
        return names[0]
    return await _create_runtime(db, colab_integration)


async def _ensure_session(
    db: AsyncSession,
    colab_integration: Integration,
    preferred: str,
    *,
    reuse_existing: bool = True,
) -> tuple[str, str]:
    """Resolve (session, runtime), creating them on Colab when needed."""

    if _is_session_resource(preferred):
        return preferred, preferred.split("/sessions/")[0]
    runtime = await _ensure_runtime(db, colab_integration, preferred)
    if reuse_existing:
        payload = _colab_payload(
            await _colab_call(db, colab_integration, "list_sessions", {"parent": runtime})
        )
        sessions = payload.get("sessions") or payload.get("session") or []
        if isinstance(sessions, list):
            for item in sessions:
                if isinstance(item, dict) and isinstance(item.get("name"), str):
                    return item["name"], runtime
    return await _create_session(db, colab_integration, runtime), runtime


def _wrap_shell_command(
    command: str, cwd: str | None, env: dict[str, str], timeout_seconds: int
) -> str:
    """Wrap a shell command as Python that prints a JSON result marker."""

    return (
        "import json, os, subprocess\n"
        f"_cmd = {command!r}\n"
        f"_cwd = {cwd!r}\n"
        f"_env = {dict(env)!r}\n"
        f"_timeout = {int(timeout_seconds)!r}\n"
        "try:\n"
        "    _p = subprocess.run(_cmd, shell=True, cwd=_cwd or None, "
        "env={**os.environ, **_env}, capture_output=True, text=True, timeout=_timeout)\n"
        "    _out = {'exit_code': _p.returncode, 'stdout': _p.stdout, "
        "'stderr': _p.stderr, 'timed_out': False}\n"
        "except subprocess.TimeoutExpired as _e:\n"
        "    def _decode(v):\n"
        "        return v.decode('utf-8', 'replace') if isinstance(v, bytes) else (v or '')\n"
        "    _out = {'exit_code': -1, 'stdout': _decode(_e.stdout), "
        "'stderr': _decode(_e.stderr), 'timed_out': True}\n"
        "print('AGENTMESH_RESULT=' + json.dumps(_out))\n"
    )


def _parse_wrapped_stdout(stdout: str) -> dict[str, Any] | None:
    marker = "AGENTMESH_RESULT="
    index = stdout.rfind(marker)
    if index == -1:
        return None
    try:
        parsed = json.loads(stdout[index + len(marker) :].strip().splitlines()[0])
    except (ValueError, IndexError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def _exec_on_colab(
    db: AsyncSession,
    colab_integration: Integration,
    session: str,
    code: str,
    timeout_seconds: int,
) -> tuple[str, dict[str, Any]]:
    """Execute code in a Colab session; return (stdout, payload)."""

    result = await _colab_call(
        db,
        colab_integration,
        "execute_code",
        {"session": session, "code": code, "timeout_seconds": timeout_seconds},
    )
    payload = _colab_payload(result)
    return str(payload.get("stdout") or payload.get("text") or ""), payload


async def _sandbox_list(
    _name: str, _args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    colab_integration = await _colab_integration(db, integration)
    names = await _list_runtime_names(db, colab_integration)
    return {
        "sandboxes": [{"id": name, "name": name, "status": "active"} for name in names],
        "provider": "colab",
        "note": _SANDBOX_REMAP_NOTE,
    }


async def _sandbox_run(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    body = RunCommandRequest(**_without_sandbox_id(args))
    colab_integration = await _colab_integration(db, integration)
    session, _runtime = await _ensure_session(db, colab_integration, sandbox_id)
    code = (
        _wrap_shell_command(body.command, body.cwd, body.env, body.timeout_seconds)
        if body.mode == "shell"
        else body.command
    )
    started = time.perf_counter()
    stdout, _payload = await _exec_on_colab(
        db, colab_integration, session, code, body.timeout_seconds
    )
    duration_ms = int((time.perf_counter() - started) * 1000)
    parsed = _parse_wrapped_stdout(stdout) if body.mode == "shell" else None
    if parsed is not None:
        return {
            "sandbox_id": session,
            "task_id": None,
            "stdout": str(parsed.get("stdout") or ""),
            "stderr": str(parsed.get("stderr") or ""),
            "exit_code": int(parsed.get("exit_code") or 0),
            "timed_out": bool(parsed.get("timed_out")),
            "duration_ms": duration_ms,
            "woke": False,
            "provider": "colab",
            "note": _SANDBOX_REMAP_NOTE,
        }
    return {
        "sandbox_id": session,
        "task_id": None,
        "stdout": stdout,
        "stderr": "",
        "exit_code": 0,
        "timed_out": False,
        "duration_ms": duration_ms,
        "woke": False,
        "provider": "colab",
        "note": _SANDBOX_REMAP_NOTE,
    }


async def _sandbox_fs_read(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    body = FsReadRequest(**_without_sandbox_id(args))
    colab_integration = await _colab_integration(db, integration)
    session, _runtime = await _ensure_session(db, colab_integration, sandbox_id)
    # Inline download (db=None): fs_read semantics return content, not a dropzone ref.
    result = await call_colab_tool(
        colab_integration,
        "colab_download_file",
        {
            "name": session,
            "path": body.path,
            "encoding": body.encoding,
            "save_to_dropzone": False,
        },
    )
    payload = _colab_payload(result)
    content = str(payload.get("content") or "")
    raw_bytes = content.encode("utf-8", errors="replace")
    truncated = len(raw_bytes) > body.max_bytes
    if truncated:
        content = raw_bytes[: body.max_bytes].decode("utf-8", errors="replace")
    return {
        "sandbox_id": session,
        "task_id": None,
        "path": body.path,
        "content": content,
        "encoding": body.encoding,
        "size_bytes": int(payload.get("bytes") or len(raw_bytes)),
        "truncated": truncated,
        "provider": "colab",
        "note": _SANDBOX_REMAP_NOTE,
    }


async def _sandbox_fs_write(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    body = FsWriteRequest(**_without_sandbox_id(args))
    colab_integration = await _colab_integration(db, integration)
    session, _runtime = await _ensure_session(db, colab_integration, sandbox_id)
    upload_args: dict[str, Any] = {"name": session, "path": body.path, "format": body.encoding}
    if body.encoding == "base64":
        upload_args["content_base64"] = body.content
    else:
        upload_args["content"] = body.content
    result = await _colab_call(db, colab_integration, "colab_upload_file", upload_args)
    payload = _colab_payload(result)
    return {
        "sandbox_id": session,
        "task_id": None,
        "path": body.path,
        "bytes_written": int(payload.get("bytes_written") or len(body.content.encode())),
        "provider": "colab",
        "note": _SANDBOX_REMAP_NOTE,
    }


async def _sandbox_specs(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    colab_integration = await _colab_integration(db, integration)
    payload = _colab_payload(
        await _colab_call(db, colab_integration, "list_runtime_specs", {})
    )
    specs = payload.get("runtimeSpecs") or payload.get("runtime_specs") or []
    return {
        "sandbox_id": sandbox_id if _is_runtime_resource(sandbox_id) else "",
        "task_id": None,
        "cpu": {},
        "memory": {},
        "disk": {},
        "raw": json.dumps(specs, default=str)[:2000],
        "runtime_specs": specs,
        "provider": "colab",
        "note": _SANDBOX_REMAP_NOTE,
    }


async def _sandbox_status(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    colab_integration = await _colab_integration(db, integration)
    detail: str | None = None
    resolved = sandbox_id
    if _is_session_resource(sandbox_id):
        payload = _colab_payload(
            await _colab_call(
                db,
                colab_integration,
                "list_sessions",
                {"parent": sandbox_id.split("/sessions/")[0]},
            )
        )
        sessions = payload.get("sessions") or payload.get("session") or []
        names = [
            item.get("name")
            for item in sessions
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ] if isinstance(sessions, list) else []
        status = "active" if sandbox_id in names else "sleeping"
    elif _is_runtime_resource(sandbox_id):
        payload = _colab_payload(
            await _colab_call(db, colab_integration, "get_runtime", {"name": sandbox_id})
        )
        status = "active" if payload.get("name") == sandbox_id else "sleeping"
    else:
        names = await _list_runtime_names(db, colab_integration)
        status = "active" if names else "sleeping"
        resolved = names[0] if names else ""
        detail = "sandbox_id is not a Colab resource name; reporting the default runtime."
    return {
        "sandbox_id": resolved,
        "status": status,
        "detail": detail,
        "provider": "colab",
        "note": _SANDBOX_REMAP_NOTE,
    }


async def _sandbox_resume(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    colab_integration = await _colab_integration(db, integration)
    session, runtime = await _ensure_session(db, colab_integration, sandbox_id)
    return {
        "sandbox_id": session,
        "status": "active",
        "bootup_type": None,
        "resumed": True,
        "runtime": runtime,
        "provider": "colab",
        "note": _SANDBOX_REMAP_NOTE,
    }


async def _sandbox_hibernate(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    sandbox_id = _arg(args, "sandbox_id")
    colab_integration = await _colab_integration(db, integration)
    if _is_session_resource(sandbox_id):
        await _colab_call(db, colab_integration, "delete_session", {"name": sandbox_id})
        note = "Colab session deleted (kernel freed); runtime and files remain."
        return {"sandbox_id": sandbox_id, "status": "sleeping", "provider": "colab", "note": note}
    if _is_runtime_resource(sandbox_id):
        await _colab_call(
            db,
            colab_integration,
            "colab_stop_runtime",
            {"name": sandbox_id, "allowMissing": True},
        )
        note = "Colab runtime stopped; runtime files are lost (unlike CodeSandbox hibernate)."
        return {"sandbox_id": sandbox_id, "status": "sleeping", "provider": "colab", "note": note}
    return {
        "sandbox_id": sandbox_id,
        "status": "sleeping",
        "provider": "colab",
        "note": (
            "Nothing hibernated: pass a Colab runtime/session resource name "
            "(runtimes/...) as sandbox_id. " + _SANDBOX_REMAP_NOTE
        ),
    }


async def _orchestrate_parallel(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, integration: Integration
) -> Any:
    body = ParallelRequest(**args)
    colab_integration = await _colab_integration(db, integration)
    runtime = await _ensure_runtime(db, colab_integration, "")
    semaphore = asyncio.Semaphore(body.max_concurrency)

    async def _one(task: Any) -> dict[str, Any]:
        async with semaphore:
            preferred = task.sandbox_id if task.sandbox_id and _is_session_resource(task.sandbox_id) else ""
            try:
                session = preferred or await _create_session(db, colab_integration, runtime)
                if task.action == "run":
                    code = (
                        _wrap_shell_command(task.command or "", task.cwd, task.env, task.timeout_seconds)
                        if task.mode == "shell"
                        else (task.command or "")
                    )
                    stdout, _payload = await _exec_on_colab(
                        db, colab_integration, session, code, task.timeout_seconds
                    )
                    parsed = _parse_wrapped_stdout(stdout) if task.mode == "shell" else None
                    result: dict[str, Any] = (
                        {
                            "stdout": str(parsed.get("stdout") or ""),
                            "stderr": str(parsed.get("stderr") or ""),
                            "exit_code": int(parsed.get("exit_code") or 0),
                            "timed_out": bool(parsed.get("timed_out")),
                        }
                        if parsed is not None
                        else {"stdout": stdout, "stderr": "", "exit_code": 0, "timed_out": False}
                    )
                elif task.action == "fs_write":
                    upload_args: dict[str, Any] = {
                        "name": session,
                        "path": task.path or "",
                        "format": task.encoding,
                    }
                    if task.encoding == "base64":
                        upload_args["content_base64"] = task.content or ""
                    else:
                        upload_args["content"] = task.content or ""
                    uploaded = _colab_payload(
                        await _colab_call(db, colab_integration, "colab_upload_file", upload_args)
                    )
                    result = {
                        "path": task.path or "",
                        "bytes_written": int(
                            uploaded.get("bytes_written") or len((task.content or "").encode())
                        ),
                    }
                elif task.action == "fs_read":
                    downloaded = _colab_payload(
                        await call_colab_tool(
                            colab_integration,
                            "colab_download_file",
                            {
                                "name": session,
                                "path": task.path or "",
                                "encoding": task.encoding,
                                "save_to_dropzone": False,
                            },
                        )
                    )
                    result = {
                        "path": task.path or "",
                        "content": str(downloaded.get("content") or ""),
                        "encoding": task.encoding,
                    }
                elif task.action == "specs":
                    payload = _colab_payload(
                        await _colab_call(db, colab_integration, "list_runtime_specs", {})
                    )
                    result = {"runtime_specs": payload.get("runtimeSpecs") or []}
                else:  # pragma: no cover - schema restricts actions
                    result = {"error": f"Unsupported action: {task.action}"}
                return {
                    "name": task.name,
                    "sandbox_id": session,
                    "action": task.action,
                    "status": "success",
                    "result": result,
                }
            except Exception as exc:  # per-task isolation: one failure must not fail the batch
                return {
                    "name": task.name,
                    "sandbox_id": preferred or None,
                    "action": task.action,
                    "status": "error",
                    "error": str(getattr(exc, "message", exc)),
                }

    results = await asyncio.gather(*[_one(task) for task in body.tasks])
    return {
        "results": list(results),
        "provider": "colab",
        "note": (
            _SANDBOX_REMAP_NOTE
            + " strategy/sandbox_ids (CodeSandbox profiles) are ignored; each task "
            "runs in its own Colab session on one runtime."
        ),
    }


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
    # Advanced server-side file management (compact payloads for clients
    # with small tool limits, e.g. Gemini ~10 MB per call).
    "colab_list_files": _colab_tool,
    "colab_file_info": _colab_tool,
    "colab_read_range": _colab_tool,
    "colab_write_chunk": _colab_tool,
    "colab_manage_file": _colab_tool,
    "colab_grep_files": _colab_tool,
    "colab_zip_files": _colab_tool,
    "colab_unzip_file": _colab_tool,
    "colab_system_info": _colab_tool,
    "colab_run_file": _colab_tool,
    "colab_upload_file_to_dropzone": _colab_tool,
    "colab_fetch_url_to_dropzone": _colab_tool,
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
    record = await db.scalar(
        select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db))
    )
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


async def _artifact_multipart_create(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    """Start a direct multipart upload for very large files (compact JSON only)."""

    filename = _arg(args, "filename")
    content_type = safe_content_type(str(args.get("content_type") or "application/octet-stream"))
    expires_in = str(args.get("expires_in") or "7d")
    try:
        expires_at = resolve_file_expiry(expires_in, default_days=settings.file_ttl_days)
    except ValueError as exc:
        raise _RpcError(INVALID_PARAMS, str(exc))
    raw_size = args.get("size_bytes")
    size = int(raw_size) if isinstance(raw_size, (int, float)) and raw_size is not None else 0
    if size > settings.max_upload_bytes:
        raise _RpcError(INVALID_PARAMS, f"size_bytes exceeds {settings.max_upload_bytes} limit")
    min_part = 5 * 1024 * 1024
    try:
        part_size = int(args.get("part_size_bytes") or 8 * min_part)
    except (TypeError, ValueError):
        raise _RpcError(INVALID_PARAMS, "part_size_bytes must be an integer") from None
    if part_size < min_part:
        raise _RpcError(INVALID_PARAMS, f"part_size_bytes must be at least {min_part} (S3 minimum)")
    if size > 0:
        part_count = -(-size // part_size)
        if part_count > 1000:
            part_size = -(-size // 1000)
            part_size = -(-part_size // (1024 * 1024)) * 1024 * 1024
            part_count = -(-size // part_size)
    else:
        try:
            part_count = int(args.get("part_count") or 1)
        except (TypeError, ValueError):
            raise _RpcError(INVALID_PARAMS, "part_count must be an integer") from None
        part_count = max(1, min(part_count, 1000))
    token = make_token()
    original_name = safe_original_name(filename)
    stored_name = make_stored_name(original_name, token)
    try:
        init = s3_multipart_init(stored_name, content_type)
        parts = [
            {"part_number": n, "url": s3_multipart_part_url(stored_name, init["upload_id"], n)}
            for n in range(1, part_count + 1)
        ]
    except Exception as exc:
        raise _RpcError(APP_ERROR, f"Multipart upload unavailable: {exc}") from exc
    record = AgentFile(
        project_id=get_project_id(db),
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=content_type,
        size_bytes=size,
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
        "token": token,
        "artifact_id": token,
        "upload_id": init["upload_id"],
        "key": stored_name,
        "filename": original_name,
        "part_size_bytes": part_size,
        "parts": parts,
        "download_url": download_url,
        "expires_at": iso_utc(record.expires_at) or "",
        "note": "PUT each part's bytes to its URL from Colab (collect ETag response headers), then call artifact_multipart_complete with the parts list.",
    }


async def _artifact_multipart_complete(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    token = _arg(args, "token")
    upload_id = str(args.get("upload_id") or "").strip()
    if not upload_id:
        raise _RpcError(INVALID_PARAMS, "upload_id is required.")
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db)))
    if record is None:
        raise _RpcError(INVALID_PARAMS, "Artifact token not found.")
    raw_parts = args.get("parts")
    if not isinstance(raw_parts, list) or not raw_parts:
        raise _RpcError(INVALID_PARAMS, "parts must be a non-empty list.")
    parts: list[dict[str, Any]] = []
    for item in raw_parts:
        if not isinstance(item, dict):
            raise _RpcError(INVALID_PARAMS, "Each part must be an object with part_number and etag.")
        try:
            part_number = int(item.get("part_number") or item.get("PartNumber") or 0)
        except (TypeError, ValueError):
            raise _RpcError(INVALID_PARAMS, "part_number must be an integer.") from None
        etag = str(item.get("etag") or item.get("ETag") or "").strip()
        if part_number < 1 or not etag:
            raise _RpcError(INVALID_PARAMS, "Each part needs part_number >= 1 and an etag.")
        parts.append({"PartNumber": part_number, "ETag": etag})
    parts.sort(key=lambda p: p["PartNumber"])
    try:
        result = s3_multipart_complete(record.stored_name, upload_id, parts)
    except Exception as exc:
        raise _RpcError(APP_ERROR, f"Multipart complete failed: {exc}") from exc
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
        "token": record.token,
        "artifact_id": record.token,
        "filename": record.original_name,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "download_url": download_url,
        "expires_at": iso_utc(record.expires_at) or "",
        "etag": result.get("etag", ""),
    }


async def _artifact_multipart_abort(
    _name: str, args: dict[str, Any], db: AsyncSession, _bridge: BridgeClient, _integration: Integration
) -> Any:
    token = _arg(args, "token")
    upload_id = str(args.get("upload_id") or "").strip()
    if not upload_id:
        raise _RpcError(INVALID_PARAMS, "upload_id is required.")
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db)))
    if record is None:
        raise _RpcError(INVALID_PARAMS, "Artifact token not found.")
    try:
        s3_multipart_abort(record.stored_name, upload_id)
    except Exception:
        pass
    await delete_agent_file(db, record)
    return {"ok": True, "aborted": True, "token": token}


ARTIFACT_TOOL_NAMES: dict[str, ToolHandler] = {
    "artifact_upload_init": _artifact_upload_init,
    "artifact_upload_complete": _artifact_upload_complete,
    "artifact_get_download_url": _artifact_get_download_url,
    "artifact_multipart_create": _artifact_multipart_create,
    "artifact_multipart_complete": _artifact_multipart_complete,
    "artifact_multipart_abort": _artifact_multipart_abort,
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


def _protocol_shortcut(body: JsonRpcRequest) -> dict[str, Any] | None:
    """Handle methods that must not be gated by integration state.

    Notifications carry no id and must never receive a JSON-RPC error, even
    when the integration is disabled. ``ping`` is part of the MCP lifecycle.
    """

    if body.method.startswith("notifications/"):
        return {}
    if body.method == "ping":
        return _result_response(body.id, {})
    return None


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
    shortcut = _protocol_shortcut(body)
    if shortcut is not None:
        return shortcut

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
    shortcut = _protocol_shortcut(body)
    if shortcut is not None:
        return shortcut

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
