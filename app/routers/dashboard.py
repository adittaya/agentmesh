"""Human dashboard: sandbox credentials, task monitor and agent onboarding."""

from __future__ import annotations

import logging
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent_prompt import build_agent_prompt
from app.config import BASE_DIR, settings
from app.database import get_db
from app.exceptions import AppError
from app.models import AgentFile, SandboxProfile, TaskRun, utcnow
from app.security import (
    CredentialError,
    decrypt_secret,
    encrypt_secret,
    require_dashboard_auth,
    validate_csrf,
)
from app.services.bridge import BridgeClient, get_bridge_client
from app.services.files import build_download_url, delete_agent_file
from app.templating import flash, get_base_url, render, render_partial

logger = logging.getLogger(__name__)

router = APIRouter(
    include_in_schema=False,
    dependencies=[Depends(require_dashboard_auth)],
)
DbDep = Annotated[AsyncSession, Depends(get_db)]
BridgeDep = Annotated[BridgeClient, Depends(get_bridge_client)]

SANDBOX_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,160}$")
NAME_MAX = 120


def _csrf_guard(request: Request, token: str) -> None:
    if not validate_csrf(request, token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid CSRF token. Reload the dashboard and try again.",
        )


def _redirect(path: str = "/") -> RedirectResponse:
    return RedirectResponse(path, status_code=status.HTTP_303_SEE_OTHER)


async def _task_sets(db: AsyncSession) -> tuple[list[TaskRun], list[TaskRun]]:
    active = list(
        (
            await db.scalars(
                select(TaskRun)
                .where(TaskRun.status.in_(["queued", "running"]))
                .order_by(desc(TaskRun.created_at))
                .limit(30)
            )
        ).all()
    )
    recent = list(
        (
            await db.scalars(
                select(TaskRun)
                .where(TaskRun.status.notin_(["queued", "running"]))
                .order_by(desc(TaskRun.created_at))
                .limit(10)
            )
        ).all()
    )
    return active, recent


@router.get("/")
async def dashboard(request: Request, db: DbDep) -> Any:
    profiles = list(
        (
            await db.scalars(
                select(SandboxProfile).order_by(desc(SandboxProfile.created_at))
            )
        ).all()
    )

    count_rows = (
        await db.execute(
            select(SandboxProfile.status, func.count(SandboxProfile.id)).group_by(
                SandboxProfile.status
            )
        )
    ).all()
    counts = {str(row[0]): int(row[1]) for row in count_rows}
    counts.setdefault("active", 0)
    counts.setdefault("sleeping", 0)
    counts.setdefault("error", 0)
    counts["total"] = len(profiles)

    active_tasks, recent_tasks = await _task_sets(db)
    active_task_rows = (
        await db.execute(
            select(TaskRun.sandbox_id, func.count(TaskRun.id))
            .where(TaskRun.status.in_(["queued", "running"]))
            .group_by(TaskRun.sandbox_id)
        )
    ).all()
    active_task_counts = {row[0]: int(row[1]) for row in active_task_rows}

    file_stats = (
        await db.execute(
            select(
                func.count(AgentFile.id),
                func.coalesce(func.sum(AgentFile.size_bytes), 0),
            )
        )
    ).one()
    recent_files = list(
        (
            await db.scalars(
                select(AgentFile).order_by(desc(AgentFile.created_at)).limit(5)
            )
        ).all()
    )
    base_url = get_base_url(request)
    files = [
        {
            "record": item,
            "download_url": build_download_url(base_url, item.token),
        }
        for item in recent_files
    ]

    agent_prompt = build_agent_prompt(base_url, settings.control_api_token)
    token_header = (
        f'Authorization: Bearer {settings.control_api_token}'
        if settings.control_api_token
        else "X-No-Auth: local-development"
    )
    quick_curl = (
        f"curl -s {base_url}/api/v1/sandboxes \\\n"
        f'  -H "{token_header}"'
    )

    return render(
        request,
        "dashboard.html",
        profiles=profiles,
        counts=counts,
        active_tasks=active_tasks,
        recent_tasks=recent_tasks,
        active_task_counts=active_task_counts,
        file_count=int(file_stats[0] or 0),
        storage_bytes=int(file_stats[1] or 0),
        recent_files=files,
        agent_prompt=agent_prompt,
        control_api_token=settings.control_api_token,
        quick_curl=quick_curl,
        current_page="dashboard",
    )


@router.get("/dashboard")
async def dashboard_redirect() -> RedirectResponse:
    return RedirectResponse("/", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.post("/dashboard/sandbox")
async def create_sandbox(
    request: Request,
    db: DbDep,
    name: Annotated[str, Form()],
    csb_api_key: Annotated[str, Form()],
    csb_sandbox_id: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    clean_name = " ".join(name.split()).strip()
    clean_sandbox_id = csb_sandbox_id.strip()
    api_key = csb_api_key.strip()

    if not clean_name or len(clean_name) > NAME_MAX:
        flash(request, "Give the sandbox a name between 1 and 120 characters.", "error")
        return _redirect("/")
    if not SANDBOX_ID_RE.match(clean_sandbox_id):
        flash(
            request,
            "Sandbox ID may only contain letters, numbers, dots, dashes and underscores.",
            "error",
        )
        return _redirect("/")
    if not api_key:
        flash(request, "A CodeSandbox API token is required.", "error")
        return _redirect("/")

    profile = SandboxProfile(
        name=clean_name,
        csb_api_key=encrypt_secret(api_key),
        csb_sandbox_id=clean_sandbox_id,
        status="active",
    )
    db.add(profile)
    await db.commit()
    flash(request, f"Added {profile.name}.")
    return _redirect("/")


@router.post("/dashboard/sandbox/{profile_id}/edit")
async def edit_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    name: Annotated[str, Form()],
    csb_sandbox_id: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    csb_api_key: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await db.get(SandboxProfile, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect("/")

    clean_name = " ".join(name.split()).strip()
    clean_sandbox_id = csb_sandbox_id.strip()
    api_key = csb_api_key.strip()

    if not clean_name or len(clean_name) > NAME_MAX:
        flash(request, "Give the sandbox a name between 1 and 120 characters.", "error")
        return _redirect("/")
    if not SANDBOX_ID_RE.match(clean_sandbox_id):
        flash(
            request,
            "Sandbox ID may only contain letters, numbers, dots, dashes and underscores.",
            "error",
        )
        return _redirect("/")

    credentials_changed = bool(api_key) or profile.csb_sandbox_id != clean_sandbox_id
    profile.name = clean_name
    profile.csb_sandbox_id = clean_sandbox_id
    if api_key:
        profile.csb_api_key = encrypt_secret(api_key)
    if credentials_changed:
        profile.last_error = None
        profile.status = "active"
    await db.commit()
    flash(request, f"Updated {profile.name}.")
    return _redirect("/")


@router.post("/dashboard/sandbox/{profile_id}/delete")
async def delete_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await db.get(SandboxProfile, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect("/")
    name = profile.name
    await db.delete(profile)
    await db.commit()
    flash(request, f"Deleted {name}.", "success")
    return _redirect("/")


async def _status_check(
    profile: SandboxProfile, bridge: BridgeClient
) -> tuple[str, str | None]:
    api_key = decrypt_secret(profile.csb_api_key)
    result = await bridge.status(api_key, profile.csb_sandbox_id)
    state = str(result.get("status") or "sleeping")
    if state not in {"active", "sleeping", "error"}:
        state = "sleeping"
    return state, result.get("detail")


@router.post("/dashboard/sandbox/{profile_id}/refresh")
async def refresh_sandbox_status(
    profile_id: str,
    request: Request,
    db: DbDep,
    bridge: BridgeDep,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await db.get(SandboxProfile, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect("/")
    try:
        state, detail = await _status_check(profile, bridge)
        profile.status = state
        profile.last_error = detail
        if state == "active":
            profile.last_seen_at = utcnow()
        await db.commit()
        flash(request, f"{profile.name}: {state}.")
    except (AppError, CredentialError) as exc:
        message = exc.message if isinstance(exc, AppError) else str(exc)
        profile.last_error = message
        await db.commit()
        flash(request, f"Status check failed: {message}", "error")
    except Exception:
        logger.exception("Status check failed for profile %s", profile.id)
        profile.last_error = "Unexpected status-check error."
        await db.commit()
        flash(request, "Status check failed unexpectedly. Check the server logs.", "error")
    return _redirect("/")


@router.post("/dashboard/sandbox/{profile_id}/resume")
async def resume_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    bridge: BridgeDep,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await db.get(SandboxProfile, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect("/")
    try:
        api_key = decrypt_secret(profile.csb_api_key)
        await bridge.resume(api_key, profile.csb_sandbox_id)
        profile.status = "active"
        profile.last_error = None
        profile.last_seen_at = utcnow()
        await db.commit()
        flash(request, f"{profile.name} is awake.")
    except (AppError, CredentialError) as exc:
        message = exc.message if isinstance(exc, AppError) else str(exc)
        profile.last_error = message
        await db.commit()
        flash(request, f"Resume failed: {message}", "error")
    except Exception:
        logger.exception("Resume failed for profile %s", profile.id)
        profile.last_error = "Unexpected resume error."
        await db.commit()
        flash(request, "Resume failed unexpectedly. Check the server logs.", "error")
    return _redirect("/")


@router.post("/dashboard/sandbox/{profile_id}/hibernate")
async def hibernate_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    bridge: BridgeDep,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await db.get(SandboxProfile, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect("/")
    try:
        api_key = decrypt_secret(profile.csb_api_key)
        await bridge.hibernate(api_key, profile.csb_sandbox_id)
        profile.status = "sleeping"
        profile.last_error = None
        await db.commit()
        flash(request, f"{profile.name} is sleeping.")
    except (AppError, CredentialError) as exc:
        message = exc.message if isinstance(exc, AppError) else str(exc)
        profile.last_error = message
        await db.commit()
        flash(request, f"Hibernate failed: {message}", "error")
    except Exception:
        logger.exception("Hibernate failed for profile %s", profile.id)
        profile.last_error = "Unexpected hibernate error."
        await db.commit()
        flash(request, "Hibernate failed unexpectedly. Check the server logs.", "error")
    return _redirect("/")


@router.post("/dashboard/files/{token}/delete")
async def delete_file(
    token: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
    if record is None:
        flash(request, "That file no longer exists.", "error")
        return _redirect("/")
    await delete_agent_file(db, record)
    flash(request, "File removed.")
    return _redirect("/")


@router.get("/dashboard/partials/tasks")
async def tasks_partial(request: Request, db: DbDep) -> Any:
    active, recent = await _task_sets(db)
    return render_partial(
        request,
        "partials/tasks.html",
        active_tasks=active,
        recent_tasks=recent,
    )


@router.get("/dashboard/partials/system-status")
async def system_status_partial(request: Request, bridge: BridgeDep) -> Any:
    online = False
    mock = False
    health: dict[str, Any] = {}
    try:
        health = await bridge.health()
        online = True
        mock = bool(health.get("mock"))
    except Exception:
        health = {}
    return render_partial(
        request,
        "partials/system_status.html",
        bridge_online=online,
        bridge_health=health,
        bridge_mock=mock,
    )


@router.get("/agent-guide")
async def agent_guide(request: Request) -> Any:
    base_url = get_base_url(request)
    agent_prompt = build_agent_prompt(base_url, settings.control_api_token)
    auth_value = (
        f"Authorization: Bearer {settings.control_api_token}"
        if settings.control_api_token
        else "X-No-Auth: local-development"
    )
    return render(
        request,
        "agent_guide.html",
        agent_prompt=agent_prompt,
        control_api_token=settings.control_api_token,
        auth_value=auth_value,
        current_page="guide",
    )


public_router = APIRouter(include_in_schema=False)


@public_router.get("/agent.md", response_class=FileResponse)
async def agent_markdown() -> FileResponse:
    path = BASE_DIR / "AGENT.md"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="AGENT.md is not installed.")
    return FileResponse(
        path,
        media_type="text/markdown; charset=utf-8",
        headers={"Cache-Control": "public, max-age=300"},
    )
