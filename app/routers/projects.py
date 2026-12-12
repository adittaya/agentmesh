"""Project workspace management routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import AppError
from app.models import OAuthClientConfig
from app.project_context import DEFAULT_PROJECT_ID
from app.security import require_site_auth, validate_csrf
from app.services.accounts import default_redirect_uri
from app.services.projects import (
    create_project,
    delete_project,
    ensure_default_project,
    list_projects,
    project_public,
    rename_project,
)
from app.templating import flash, get_base_url, render

DbDep = Annotated[AsyncSession, Depends(get_db)]

router = APIRouter(prefix="/projects", include_in_schema=False, dependencies=[Depends(require_site_auth)])
public_router = APIRouter(include_in_schema=False)


@public_router.get("/api/v1/projects")
async def list_projects_api(
    db: DbDep, _owner: Annotated[str, Depends(require_site_auth)]
) -> dict[str, Any]:
    """Project catalogue for same-origin control-plane clients.

    The edge console forwards the browser's website session cookie here so its
    project selector stays in sync with projects created on the website.
    """

    await ensure_default_project(db)
    return {"projects": [project_public(item) for item in await list_projects(db)]}

MCP_PATHS = (
    ("MCP", "All tools"),
    ("Collab/MCP", "Colab"),
    ("Sandbox/MCP", "Sandbox"),
    ("GitHub/MCP", "GitHub"),
    ("Drive/MCP", "Drive"),
    ("Package/MCP", "Packages"),
    ("UniversalAPI/MCP", "Universal API"),
)


def _csrf_guard(request: Request, token: str) -> None:
    if not validate_csrf(request, token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token. Reload and try again.")


def _selected_project(request: Request) -> str:
    return str(request.session.get("project_id") or DEFAULT_PROJECT_ID)


@router.get("")
async def projects_page(request: Request, db: DbDep) -> Any:
    await ensure_default_project(db)
    projects = [project_public(item) for item in await list_projects(db)]
    base_url = get_base_url(request)
    configured = {
        row.project_id: row.redirect_uri
        for row in (await db.scalars(select(OAuthClientConfig))).all()
        if row.redirect_uri
    }
    for project in projects:
        project["endpoints"] = [
            {"label": label, "url": f"{base_url}/{project['id']}/{path}"}
            for path, label in MCP_PATHS
        ]
        project["oauth_redirect_uri"] = configured.get(project["id"]) or default_redirect_uri(
            base_url, project["id"]
        )
    return render(
        request,
        "projects.html",
        projects=projects,
        selected_project=_selected_project(request),
        base_url=base_url,
        current_page="projects",
    )


@router.post("")
async def create_project_action(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    project_id: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    try:
        project = await create_project(db, name, project_id)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse("/projects", status_code=303)
    # create_project() already calls seed_project_records() for the new project,
    # so its integrations and tool permissions exist before we activate it.
    request.session["project_id"] = project.id
    flash(request, f"Project '{project.name}' created. Its accounts and settings are isolated.")
    return RedirectResponse("/projects", status_code=303)


@router.post("/{project_id}/select")
async def select_project(
    project_id: str, request: Request, db: DbDep, csrf_token: Annotated[str, Form()]
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    requested = str(project_id or "").strip()
    projects = await list_projects(db)
    available = {item.id: item.name for item in projects}
    if not requested or requested not in available:
        flash(request, "That project is no longer available.", "error")
        return RedirectResponse("/projects", status_code=303)
    # Only persist an id that exists in the project catalogue for this owner.
    request.session["project_id"] = requested
    flash(request, f"Active project switched to '{available[requested]}'.")
    return RedirectResponse("/projects", status_code=303)


@router.post("/{project_id}/rename")
async def rename_project_action(
    project_id: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    try:
        updated = await rename_project(db, project_id, name)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse("/projects", status_code=303)
    flash(request, f"Project renamed to '{updated.name}'." if updated else "Project not found.", "success" if updated else "error")
    return RedirectResponse("/projects", status_code=303)


@router.post("/{project_id}/delete")
async def delete_project_action(
    project_id: str, request: Request, db: DbDep, csrf_token: Annotated[str, Form()]
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    try:
        deleted = await delete_project(db, project_id)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse("/projects", status_code=303)
    if deleted and _selected_project(request) == project_id:
        request.session["project_id"] = DEFAULT_PROJECT_ID
    flash(request, "Project deleted." if deleted else "Project not found.", "success" if deleted else "error")
    return RedirectResponse("/projects", status_code=303)
