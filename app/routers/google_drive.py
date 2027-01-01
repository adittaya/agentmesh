"""Google Drive MCP tool execution endpoints (server-side authorized)."""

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
from app.services.google_drive import call_google_drive_tool, drive_catalog_tools
from app.services.integrations import get_integration, record_integration_result
from app.services.mcp_gateway import load_config

router = APIRouter(
    prefix="/api/v1/integrations/google-drive",
    tags=["Google Drive MCP"],
    dependencies=[Depends(require_api_scope("google_drive"))],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]

DRIVE_TOOLS = {str(item["name"]) for item in drive_catalog_tools()}


async def _require_tool(db: AsyncSession, tool_name: str) -> None:
    if not await is_tool_enabled(db, "google_drive", tool_name):
        raise HTTPException(
            status_code=403,
            detail=f"Drive tool '{tool_name}' is disabled in MCP Connections.",
        )


class ToolCallRequest(BaseModel):
    tool: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)


async def _effective_integration(db: AsyncSession, integration: Integration) -> Integration:
    """Apply the active website Google connection without losing tool settings."""

    token, connection = await resolve_active_token(db, "colab")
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
    integration = await get_integration(db, "google_drive")
    if integration is None:
        raise HTTPException(status_code=404, detail="Google Drive integration not found.")
    if name not in DRIVE_TOOLS:
        raise HTTPException(status_code=404, detail=f"Unknown Drive tool: {name}")
    await _require_tool(db, name)
    effective = await _effective_integration(db, integration)
    try:
        result = await call_google_drive_tool(effective, name, arguments)
    except Exception as exc:
        await record_integration_result(db, "google_drive", ok=False, message=str(exc))
        raise
    await record_integration_result(db, "google_drive", ok=True, details={"last_tool": name})
    return result


@router.post("/tools/{tool_name}")
async def execute_drive_tool(tool_name: str, body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _execute(db, tool_name, body.arguments)


@router.post("/call")
async def execute_drive_call(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    if not body.tool:
        raise HTTPException(status_code=422, detail="tool is required")
    return await _execute(db, body.tool, body.arguments)


class JobStatus(BaseModel):
    job_id: str
    status: str


@router.get("/jobs/{job_id}", response_model=JobStatus)
async def drive_job_status(job_id: str, db: DbDep) -> dict[str, Any]:
    """Public job-status polling for background Drive tool calls.

    This deployment has no persistent Drive job backend, so every job id
    reports ``not_found``. The route is registered so public MCP clients
    (and the Pages worker proxy at /api/v1/drive/jobs/{id}) no longer hit
    a missing route.
    """
    return {"job_id": job_id, "status": "not_found"}


@router.post("/jobs/{job_id}", response_model=JobStatus)
async def drive_job_status_post(job_id: str, db: DbDep) -> dict[str, Any]:
    return await drive_job_status(job_id, db)
