"""Google Drive MCP tool execution endpoints (server-side authorized)."""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_db
from app.models import Integration
from app.security import decrypt_secret, encrypt_secret, require_api_scope
from app.services.accounts import is_tool_enabled, resolve_active_token
from app.services.google_drive import call_google_drive_tool, drive_catalog_tools
from app.services.integrations import get_integration, record_integration_result
from app.services.job_store import drive_jobs, run_colab_job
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
    tool: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None


class JobCreateRequest(BaseModel):
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)


@router.post("/jobs/{job_id}", response_model=JobStatus)
async def drive_job_create(
    job_id: str,
    body: JobCreateRequest,
    db: DbDep,
) -> dict[str, Any]:
    """Create and queue a background Google Drive job.

    The job executes asynchronously. Poll GET /jobs/{job_id} for status.
    """
    if body.tool not in DRIVE_TOOLS:
        raise HTTPException(status_code=404, detail=f"Unknown Drive tool: {body.tool}")

    integration = await get_integration(db, "google_drive")
    if integration is None:
        raise HTTPException(status_code=404, detail="Google Drive integration not found.")
    await _require_tool(db, body.tool)

    existing = await drive_jobs.get(job_id)
    if existing is not None:
        return {
            "job_id": existing.job_id,
            "status": existing.status,
            "tool": existing.tool,
            "result": existing.result,
            "error": existing.error,
        }

    await drive_jobs.create(job_id=job_id, tool=body.tool, arguments=body.arguments)

    async def _execute(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        async with AsyncSessionLocal() as session:
            return await _execute(session, tool, args)

    asyncio.create_task(run_colab_job(drive_jobs, job_id, body.tool, body.arguments, _execute))

    return {
        "job_id": job_id,
        "status": "queued",
        "tool": body.tool,
        "result": None,
        "error": None,
    }


@router.get("/jobs/{job_id}", response_model=JobStatus)
async def drive_job_status(job_id: str) -> dict[str, Any]:
    """Return the status of a background Google Drive job."""
    job = await drive_jobs.get(job_id)
    if job is None:
        return {"job_id": job_id, "status": "not_found"}
    return {
        "job_id": job.job_id,
        "status": job.status,
        "tool": job.tool,
        "result": job.result,
        "error": job.error,
    }
