"""Universal API Bridge endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.security import require_api_scope
from app.services.accounts import is_tool_enabled
from app.services.integrations import get_integration, mask_config
from app.services.mcp_gateway import call_configured_api, load_config, require_enabled

router = APIRouter(
    prefix="/api/v1/integrations/universal-api",
    tags=["Universal API Bridge"],
    dependencies=[Depends(require_api_scope("universal_api"))],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]


async def _require_tool(db: AsyncSession, tool_name: str) -> None:
    if not await is_tool_enabled(db, "universal_api", tool_name):
        raise HTTPException(
            status_code=403,
            detail=f"Universal API tool '{tool_name}' is disabled in MCP Connections.",
        )


class ApiCallRequest(BaseModel):
    endpoint_name: str | None = None
    method: str | None = None
    path: str | None = None
    query: dict[str, Any] | None = None
    headers: dict[str, str] | None = None
    body: Any = None


@router.get("/endpoints")
async def list_configured_endpoints(db: DbDep) -> dict[str, Any]:
    integration = require_enabled(await get_integration(db, "universal_api"), "Universal API Bridge")
    await _require_tool(db, "api_list_endpoints")
    config = load_config(integration)
    endpoints = config.get("endpoints") or []
    if isinstance(endpoints, dict):
        items = [{"name": k, **(v if isinstance(v, dict) else {})} for k, v in endpoints.items()]
    elif isinstance(endpoints, list):
        items = [v for v in endpoints if isinstance(v, dict)]
    else:
        items = []
    return {
        "integration": integration.key,
        "base_url": mask_config({"base_url": config.get("base_url")}).get("base_url"),
        "endpoints": [mask_config(item) for item in items],
    }


@router.post("/call")
async def execute_api_call(body: ApiCallRequest, db: DbDep) -> dict[str, Any]:
    integration = require_enabled(await get_integration(db, "universal_api"), "Universal API Bridge")
    await _require_tool(db, "api_call")
    try:
        result = await call_configured_api(
            integration,
            endpoint_name=body.endpoint_name,
            method=body.method,
            path=body.path,
            query=body.query,
            headers=body.headers,
            body=body.body,
        )
    except Exception as exc:
        from app.services.integrations import record_integration_result
        await record_integration_result(db, "universal_api", ok=False, message=str(exc))
        raise
    from app.services.integrations import record_integration_result
    await record_integration_result(db, "universal_api", ok=True, details={"last_call": body.endpoint_name or body.path or "custom"})
    return result


@router.post("/health")
async def health_check(body: ApiCallRequest, db: DbDep) -> dict[str, Any]:
    # Health check is a best-effort configured call (e.g. GET /health endpoint).
    integration = require_enabled(await get_integration(db, "universal_api"), "Universal API Bridge")
    await _require_tool(db, "api_health_check")
    req = body.model_dump(exclude_none=True)
    if not req.get("endpoint_name"):
        req.setdefault("method", "GET")
        req.setdefault("path", "/health")
    try:
        result = await call_configured_api(integration, **req)
    except Exception as exc:
        from app.services.integrations import record_integration_result
        await record_integration_result(db, "universal_api", ok=False, message=str(exc))
        raise
    from app.services.integrations import record_integration_result
    await record_integration_result(db, "universal_api", ok=True, details={"health_check": True})
    return {"healthy": True, **result}
