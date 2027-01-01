"""Human dashboard: sandbox credentials, task monitor and agent onboarding."""

from __future__ import annotations

import hmac
import logging
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy import and_, desc, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent_prompt import build_agent_prompt
from app.config import BASE_DIR, settings
from app.database import get_db
from app.exceptions import AppError
from app.models import AgentFile, ApiKey, ProviderConnection, SandboxProfile, TaskRun, User, utcnow
from app.project_context import get_project_id
from app.schemas import MACHINE_TIERS
from app.security import (
    CredentialError,
    decrypt_secret,
    encrypt_secret,
    find_valid_api_key,
    require_site_auth,
    validate_csrf,
)
from app.services.accounts import (
    PROVIDER_BY_INTEGRATION,
    active_connection,
    list_tool_permissions,
)
from app.services.api_keys import (
    EXPIRY_OPTIONS,
    SCOPE_OPTIONS,
    build_mcp_url,
    create_api_key,
    key_rows,
    list_api_keys,
    reveal_key,
    revoke_api_key,
    revoke_api_keys,
)
from app.services.bridge import BridgeClient, get_bridge_client
from app.services.files import (
    FILE_EXPIRY_OPTIONS,
    build_download_command,
    build_download_url,
    delete_agent_file,
    delete_stored_file,
    expires_in_days,
    expiry_label,
    make_stored_name,
    make_token,
    resolve_file_expiry,
    safe_content_type,
    safe_original_name,
    store_upload_stream,
)
from app.services.integrations import integration_public, list_integrations, set_integration_enabled
from app.templating import (
    flash,
    get_base_url,
    get_project_base_url,
    render,
    render_partial,
    timeago,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    include_in_schema=False,
    dependencies=[Depends(require_site_auth)],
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
    if not path.startswith("/") or path.startswith("//"):
        path = "/"
    return RedirectResponse(path, status_code=status.HTTP_303_SEE_OTHER)


async def _project_sandbox(db: AsyncSession, profile_id: str) -> SandboxProfile | None:
    """Load a sandbox only when it belongs to the active project."""

    profile = await db.get(SandboxProfile, profile_id)
    if profile is None or profile.project_id != get_project_id(db):
        return None
    return profile


async def _task_sets(db: AsyncSession) -> tuple[list[TaskRun], list[TaskRun]]:
    active = list(
        (
            await db.scalars(
                select(TaskRun)
                .where(
                    TaskRun.project_id == get_project_id(db),
                    TaskRun.status.in_(["queued", "running"]),
                )
                .order_by(desc(TaskRun.created_at))
                .limit(30)
            )
        ).all()
    )
    recent = list(
        (
            await db.scalars(
                select(TaskRun)
                .where(
                    TaskRun.project_id == get_project_id(db),
                    TaskRun.status.notin_(["queued", "running"]),
                )
                .order_by(desc(TaskRun.created_at))
                .limit(10)
            )
        ).all()
    )
    return active, recent


def _setup_checklist(
    *,
    project_ready: bool,
    connection_count: int,
    active_key_count: int,
    owner_exists: bool,
) -> list[dict[str, Any]]:
    """Day-one setup steps; every completion flag comes from a real record."""

    ready_for_agent = owner_exists and active_key_count > 0
    return [
        {
            "label": "Create a project",
            "href": "/projects",
            "done": project_ready,
            "hint": "Projects keep connected accounts, access keys, files and tasks separate.",
        },
        {
            "label": "Connect a provider",
            "href": "/connections",
            "done": connection_count > 0,
            "hint": "Add a Google or GitHub account so your agents have a credential to use.",
        },
        {
            "label": "Create an access key",
            "href": "/keys",
            "done": active_key_count > 0,
            "hint": "An access key creates the capability URL an agent can call.",
        },
        {
            "label": "Open the agent guide",
            "href": "/agent-guide",
            "done": ready_for_agent,
            "hint": "Copy the connection link or the agent prompt once the basics are in place.",
        },
    ]


def _file_rows(records: list[AgentFile], base_url: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for record in records:
        download_url = build_download_url(base_url, record.token)
        rows.append(
            {
                "record": record,
                "download_url": download_url,
                "command": build_download_command(download_url, record.original_name),
                "expiry_label": expiry_label(record.expires_at),
                "expires_in_days": expires_in_days(record.expires_at),
            }
        )
    return rows


async def _key_rows(db: AsyncSession, base_url: str) -> list[dict[str, Any]]:
    return key_rows(await list_api_keys(db), base_url)


@router.get("/")
async def dashboard(request: Request, db: DbDep) -> Any:
    profiles = list(
        (
            await db.scalars(
                select(SandboxProfile)
                .where(SandboxProfile.project_id == get_project_id(db))
                .order_by(desc(SandboxProfile.created_at))
            )
        ).all()
    )

    count_rows = (
        await db.execute(
            select(SandboxProfile.status, func.count(SandboxProfile.id))
            .where(SandboxProfile.project_id == get_project_id(db))
            .group_by(SandboxProfile.status)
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
            .where(
                TaskRun.project_id == get_project_id(db),
                TaskRun.status.in_(["queued", "running"]),
            )
            .group_by(TaskRun.sandbox_id)
        )
    ).all()
    active_task_counts = {row[0]: int(row[1]) for row in active_task_rows}

    file_stats = (
        await db.execute(
            select(
                func.count(AgentFile.id),
                func.coalesce(func.sum(AgentFile.size_bytes), 0),
            ).where(AgentFile.project_id == get_project_id(db))
        )
    ).one()

    # Day-one setup state and attention signals. Each value is scoped to the
    # active project, so switching projects changes both instantly.
    project_id = get_project_id(db)
    now_ts = utcnow()
    owner_exists = bool(await db.scalar(select(func.count(User.id))))
    connection_count = int(
        (
            await db.scalar(
                select(func.count(ProviderConnection.id)).where(
                    ProviderConnection.project_id == project_id
                )
            )
        )
        or 0
    )
    connection_issue_count = int(
        (
            await db.scalar(
                select(func.count(ProviderConnection.id)).where(
                    ProviderConnection.project_id == project_id,
                    or_(
                        ProviderConnection.status.in_(["error", "expired", "disconnected"]),
                        and_(
                            ProviderConnection.is_enabled.is_(True),
                            ProviderConnection.expires_at.isnot(None),
                            ProviderConnection.expires_at <= now_ts,
                        ),
                    ),
                )
            )
        )
        or 0
    )
    active_key_count = int(
        (
            await db.scalar(
                select(func.count(ApiKey.id)).where(
                    ApiKey.project_id == project_id,
                    ApiKey.revoked_at.is_(None),
                    or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now_ts),
                )
            )
        )
        or 0
    )
    failed_task_count = int(
        (
            await db.scalar(
                select(func.count(TaskRun.id)).where(
                    TaskRun.project_id == project_id,
                    TaskRun.status.in_(["error", "failed", "interrupted"]),
                )
            )
        )
        or 0
    )
    error_profile_id = next(
        (profile.id for profile in profiles if profile.status == "error"), None
    )
    active_project = getattr(request.state, "project", None)
    setup_checklist = _setup_checklist(
        project_ready=bool(
            active_project is not None
            and not bool(getattr(active_project, "is_default", True))
        ),
        connection_count=connection_count,
        active_key_count=active_key_count,
        owner_exists=owner_exists,
    )
    try:
        integrations = await list_integrations(db)
        enabled_integrations = sum(1 for item in integrations if item.enabled)
        configured_integrations = sum(1 for item in integrations if item.config_encrypted)
        integration_issues = sum(1 for item in integrations if item.enabled and item.status in {"error", "disconnected"})
    except Exception:
        enabled_integrations = 0
        configured_integrations = 0
        integration_issues = 0

    bridge_online = False
    bridge_health: dict[str, Any] = {}
    bridge_mock = False
    bridge = getattr(request.app.state, "bridge", None)
    if bridge is not None:
        try:
            bridge_health = await bridge.health(timeout_seconds=2.0)
            bridge_online = True
            bridge_mock = bool(bridge_health.get("mock"))
        except Exception:
            bridge_online = False
    try:
        await db.execute(text("SELECT 1"))
        database_ok = True
    except Exception:
        database_ok = False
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
        integration_enabled_count=enabled_integrations,
        integration_configured_count=configured_integrations,
        integration_issue_count=integration_issues,
        database_ok=database_ok,
        bridge_online=bridge_online,
        bridge_health=bridge_health,
        bridge_mock=bridge_mock,
        overall_ok=database_ok and bridge_online,
        setup_checklist=setup_checklist,
        connection_issue_count=connection_issue_count,
        failed_task_count=failed_task_count,
        error_profile_id=error_profile_id,
        now=timeago(now_ts),
        current_page="dashboard",
    )


@router.get("/dashboard")
async def dashboard_redirect() -> RedirectResponse:
    return RedirectResponse("/", status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.post("/dashboard/sandbox")
async def create_sandbox(
    request: Request,
    db: DbDep,
    bridge: BridgeDep,
    name: Annotated[str, Form()],
    csb_api_key: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    next_url: Annotated[str, Form()] = "/",
    csb_sandbox_id: Annotated[str, Form()] = "",
    vm_tier: Annotated[str, Form()] = "Micro",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    clean_name = " ".join(name.split()).strip()
    clean_sandbox_id = csb_sandbox_id.strip()
    api_key = csb_api_key.strip()
    machine_tier = MACHINE_TIERS.get((vm_tier or "micro").strip().lower())

    if not clean_name or len(clean_name) > NAME_MAX:
        flash(request, "Give the sandbox a name between 1 and 120 characters.", "error")
        return _redirect(next_url)
    if not api_key:
        flash(request, "A CodeSandbox API token is required.", "error")
        return _redirect(next_url)
    if not machine_tier:
        flash(request, "Choose a valid machine size for the sandbox.", "error")
        return _redirect(next_url)

    if not clean_sandbox_id:
        try:
            created = await bridge.create_sandbox(api_key, vm_tier=machine_tier)
            clean_sandbox_id = str(created.get("sandbox_id") or "").strip()
        except Exception as exc:
            logger.exception("Could not create a CodeSandbox sandbox")
            detail = str(exc).strip()[:400]
            flash(
                request,
                "Could not create a CodeSandbox sandbox from that API key. "
                f"{detail} Check that the token has all scopes (including sandbox:create) "
                "and belongs to a CodeSandbox workspace.",
                "error",
            )
            return _redirect(next_url)
    if not SANDBOX_ID_RE.match(clean_sandbox_id):
        flash(
            request,
            "Sandbox ID may only contain letters, numbers, dots, dashes and underscores.",
            "error",
        )
        return _redirect(next_url)

    profile = SandboxProfile(
        project_id=get_project_id(db),
        name=clean_name,
        csb_api_key=encrypt_secret(api_key),
        csb_sandbox_id=clean_sandbox_id,
        status="active",
    )
    db.add(profile)
    await db.commit()
    flash(request, f"Added {profile.name}.")
    return _redirect(next_url)


@router.post("/dashboard/sandbox/{profile_id}/edit")
async def edit_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    bridge: BridgeDep,
    name: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()],
    next_url: Annotated[str, Form()] = "/",
    csb_sandbox_id: Annotated[str, Form()] = "",
    csb_api_key: Annotated[str, Form()] = "",
    vm_tier: Annotated[str, Form()] = "Micro",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await _project_sandbox(db, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect(next_url)

    clean_name = " ".join(name.split()).strip()
    clean_sandbox_id = csb_sandbox_id.strip()
    api_key = csb_api_key.strip()
    machine_tier = MACHINE_TIERS.get((vm_tier or "micro").strip().lower(), "Micro")

    if not clean_name or len(clean_name) > NAME_MAX:
        flash(request, "Give the sandbox a name between 1 and 120 characters.", "error")
        return _redirect(next_url)

    if not clean_sandbox_id:
        if api_key:
            try:
                created = await bridge.create_sandbox(api_key, vm_tier=machine_tier)
                clean_sandbox_id = str(created.get("sandbox_id") or "").strip()
            except Exception as exc:
                logger.exception("Could not create a CodeSandbox sandbox")
                detail = str(exc).strip()[:400]
                flash(
                    request,
                    "Could not create a CodeSandbox sandbox from that API key. "
                    f"{detail} Check that the token has all scopes (including sandbox:create) "
                    "and belongs to a CodeSandbox workspace.",
                    "error",
                )
                return _redirect(next_url)
        else:
            clean_sandbox_id = profile.csb_sandbox_id

    if not SANDBOX_ID_RE.match(clean_sandbox_id):
        flash(
            request,
            "Sandbox ID may only contain letters, numbers, dots, dashes and underscores.",
            "error",
        )
        return _redirect(next_url)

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
    return _redirect(next_url)


@router.post("/dashboard/sandbox/{profile_id}/delete")
async def delete_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    next_url: Annotated[str, Form()] = "/",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await _project_sandbox(db, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect(next_url)
    name = profile.name
    await db.delete(profile)
    await db.commit()
    flash(request, f"Deleted {name}.", "success")
    return _redirect(next_url)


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
    next_url: Annotated[str, Form()] = "/",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await _project_sandbox(db, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect(next_url)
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
    return _redirect(next_url)


@router.post("/dashboard/sandbox/{profile_id}/resume")
async def resume_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    bridge: BridgeDep,
    csrf_token: Annotated[str, Form()],
    next_url: Annotated[str, Form()] = "/",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await _project_sandbox(db, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect(next_url)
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
    return _redirect(next_url)


@router.post("/dashboard/sandbox/{profile_id}/hibernate")
async def hibernate_sandbox(
    profile_id: str,
    request: Request,
    db: DbDep,
    bridge: BridgeDep,
    csrf_token: Annotated[str, Form()],
    next_url: Annotated[str, Form()] = "/",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    profile = await _project_sandbox(db, profile_id)
    if profile is None:
        flash(request, "That sandbox no longer exists.", "error")
        return _redirect(next_url)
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
    return _redirect(next_url)


@router.post("/dashboard/files/{token}/delete")
async def delete_file(
    token: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    next_url: Annotated[str, Form()] = "/",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    target = next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"
    record = await db.scalar(
        select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db))
    )
    if record is None:
        flash(request, "That file no longer exists.", "error")
        return _redirect(target)
    await delete_agent_file(db, record)
    flash(request, "File removed.")
    return _redirect(target)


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
async def system_status_partial(request: Request, db: DbDep, bridge: BridgeDep) -> Any:
    online = False
    mock = False
    health: dict[str, Any] = {}
    try:
        health = await bridge.health()
        online = True
        mock = bool(health.get("mock"))
    except Exception:
        health = {}
    try:
        await db.execute(text("SELECT 1"))
        database_ok = True
    except Exception:
        database_ok = False
    return render_partial(
        request,
        "partials/system_status.html",
        database_ok=database_ok,
        bridge_online=online,
        bridge_health=health,
        bridge_mock=mock,
        overall_ok=database_ok and online,
        now=timeago(utcnow()),
    )


KEY_PROVIDERS: list[tuple[str, str]] = [
    ("colab", "Google Colab GPU"),
    ("google_drive", "Google Drive"),
    ("github_mcp", "GitHub"),
    ("universal_api", "Universal API Bridge"),
    ("packages", "Package Downloader"),
    ("orchestrate", "Parallel Orchestration"),
    ("admin", "Administrative"),
]


@router.get("/keys")
async def keys_page(request: Request, db: DbDep) -> Any:
    base_url = get_project_base_url(request)
    return render(
        request,
        "keys.html",
        keys=await _key_rows(db, base_url),
        key_providers=KEY_PROVIDERS,
        key_expiry_options=EXPIRY_OPTIONS,
        scope_options=SCOPE_OPTIONS,
        new_key=None,
        current_page="keys",
    )


@router.post("/dashboard/keys")
async def create_key(
    request: Request,
    db: DbDep,
    name: Annotated[str, Form()],
    expires_in: Annotated[str, Form()] = "7d",
    scopes: Annotated[list[str] | None, Form()] = None,
    provider: Annotated[str | None, Form()] = None,
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    _csrf_guard(request, csrf_token)
    base_url = get_project_base_url(request)
    try:
        record, raw = await create_api_key(db, name=name, expires_in=expires_in, scopes=scopes or ["*"], provider=provider)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect("/keys")
    rows = await _key_rows(db, base_url)
    created_row = next((r for r in rows if getattr(r.get("record"), "id", None) == record.id), None)
    return render(
        request,
        "keys.html",
        keys=rows,
        key_providers=KEY_PROVIDERS,
        key_expiry_options=EXPIRY_OPTIONS,
        scope_options=SCOPE_OPTIONS,
        new_key={
            "record": record,
            "raw": raw,
            "mcp_url": build_mcp_url(base_url, raw),
            "scopes": (created_row or {}).get("scopes", ["*"]),
            "scope_labels": (created_row or {}).get("scope_labels", ["Full access"]),
        },
        current_page="keys",
    )


@router.post("/dashboard/keys/{key_id}/revoke")
async def revoke_key(
    key_id: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    record = await revoke_api_key(db, key_id)
    if record is None:
        flash(request, "That key no longer exists.", "error")
    else:
        flash(request, f"Revoked {record.name}.", "success")
    return _redirect("/keys")


@router.post("/dashboard/keys/bulk-delete")
async def bulk_delete_keys(
    request: Request,
    db: DbDep,
    key_ids: Annotated[list[str], Form()] = [],
    csrf_token: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    if not key_ids:
        flash(request, "No keys selected.", "error")
        return _redirect("/keys")
    count = await revoke_api_keys(db, key_ids)
    if count:
        flash(request, f"Revoked {count} key{'s' if count != 1 else ''}.", "success")
    else:
        flash(request, "No keys were revoked.", "error")
    return _redirect("/keys")


async def _mcp_context(request: Request, db: AsyncSession, **extra: Any) -> dict[str, Any]:
    """Shared context for every MCP page render, including error re-renders."""

    from app.routers.mcp_public import ENDPOINTS

    base_url = get_project_base_url(request)
    integrations = {r["key"]: r for r in [integration_public(row) for row in await list_integrations(db)]}
    permissions = await list_tool_permissions(db)
    endpoints = []
    for path, endpoint in ENDPOINTS.items():
        if path == "/MCP":
            continue
        item = integrations.get(endpoint.integration_key, {})
        provider = PROVIDER_BY_INTEGRATION.get(endpoint.integration_key)
        connection = await active_connection(db, provider) if provider else None
        endpoints.append(
            {
                "path": path,
                "url": f"{base_url}{path}",
                "integration": endpoint.integration_key,
                "name": item.get("name", endpoint.integration_key),
                "enabled": bool(item.get("enabled")),
                # A connected website account is a real credential even when
                # the legacy integration registry has no server-side config.
                "configured": bool(item.get("configured")) or connection is not None,
                "account": (connection.account or connection.label) if connection else "",
                "setup_href": "/connections" if provider else "/integrations",
                "setup_label": "Connected accounts" if provider else "MCP Connections",
                "tools": item.get("tools", []),
            }
        )
    context: dict[str, Any] = {
        "base_url": base_url,
        "universal_url": f"{base_url}/MCP",
        "keys": [row for row in await _key_rows(db, base_url) if row["status"] == "active"],
        "key_expiry_options": EXPIRY_OPTIONS,
        "scope_options": SCOPE_OPTIONS,
        "endpoints": endpoints,
        "integration_tools": [
            {
                "integration": key,
                "name": integrations.get(key, {}).get("name", key),
                "tools": [
                    {"name": tool.get("name"), "enabled": tools.get(tool.get("name"), True)}
                    for tool in integrations.get(key, {}).get("tools", [])
                    if tool.get("name")
                ],
            }
            for key, tools in permissions.items()
            if integrations.get(key, {}).get("tools")
        ],
        "generated_url": None,
        "new_key": None,
        "current_page": "mcp",
    }
    context.update(extra)
    return context


@router.get("/mcp")
async def mcp_page(request: Request, db: DbDep) -> Any:
    return render(request, "mcp.html", **(await _mcp_context(request, db)))


@router.post("/dashboard/mcp/enable/{key}")
async def enable_mcp_endpoint(
    key: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    record = await set_integration_enabled(db, key, True)
    if record is None:
        flash(request, f"Integration {key} not found.", "error")
    else:
        flash(request, f"{record.name} enabled for this project.")
    return _redirect("/mcp")


@router.post("/dashboard/mcp/create")
async def create_mcp_key(
    request: Request,
    db: DbDep,
    name: Annotated[str, Form()],
    expires_in: Annotated[str, Form()] = "7d",
    scopes: Annotated[list[str] | None, Form()] = None,
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    _csrf_guard(request, csrf_token)
    base_url = get_project_base_url(request)
    try:
        record, raw = await create_api_key(db, name=name, expires_in=expires_in, scopes=scopes or ["*"])
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect("/mcp")
    rows = await _key_rows(db, base_url)
    created_row = next((r for r in rows if getattr(r.get("record"), "id", None) == record.id), None)
    return render(
        request,
        "mcp.html",
        **(
            await _mcp_context(
                request,
                db,
                generated_url=build_mcp_url(base_url, raw),
                new_key={
                    "record": record,
                    "raw": raw,
                    "mcp_url": build_mcp_url(base_url, raw),
                    "scopes": (created_row or {}).get("scopes", ["*"]),
                    "scope_labels": (created_row or {}).get("scope_labels", ["Full access"]),
                },
            )
        ),
    )


@router.post("/dashboard/mcp")
async def resolve_mcp_token(
    request: Request,
    db: DbDep,
    token: Annotated[str, Form()],
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    _csrf_guard(request, csrf_token)
    base_url = get_project_base_url(request)
    raw = token.strip()
    record = await find_valid_api_key(db, raw)
    static_ok = bool(settings.control_api_token) and hmac.compare_digest(
        raw, settings.control_api_token
    )
    if record is None and not static_ok:
        flash(request, "That token is invalid, expired, or revoked.", "error")
        return _redirect("/mcp")
    return render(
        request,
        "mcp.html",
        **(await _mcp_context(request, db, generated_url=build_mcp_url(base_url, raw))),
    )


@router.get("/files")
async def files_page(request: Request, db: DbDep) -> Any:
    base_url = get_project_base_url(request)
    records = list(
        (
            await db.scalars(
                select(AgentFile)
                .where(
                    AgentFile.project_id == get_project_id(db),
                    AgentFile.expires_at > utcnow(),
                )
                .order_by(desc(AgentFile.created_at))
                .limit(100)
            )
        ).all()
    )
    return render(
        request,
        "files.html",
        base_url=base_url,
        files=_file_rows(records, base_url),
        file_expiry_options=FILE_EXPIRY_OPTIONS,
        new_file=None,
        current_page="files",
    )


@router.post("/dashboard/files/upload")
async def upload_dashboard_file(
    request: Request,
    db: DbDep,
    file: Annotated[UploadFile, File()],
    expires_in: Annotated[str, Form()] = "7d",
    csrf_token: Annotated[str, Form()] = "",
) -> Any:
    _csrf_guard(request, csrf_token)
    try:
        expires_at = resolve_file_expiry(expires_in)
    except ValueError as exc:
        flash(request, str(exc), "error")
        return _redirect("/files")

    original_name = safe_original_name(file.filename)
    token = make_token()
    stored_name = make_stored_name(original_name, token)
    content_type = safe_content_type(file.content_type)
    try:
        try:
            size_bytes, sha256 = await store_upload_stream(
                file, stored_name, content_type, settings.max_upload_bytes
            )
        except ValueError as exc:
            flash(request, f"Upload failed: {exc}", "error")
            return _redirect("/files")
    finally:
        await file.close()

    record = AgentFile(
        project_id=get_project_id(db),
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=content_type,
        size_bytes=size_bytes,
        sha256=sha256,
        expires_at=expires_at,
    )
    db.add(record)
    try:
        await db.commit()
        await db.refresh(record)
    except Exception:
        await delete_stored_file(stored_name)
        raise

    base_url = get_project_base_url(request)
    records = list(
        (
            await db.scalars(
                select(AgentFile)
                .where(
                    AgentFile.project_id == get_project_id(db),
                    AgentFile.expires_at > utcnow(),
                )
                .order_by(desc(AgentFile.created_at))
                .limit(100)
            )
        ).all()
    )
    return render(
        request,
        "files.html",
        base_url=base_url,
        files=_file_rows(records, base_url),
        file_expiry_options=FILE_EXPIRY_OPTIONS,
        new_file=_file_rows([record], base_url)[0],
        current_page="files",
    )


@router.get("/agent-guide")
async def agent_guide(request: Request, db: DbDep) -> Any:
    base_url = get_project_base_url(request)
    active_keys = [
        row for row in await _key_rows(db, base_url) if row["status"] == "active"
    ]
    # Never embed the static control token in a page that may be publicly
    # readable when dashboard auth is disabled. Only generated keys are shown.
    prompt_token = ""
    for row in active_keys:
        raw = reveal_key(row["record"])
        if raw:
            prompt_token = raw
            break
    agent_prompt = build_agent_prompt(base_url, prompt_token)
    return render(
        request,
        "agent_guide.html",
        base_url=base_url,
        keys=active_keys,
        agent_prompt=agent_prompt,
        current_page="guide",
    )


public_router = APIRouter(include_in_schema=False)


@public_router.get("/agent.md", response_class=PlainTextResponse)
async def agent_markdown(
    request: Request,
    db: DbDep,
    token: str | None = None,
) -> PlainTextResponse:
    """Serve the agent manifest, optionally with a generated token embedded.

    The tokenized URL ends in ``/agent.md?token=...`` and is the value shown
    on the MCP page. It is treated as a capability URL: no cache, no referrer,
    and no indexing.
    """

    path = BASE_DIR / "AGENT.md"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="AGENT.md is not installed.")

    base_url = get_project_base_url(request)
    text = path.read_text(encoding="utf-8")
    # The manifest is a template: the deployment hostname is injected at runtime.
    # {ROOT_BASE_URL} stays unprefixed for the sentence explaining that the
    # default project's unprefixed URLs remain available for compatibility.
    text = text.replace("{BASE_URL}", base_url).replace(
        "{ROOT_BASE_URL}", get_base_url(request)
    )

    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
    }
    if token:
        record = await find_valid_api_key(db, token)
        static_ok = bool(settings.control_api_token) and hmac.compare_digest(
            token, settings.control_api_token
        )
        if record is None and not static_ok:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired token.",
                headers={"Cache-Control": "no-store"},
            )
        text = (
            text.replace("<CONTROL_API_TOKEN>", token)
            .replace("<ACCESS_TOKEN>", token)
            .replace("{CONTROL_API_TOKEN}", token)
            .replace("replace-with-your-control-plane-token", token)
        )

    return PlainTextResponse(
        text,
        media_type="text/markdown; charset=utf-8",
        headers=headers,
    )
