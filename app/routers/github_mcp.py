"""GitHub MCP tool execution endpoints (server-side authorized)."""

from __future__ import annotations

import copy
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import Integration
from app.security import decrypt_secret, encrypt_secret, require_api_scope
from app.services.accounts import is_tool_enabled, resolve_active_token
from app.services.github_catalog import github_catalog_tools
from app.services.github_mcp import call_github_mcp
from app.services.github_rest import call_github_rest_tool
from app.services.integrations import get_integration, record_integration_result
from app.services.mcp_gateway import load_config

router = APIRouter(
    prefix="/api/v1/integrations/github-mcp",
    tags=["GitHub MCP"],
    dependencies=[Depends(require_api_scope("github_mcp"))],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]


async def _require_tool(db: AsyncSession, tool_name: str) -> None:
    if not await is_tool_enabled(db, "github_mcp", tool_name):
        raise HTTPException(
            status_code=403,
            detail=f"GitHub tool '{tool_name}' is disabled in MCP Connections.",
        )


class ToolCallRequest(BaseModel):
    tool: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)


_REST_GITHUB_TOOLS = {
    str(item["name"]) for item in github_catalog_tools() if item.get("toolset") == "files_and_packages"
}


async def _effective_integration(db: AsyncSession, integration: Integration) -> Integration:
    """Apply the active website connection without losing website tool settings."""

    token, connection = await resolve_active_token(db, "github")
    if not token or connection is None:
        return integration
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


async def _execute(db: AsyncSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    integration = await get_integration(db, "github_mcp")
    if integration is None:
        raise HTTPException(status_code=404, detail="GitHub MCP integration not found.")
    await _require_tool(db, name)
    effective = await _effective_integration(db, integration)
    try:
        if name in _REST_GITHUB_TOOLS:
            result = await call_github_rest_tool(name, arguments, db, effective)
        else:
            result = await call_github_mcp(effective, name, arguments)
    except Exception as exc:
        await record_integration_result(db, "github_mcp", ok=False, message=str(exc))
        raise
    await record_integration_result(db, "github_mcp", ok=True, details={"last_tool": name})
    return result


@router.post("/tools/{tool_name}")
async def execute_github_tool(tool_name: str, body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _execute(db, tool_name, body.arguments)


@router.post("/call")
async def execute_github_call(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    if not body.tool:
        raise HTTPException(status_code=422, detail="tool is required")
    return await _execute(db, body.tool, body.arguments)
