"""GitHub MCP tool execution endpoints (server-side authorized)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.security import require_api_scope, require_api_token
from app.services.github_mcp import call_github_mcp
from app.services.integrations import get_integration

router = APIRouter(
    prefix="/api/v1/integrations/github-mcp",
    tags=["GitHub MCP"],
    dependencies=[Depends(require_api_scope("github_mcp"))],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]


class ToolCallRequest(BaseModel):
    tool: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post("/tools/{tool_name}")
async def execute_github_tool(tool_name: str, body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    integration = await get_integration(db, "github_mcp")
    if integration is None:
        raise HTTPException(status_code=404, detail="GitHub MCP integration not found.")
    try:
        result = await call_github_mcp(integration, tool_name, body.arguments)
    except Exception as exc:
        from app.services.integrations import record_integration_result
        await record_integration_result(db, "github_mcp", ok=False, message=str(exc))
        raise
    from app.services.integrations import record_integration_result
    await record_integration_result(db, "github_mcp", ok=True, details={"last_tool": tool_name})
    return result


@router.post("/call")
async def execute_github_call(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    if not body.tool:
        raise HTTPException(status_code=422, detail="tool is required")
    integration = await get_integration(db, "github_mcp")
    if integration is None:
        raise HTTPException(status_code=404, detail="GitHub MCP integration not found.")
    try:
        result = await call_github_mcp(integration, body.tool, body.arguments)
    except Exception as exc:
        from app.services.integrations import record_integration_result
        await record_integration_result(db, "github_mcp", ok=False, message=str(exc))
        raise
    from app.services.integrations import record_integration_result
    await record_integration_result(db, "github_mcp", ok=True, details={"last_tool": body.tool})
    return result
