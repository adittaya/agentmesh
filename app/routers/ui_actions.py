"""Session-authenticated JSON actions for the management UI.

The browser never holds a plaintext API key. These endpoints reuse the exact
same handlers as the machine-facing APIs, but authenticate with the website
session and require CSRF. Project scoping, tool permissions, approval gates and
error envelopes are therefore identical to the documented API surface.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features.packages import service as package_service
from app.features.packages.schemas import (
    DownloadPackageRequest,
    GetPackageStatusRequest,
    InstallPackageRequest,
    ResolveDependenciesRequest,
)
from app.routers import api as api_router
from app.routers import colab as colab_router
from app.routers import github_mcp as github_router
from app.routers import orchestrate as orchestrate_router
from app.routers import universal_api as universal_router
from app.schemas import (
    FsReadRequest,
    FsWriteRequest,
    ParallelRequest,
    RunCommandRequest,
)
from app.security import require_site_auth, validate_csrf
from app.services.bridge import BridgeClient, get_bridge_client

router = APIRouter(
    prefix="/ui",
    include_in_schema=False,
    dependencies=[Depends(require_site_auth)],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]
BridgeDep = Annotated[BridgeClient, Depends(get_bridge_client)]


async def verify_ui_csrf(
    request: Request,
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> None:
    """JSON mutations must carry the session CSRF token from the page meta tag."""

    if not validate_csrf(request, x_csrf_token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token. Reload the page and try again.")


class ToolCallBody(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolPermissionBody(BaseModel):
    integration: str = Field(..., min_length=1, max_length=80)
    tool: str = Field(..., min_length=1, max_length=160)
    enabled: bool


@router.post("/tools/permission", dependencies=[Depends(verify_ui_csrf)])
async def ui_set_tool_permission(body: ToolPermissionBody, db: DbDep) -> dict[str, Any]:
    """Toggle one MCP tool for the active project using the existing service."""

    from app.services.accounts import set_tool_permission

    await set_tool_permission(db, body.integration, body.tool, body.enabled)
    return {
        "integration": body.integration,
        "tool": body.tool,
        "enabled": body.enabled,
    }


# ── Sandbox execution workspace ─────────────────────────────────────────────

@router.post("/sandbox/{sandbox_id}/run", dependencies=[Depends(verify_ui_csrf)])
async def ui_run_command(
    sandbox_id: str,
    body: RunCommandRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """Run shell/Python in a sandbox. A non-zero exit is still HTTP 200."""

    data = await api_router.run_command(sandbox_id, body, db, bridge)
    return data.model_dump()


@router.post("/sandbox/{sandbox_id}/fs/write", dependencies=[Depends(verify_ui_csrf)])
async def ui_write_file(
    sandbox_id: str,
    body: FsWriteRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    data = await api_router.write_file(sandbox_id, body, db, bridge)
    return data.model_dump()


@router.post("/sandbox/{sandbox_id}/fs/read", dependencies=[Depends(verify_ui_csrf)])
async def ui_read_file(
    sandbox_id: str,
    body: FsReadRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    data = await api_router.read_file(sandbox_id, body, db, bridge)
    return data.model_dump()


@router.post("/sandbox/{sandbox_id}/specs", dependencies=[Depends(verify_ui_csrf)])
async def ui_specs(
    sandbox_id: str,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    data = await api_router.get_specs(sandbox_id, db, bridge)
    return data.model_dump()


@router.post("/sandbox/{sandbox_id}/status", dependencies=[Depends(verify_ui_csrf)])
async def ui_status(
    sandbox_id: str,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    data = await api_router.get_status(sandbox_id, db, bridge)
    return data.model_dump()


@router.post("/sandbox/{sandbox_id}/resume", dependencies=[Depends(verify_ui_csrf)])
async def ui_resume(
    sandbox_id: str,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    data = await api_router.resume_sandbox(sandbox_id, db, bridge)
    return data.model_dump()


@router.post("/sandbox/{sandbox_id}/hibernate", dependencies=[Depends(verify_ui_csrf)])
async def ui_hibernate(
    sandbox_id: str,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    data = await api_router.hibernate_sandbox(sandbox_id, db, bridge)
    return data.model_dump()


# ── Parallel orchestration ──────────────────────────────────────────────────

@router.post("/orchestrate/parallel", dependencies=[Depends(verify_ui_csrf)])
async def ui_orchestrate(
    body: ParallelRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    result = await orchestrate_router.orchestrate_parallel(body, db, bridge)
    return result.model_dump(mode="json")


# ── Integration tool workspaces ─────────────────────────────────────────────

class NamedToolCallBody(BaseModel):
    tool: str = Field(..., min_length=1, max_length=160)
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post("/colab/call", dependencies=[Depends(verify_ui_csrf)])
async def ui_colab_call(body: NamedToolCallBody, db: DbDep) -> dict[str, Any]:
    if body.tool not in colab_router.COLAB_TOOLS:
        raise HTTPException(status_code=404, detail=f"Unknown Colab tool: {body.tool}")
    return await colab_router._run_tool(db, body.tool, body.arguments)


@router.post("/github/call", dependencies=[Depends(verify_ui_csrf)])
async def ui_github_call(body: NamedToolCallBody, db: DbDep) -> dict[str, Any]:
    return await github_router._execute(db, body.tool, body.arguments)


@router.post("/colab/{tool_name}", dependencies=[Depends(verify_ui_csrf)])
async def ui_colab_tool(
    tool_name: str,
    body: ToolCallBody,
    db: DbDep,
) -> dict[str, Any]:
    if tool_name not in colab_router.COLAB_TOOLS:
        raise HTTPException(status_code=404, detail=f"Unknown Colab tool: {tool_name}")
    return await colab_router._run_tool(db, tool_name, body.arguments)


@router.post("/github/{tool_name}", dependencies=[Depends(verify_ui_csrf)])
async def ui_github_tool(
    tool_name: str,
    body: ToolCallBody,
    db: DbDep,
) -> dict[str, Any]:
    return await github_router._execute(db, tool_name, body.arguments)


@router.post("/universal-api/list", dependencies=[Depends(verify_ui_csrf)])
async def ui_universal_endpoints(db: DbDep) -> dict[str, Any]:
    return await universal_router.list_configured_endpoints(db)


@router.post("/universal-api/call", dependencies=[Depends(verify_ui_csrf)])
async def ui_universal_call(
    body: universal_router.ApiCallRequest,
    db: DbDep,
) -> dict[str, Any]:
    return await universal_router.execute_api_call(body, db)


@router.post("/universal-api/health", dependencies=[Depends(verify_ui_csrf)])
async def ui_universal_health(
    body: universal_router.ApiCallRequest,
    db: DbDep,
) -> dict[str, Any]:
    return await universal_router.health_check(body, db)


# ── Package installation workflow ───────────────────────────────────────────

@router.post("/packages/resolve", dependencies=[Depends(verify_ui_csrf)])
async def ui_package_resolve(
    body: ResolveDependenciesRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    return await package_service.resolve_dependencies(db, bridge, body)


@router.post("/packages/download", dependencies=[Depends(verify_ui_csrf)])
async def ui_package_download(
    body: DownloadPackageRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    return await package_service.download_package(db, bridge, body)


@router.post("/packages/install", dependencies=[Depends(verify_ui_csrf)])
async def ui_package_install(
    body: InstallPackageRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    return await package_service.install_package(db, bridge, body)


@router.post("/packages/status", dependencies=[Depends(verify_ui_csrf)])
async def ui_package_status(
    body: GetPackageStatusRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    return await package_service.get_package_status(db, bridge, body)


@router.post("/packages/plans", dependencies=[Depends(verify_ui_csrf)])
async def ui_package_plans(db: DbDep) -> dict[str, Any]:
    return await package_service.list_plans(db)


# ── MCP tool catalogue ──────────────────────────────────────────────────────

class McpCallBody(BaseModel):
    endpoint_key: str = Field(..., min_length=1, max_length=80)
    name: str = Field(..., min_length=1, max_length=160)
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post("/mcp/call", dependencies=[Depends(verify_ui_csrf)])
async def ui_mcp_call_named(
    body: McpCallBody,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    from app.routers.mcp_public import ENDPOINTS, JsonRpcRequest, _dispatch, _dispatch_universal

    if body.endpoint_key != "/MCP" and body.endpoint_key not in ENDPOINTS:
        raise HTTPException(status_code=404, detail=f"Unknown MCP endpoint: {body.endpoint_key}")
    request = JsonRpcRequest(
        jsonrpc="2.0",
        id="ui-call",
        method="tools/call",
        params={"name": body.name, "arguments": body.arguments},
    )
    if body.endpoint_key == "/MCP":
        return await _dispatch_universal(request, db, bridge)
    return await _dispatch(ENDPOINTS[body.endpoint_key], request, db, bridge)


@router.post("/mcp/{endpoint_key}/tools", dependencies=[Depends(verify_ui_csrf)])
async def ui_mcp_tools(
    endpoint_key: str,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """List the tools an MCP endpoint actually exposes for this project."""

    from app.routers.mcp_public import ENDPOINTS, JsonRpcRequest, _dispatch

    endpoint = ENDPOINTS.get(endpoint_key)
    if endpoint is None:
        raise HTTPException(status_code=404, detail=f"Unknown MCP endpoint: {endpoint_key}")
    request = JsonRpcRequest(jsonrpc="2.0", id="ui-tools", method="tools/list", params=None)
    return await _dispatch(endpoint, request, db, bridge)


@router.post("/mcp/{endpoint_key}/call", dependencies=[Depends(verify_ui_csrf)])
async def ui_mcp_call(
    endpoint_key: str,
    body: dict[str, Any],
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """Call one tool through the same JSON-RPC dispatcher as /MCP."""

    from app.routers.mcp_public import ENDPOINTS, JsonRpcRequest, _dispatch, _dispatch_universal

    if endpoint_key not in ENDPOINTS:
        raise HTTPException(status_code=404, detail=f"Unknown MCP endpoint: {endpoint_key}")
    name = body.get("name")
    arguments = body.get("arguments") or {}
    if not isinstance(name, str) or not name or not isinstance(arguments, dict):
        raise HTTPException(status_code=422, detail="'name' and an object 'arguments' are required")
    request = JsonRpcRequest(
        jsonrpc="2.0",
        id="ui-call",
        method="tools/call",
        params={"name": name, "arguments": arguments},
    )
    if endpoint_key == "/MCP":
        return await _dispatch_universal(request, db, bridge)
    return await _dispatch(ENDPOINTS[endpoint_key], request, db, bridge)
