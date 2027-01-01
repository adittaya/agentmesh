"""Colab MCP tool execution endpoints (website-managed, server-side authorized)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.security import require_api_scope
from app.services.accounts import is_tool_enabled
from app.services.colab import call_colab_tool
from app.services.integrations import get_integration

router = APIRouter(
    prefix="/api/v1/integrations/colab",
    tags=["Colab GPU"],
    dependencies=[Depends(require_api_scope("colab"))],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]


class ToolCallRequest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)


COLAB_TOOLS = {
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
    "colab_get_subscription",
    "colab_run_parallel",
    "colab_execute_script",
    "colab_download_file_to_dropzone",
    "colab_upload_file_from_url",
}


async def _run_tool(db: AsyncSession, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    integration = await get_integration(db, "colab_gpu")
    if integration is None:
        raise HTTPException(status_code=404, detail="Colab integration not found.")
    if not await is_tool_enabled(db, "colab_gpu", tool_name):
        raise HTTPException(status_code=403, detail=f"Colab tool '{tool_name}' is disabled in MCP Connections.")
    try:
        result = await call_colab_tool(integration, tool_name, arguments, db=db)
    except Exception as exc:
        from app.services.integrations import record_integration_result
        await record_integration_result(db, "colab_gpu", ok=False, message=str(exc))
        raise
    from app.services.integrations import record_integration_result
    await record_integration_result(db, "colab_gpu", ok=True, message=None, details={"last_tool": tool_name})
    return result


@router.post("/tools/{tool_name}")
async def execute_colab_tool(tool_name: str, body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    if tool_name not in COLAB_TOOLS:
        raise HTTPException(status_code=404, detail=f"Unknown Colab tool: {tool_name}")
    return await _run_tool(db, tool_name, body.arguments)


# Convenience endpoints matching the requested tool names.
@router.post("/start-runtime")
async def colab_start_runtime(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_start_runtime", body.arguments)

@router.post("/list-runtimes")
async def colab_list_runtimes(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_list_runtimes", body.arguments)

@router.post("/get-runtime")
async def colab_get_runtime(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_get_runtime", body.arguments)

@router.post("/check-gpu")
async def colab_check_gpu(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_check_gpu", body.arguments)

@router.post("/create-session")
async def colab_create_session(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_create_session", body.arguments)

@router.post("/execute-code")
async def colab_execute_code(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_execute_code", body.arguments)

@router.post("/get-execution")
async def colab_get_execution(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_get_execution", body.arguments)

@router.post("/install-packages")
async def colab_install_packages(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_install_packages", body.arguments)

@router.post("/upload-file")
async def colab_upload_file(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_upload_file", body.arguments)

@router.post("/download-file")
async def colab_download_file(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_download_file", body.arguments)

@router.post("/list-sessions")
async def colab_list_sessions(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_list_sessions", body.arguments)

@router.post("/delete-session")
async def colab_delete_session(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_delete_session", body.arguments)

@router.post("/stop-runtime")
async def colab_stop_runtime(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_stop_runtime", body.arguments)

@router.post("/get-subscription")
async def colab_get_subscription(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_get_subscription", body.arguments)

@router.post("/run-parallel")
async def colab_run_parallel(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_run_parallel", body.arguments)

@router.post("/execute-script")
async def colab_execute_script(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_execute_script", body.arguments)

@router.post("/download-file-to-dropzone")
async def colab_download_file_to_dropzone(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_download_file_to_dropzone", body.arguments)

@router.post("/upload-file-from-url")
async def colab_upload_file_from_url(body: ToolCallRequest, db: DbDep) -> dict[str, Any]:
    return await _run_tool(db, "colab_upload_file_from_url", body.arguments)


class JobStatus(BaseModel):
    job_id: str
    status: str


@router.get("/jobs/{job_id}", response_model=JobStatus)
async def colab_job_status(job_id: str, db: DbDep) -> dict[str, Any]:
    """Public job-status polling for background Colab tool calls.

    This deployment has no persistent Colab job backend, so every job id
    reports ``not_found``. The route is registered so public MCP clients
    (and the Pages worker proxy at /api/v1/colab/jobs/{id}) no longer hit
    a missing route.
    """
    return {"job_id": job_id, "status": "not_found"}


@router.post("/jobs/{job_id}", response_model=JobStatus)
async def colab_job_status_post(job_id: str, db: DbDep) -> dict[str, Any]:
    return await colab_job_status(job_id, db)
