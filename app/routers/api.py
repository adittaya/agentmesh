"""Agent-facing sandbox execution API."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import SandboxProfile, TaskRun, utcnow
from app.schemas import (
    FsReadRequest,
    FsReadResponse,
    FsWriteRequest,
    FsWriteResponse,
    ResumeResponse,
    RunCommandRequest,
    RunCommandResponse,
    SandboxCreateRequest,
    SandboxListResponse,
    SandboxPublic,
    SpecsResponse,
    StatusResponse,
)
from app.security import encrypt_secret, require_api_token
from app.services.bridge import BridgeClient, get_bridge_client
from app.services.execution import (
    execute_tracked,
    get_profile_or_404,
    iso_utc,
    profile_public_dict,
)

router = APIRouter(
    prefix="/api/v1",
    tags=["Sandboxes"],
    dependencies=[Depends(require_api_token)],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]
BridgeDep = Annotated[BridgeClient, Depends(get_bridge_client)]


@router.get("/sandboxes", response_model=SandboxListResponse)
async def list_sandboxes(db: DbDep) -> SandboxListResponse:
    """Discover profile IDs that can be targeted by the other endpoints."""

    profiles = list(
        (await db.scalars(select(SandboxProfile).order_by(SandboxProfile.name))).all()
    )
    items: list[SandboxPublic] = []
    for profile in profiles:
        items.append(SandboxPublic(**await profile_public_dict(db, profile)))
    return SandboxListResponse(sandboxes=items)

    @router.post(
        "/run-with-key",
        response_model=RunCommandResponse,
        status_code=status.HTTP_200_OK,
    )
    async def run_command_with_key(
        body: RunCommandRequest,
        db: DbDep,
        bridge: BridgeDep,
    ) -> RunCommandResponse:
        """Run a command inside a sandbox created from a CodeSandbox API key.

        The CodeSandbox SDK will create a new sandbox using the supplied API key,
        execute the command, and return the result.

        This endpoint does not require a pre-created profile or sandbox ID.
        The key is used once and then discarded (the sandbox is short‑lived).
        """
        from fastapi import HTTPException
        if not body.api_key:
            raise HTTPException(status_code=400, detail="api_key is required")

        # Use the bridge to run the command with the API key.
        result = await bridge.run(
            api_key=body.api_key,
            sandbox_id="",  # empty → create new sandbox
            command=body.command,
            cwd=body.cwd,
        )

        # Persist a tiny task record for the dashboard (optional).
        task = TaskRun(
            status="success" if result["exit_code"] == 0 else "error",
            exit_code=result.get("exit_code"),
            stdout=result.get("stdout"),
            stderr=result.get("stderr"),
            duration_ms=result.get("duration_ms"),
            sandbox_profile_id=None,
        )
        db.add(task)
        try:
            await db.commit()
            await db.refresh(task)
        except Exception:
            await db.rollback()

        return RunCommandResponse(
            stdout=result.get("stdout", ""),
            stderr=result.get("stderr", ""),
            exit_code=result.get("exit_code", 1),
            duration_ms=result.get("duration_ms"),
            task_id=task.id,
        )



@router.post(
    "/sandboxes",
    response_model=SandboxPublic,
    status_code=status.HTTP_201_CREATED,
)
async def create_sandbox_profile(
    body: SandboxCreateRequest,
    db: DbDep,
) -> SandboxPublic:
    """Create a sandbox profile from a curl/agent request.

    This is the API equivalent of the dashboard form. The CodeSandbox API key is
    encrypted before it is stored and is never returned.
    """

    profile = SandboxProfile(
        name=body.name,
        csb_api_key=encrypt_secret(body.csb_api_key),
        csb_sandbox_id=body.csb_sandbox_id,
        status="active",
    )
    db.add(profile)
    await db.commit()
    await db.refresh(profile)
    return SandboxPublic(**await profile_public_dict(db, profile))


@router.delete("/sandboxes/{sandbox_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sandbox_profile(sandbox_id: str, db: DbDep) -> Response:
    """Remove a sandbox profile and its encrypted credential."""

    profile = await get_profile_or_404(db, sandbox_id)
    await db.delete(profile)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/sandbox/{sandbox_id}/run", response_model=RunCommandResponse)
async def run_command(
    sandbox_id: str,
    body: RunCommandRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> RunCommandResponse:
    """Run a shell command or Python snippet and return stdout/stderr.

    A non-zero exit code is returned with HTTP 200. Transport, auth and bridge
    failures are returned as errors in the standard JSON error envelope.
    """

    profile = await get_profile_or_404(db, sandbox_id)
    result, task = await execute_tracked(
        db,
        bridge,
        profile,
        kind="run",
        summary=body.command,
        operation=lambda api_key: bridge.run(
            api_key,
            profile.csb_sandbox_id,
            command=body.command,
            mode=body.mode,
            cwd=body.cwd,
            env=body.env,
            timeout_seconds=body.timeout_seconds,
        ),
    )
    return RunCommandResponse(
        sandbox_id=profile.id,
        task_id=task.id,
        stdout=str(result.get("stdout", "")),
        stderr=str(result.get("stderr", "")),
        exit_code=int(result.get("exit_code", 0)),
        timed_out=bool(result.get("timed_out", False)),
        duration_ms=int(result.get("duration_ms", 0)),
        woke=bool(result.get("woke", False)),
    )


@router.post("/sandbox/{sandbox_id}/fs/write", response_model=FsWriteResponse)
async def write_file(
    sandbox_id: str,
    body: FsWriteRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> FsWriteResponse:
    """Write text or base64-encoded binary content to a sandbox file."""

    profile = await get_profile_or_404(db, sandbox_id)
    result, task = await execute_tracked(
        db,
        bridge,
        profile,
        kind="fs_write",
        summary=body.path,
        operation=lambda api_key: bridge.write_file(
            api_key,
            profile.csb_sandbox_id,
            path=body.path,
            content=body.content,
            encoding=body.encoding,
            create_dirs=body.create_dirs,
            overwrite=body.overwrite,
        ),
    )
    return FsWriteResponse(
        sandbox_id=profile.id,
        task_id=task.id,
        path=str(result.get("path", body.path)),
        bytes_written=int(result.get("bytes_written", 0)),
        duration_ms=int(result.get("duration_ms", 0)),
        woke=bool(result.get("woke", False)),
    )


@router.post("/sandbox/{sandbox_id}/fs/read", response_model=FsReadResponse)
async def read_file(
    sandbox_id: str,
    body: FsReadRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> FsReadResponse:
    """Read a sandbox file, capped by the request's max_bytes."""

    profile = await get_profile_or_404(db, sandbox_id)
    result, task = await execute_tracked(
        db,
        bridge,
        profile,
        kind="fs_read",
        summary=body.path,
        operation=lambda api_key: bridge.read_file(
            api_key,
            profile.csb_sandbox_id,
            path=body.path,
            encoding=body.encoding,
            max_bytes=body.max_bytes,
        ),
    )
    return FsReadResponse(
        sandbox_id=profile.id,
        task_id=task.id,
        path=str(result.get("path", body.path)),
        content=str(result.get("content", "")),
        encoding=str(result.get("encoding", body.encoding)),
        size_bytes=int(result.get("size_bytes", 0)),
        truncated=bool(result.get("truncated", False)),
        duration_ms=int(result.get("duration_ms", 0)),
        woke=bool(result.get("woke", False)),
    )


@router.get("/sandbox/{sandbox_id}/specs", response_model=SpecsResponse)
async def get_specs(
    sandbox_id: str,
    db: DbDep,
    bridge: BridgeDep,
) -> SpecsResponse:
    """Return CPU, RAM and disk information gathered with nproc/free/df."""

    profile = await get_profile_or_404(db, sandbox_id)
    result, task = await execute_tracked(
        db,
        bridge,
        profile,
        kind="specs",
        summary="Collect CPU, memory and disk specs",
        operation=lambda api_key: bridge.specs(api_key, profile.csb_sandbox_id),
    )
    return SpecsResponse(
        sandbox_id=profile.id,
        task_id=task.id,
        cpu=result.get("cpu") or {},
        memory=result.get("memory") or {},
        disk=result.get("disk") or {},
        raw=str(result.get("raw", "")),
        duration_ms=int(result.get("duration_ms", 0)),
        woke=bool(result.get("woke", False)),
    )


@router.get("/sandbox/{sandbox_id}/status", response_model=StatusResponse)
async def get_status(sandbox_id: str, db: DbDep, bridge: BridgeDep) -> StatusResponse:
    """Check the sandbox state without waking it."""

    profile = await get_profile_or_404(db, sandbox_id)
    from app.security import CredentialError, decrypt_secret

    detail: str | None = None
    try:
        api_key = decrypt_secret(profile.csb_api_key)
        result = await bridge.status(api_key, profile.csb_sandbox_id)
        state = str(result.get("status") or "sleeping")
        profile.status = state if state in {"active", "sleeping", "error"} else "sleeping"
        if profile.status == "active":
            profile.last_seen_at = utcnow()
        profile.last_error = None
        detail = str(result["detail"]) if result.get("detail") else None
    except CredentialError as exc:
        profile.status = "error"
        profile.last_error = str(exc)
        await db.commit()
        from app.exceptions import CredentialDecryptionError

        raise CredentialDecryptionError(str(exc)) from exc
    except Exception as exc:
        profile.last_error = str(exc)[:2_000]
        await db.commit()
        raise
    await db.commit()
    return StatusResponse(sandbox_id=profile.id, status=profile.status, detail=detail)


@router.post("/sandbox/{sandbox_id}/resume", response_model=ResumeResponse)
async def resume_sandbox(
    sandbox_id: str, db: DbDep, bridge: BridgeDep
) -> ResumeResponse:
    """Wake a hibernated sandbox and wait for its agent session to connect."""

    profile = await get_profile_or_404(db, sandbox_id)
    from app.security import CredentialError, decrypt_secret

    try:
        api_key = decrypt_secret(profile.csb_api_key)
        result = await bridge.resume(api_key, profile.csb_sandbox_id)
        profile.status = "active"
        profile.last_error = None
        profile.last_seen_at = utcnow()
        await db.commit()
    except CredentialError as exc:
        from app.exceptions import CredentialDecryptionError

        raise CredentialDecryptionError(str(exc)) from exc
    return ResumeResponse(
        sandbox_id=profile.id,
        status="active",
        bootup_type=result.get("bootup_type"),
        resumed=bool(result.get("resumed", True)),
    )


@router.post("/sandbox/{sandbox_id}/hibernate", response_model=StatusResponse)
async def hibernate_sandbox(
    sandbox_id: str, db: DbDep, bridge: BridgeDep
) -> StatusResponse:
    """Hibernate a sandbox; its files are preserved by CodeSandbox."""

    profile = await get_profile_or_404(db, sandbox_id)
    from app.security import CredentialError, decrypt_secret

    try:
        api_key = decrypt_secret(profile.csb_api_key)
        await bridge.hibernate(api_key, profile.csb_sandbox_id)
        profile.status = "sleeping"
        profile.last_error = None
        await db.commit()
    except CredentialError as exc:
        from app.exceptions import CredentialDecryptionError

        raise CredentialDecryptionError(str(exc)) from exc
    return StatusResponse(sandbox_id=profile.id, status="sleeping")


@router.get("/health")
async def api_health(request: Request, db: DbDep) -> dict[str, Any]:
    """Authenticated health check for agents and monitoring."""

    await db.execute(select(1))
    bridge: BridgeClient = request.app.state.bridge
    try:
        bridge_health = await bridge.health()
        bridge_state = "online"
    except Exception:
        bridge_health = {}
        bridge_state = "offline"
    return {
        "status": "ok",
        "database": "ok",
        "bridge": bridge_state,
        "bridge_info": bridge_health,
        "auth_enabled": settings.api_auth_enabled,
        "timestamp": iso_utc(utcnow()),
    }
