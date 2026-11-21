"""Website-managed provider connections and MCP tool permissions."""

from __future__ import annotations

import hmac
import secrets
import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import AppError
from app.project_context import get_project_id
from app.security import require_site_auth, validate_csrf
from app.services.accounts import (
    add_github_connection,
    add_google_connection,
    build_google_authorize_url,
    connection_public,
    delete_connection,
    ensure_tool_permissions,
    exchange_google_code,
    get_connection,
    get_oauth_config,
    list_connections,
    list_tool_permissions,
    save_oauth_config,
    set_connection_active,
    set_connection_enabled,
    set_tool_permission,
)
from app.services.integrations import integration_public, list_integrations
from app.templating import flash, get_base_url, render

DbDep = Annotated[AsyncSession, Depends(get_db)]

public_router = APIRouter(include_in_schema=False)
dashboard_router = APIRouter(include_in_schema=False, dependencies=[Depends(require_site_auth)])

OAUTH_STATE_KEY = "_google_oauth_state"


def _oauth_state_key(project_id: str) -> str:
    return f"{OAUTH_STATE_KEY}:{project_id}"


def _csrf_guard(request: Request, token: str) -> None:
    if not validate_csrf(request, token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token. Reload and try again.")


def _connection_name(connection: Any) -> str:
    """A short, human name for flashes (never a token or secret)."""

    return str(getattr(connection, "account", "") or getattr(connection, "label", "") or "account")


@dashboard_router.get("/connections")
async def connections_page(request: Request, db: DbDep) -> Any:
    await ensure_tool_permissions(db)
    oauth_config = await get_oauth_config(db, get_base_url(request))
    google = [connection_public(c) for c in await list_connections(db, "colab")]
    github = [connection_public(c) for c in await list_connections(db, "github")]
    permissions = await list_tool_permissions(db)
    integrations: list[dict[str, Any]] = []
    for record in await list_integrations(db):
        public = integration_public(record)
        tools = public.get("tools", [])
        for tool in tools:
            tool["enabled"] = permissions.get(record.key, {}).get(tool.get("name"), True)
        integrations.append(
            {
                "key": record.key,
                "name": record.name,
                "enabled": bool(record.enabled),
                "tools": tools,
            }
        )
    return render(
        request,
        "connections.html",
        oauth_config=oauth_config,
        google_connections=google,
        github_connections=github,
        integrations=integrations,
        current_page="connections",
    )


@dashboard_router.post("/dashboard/oauth/config")
async def save_google_oauth_config(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    client_id: Annotated[str, Form()] = "",
    client_secret: Annotated[str, Form()] = "",
    redirect_uri: Annotated[str, Form()] = "",
    scopes: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    try:
        await save_oauth_config(db, client_id, client_secret, redirect_uri, scopes)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse("/connections", status_code=303)
    flash(request, "Google OAuth application saved. The client secret is encrypted.")
    return RedirectResponse("/connections", status_code=303)


@dashboard_router.get("/auth/google/start")
async def google_oauth_start(request: Request, db: DbDep) -> Any:
    project_id = get_project_id(db)
    config = await get_oauth_config(db, get_base_url(request))
    if not config["configured"]:
        flash(request, "Add your Google OAuth client ID and secret first.", "error")
        return RedirectResponse("/connections", status_code=303)
    state_key = _oauth_state_key(project_id)
    state = request.session.get(state_key)
    if not isinstance(state, dict) or time.time() - float(state.get("at", 0)) > 600:
        state = {"value": "", "at": time.time()}
    state["value"] = secrets.token_urlsafe(32)
    state["at"] = time.time()
    state["project_id"] = project_id
    request.session[state_key] = state
    url = build_google_authorize_url(
        config["client_id"], config["redirect_uri"], state["value"], config["scopes"]
    )
    return RedirectResponse(url, status_code=303)


@public_router.get("/auth/google/callback")
async def google_oauth_callback(
    request: Request,
    db: DbDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> Any:
    if error:
        flash(request, f"Google authorization was cancelled: {error}", "error")
        return RedirectResponse("/connections", status_code=303)
    project_id = str(request.path_params.get("project_id") or get_project_id(db))
    state_key = _oauth_state_key(project_id)
    saved = request.session.get(state_key)
    request.session.pop(state_key, None)
    if (
        not isinstance(saved, dict)
        or not state
        or not hmac.compare_digest(str(saved.get("value", "")), state)
        or (saved.get("project_id") and saved["project_id"] != project_id)
    ):
        flash(request, "Invalid Google OAuth state. Try connecting again.", "error")
        return RedirectResponse("/connections", status_code=303)
    if not code:
        flash(request, "Google did not return an authorization code.", "error")
        return RedirectResponse("/connections", status_code=303)
    try:
        config = await get_oauth_config(db, get_base_url(request))
        token_data = await exchange_google_code(db, code, config["redirect_uri"])
        connection = await add_google_connection(db, token_data)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse("/connections", status_code=303)
    request.session["project_id"] = project_id
    flash(request, f"Connected Google account {connection.account or connection.label}.")
    return RedirectResponse("/connections", status_code=303)


@dashboard_router.post("/dashboard/connections/github")
async def add_github_token(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    label: Annotated[str, Form()] = "",
    token: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    try:
        connection = await add_github_connection(db, label, token)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse("/connections", status_code=303)
    flash(request, f"Connected GitHub account {connection.account or connection.label}.")
    return RedirectResponse("/connections", status_code=303)


@dashboard_router.post("/dashboard/connections/{connection_id}/activate")
async def activate_connection(connection_id: str, request: Request, db: DbDep, csrf_token: Annotated[str, Form()]) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    connection = await set_connection_active(db, connection_id)
    if connection:
        flash(request, f"{_connection_name(connection)} is now the active connected account.", "success")
    else:
        flash(request, "Connection not found.", "error")
    return RedirectResponse("/connections", status_code=303)


@dashboard_router.post("/dashboard/connections/{connection_id}/toggle")
async def toggle_connection(
    connection_id: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "false",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    enabled_now = enabled.lower() in {"1", "true", "on", "yes"}
    connection = await set_connection_enabled(db, connection_id, enabled_now)
    if connection:
        flash(
            request,
            f"{_connection_name(connection)} turned {'on' if enabled_now else 'off'}.",
            "success",
        )
    else:
        flash(request, "Connection not found.", "error")
    return RedirectResponse("/connections", status_code=303)


@dashboard_router.post("/dashboard/connections/{connection_id}/delete")
async def remove_connection(connection_id: str, request: Request, db: DbDep, csrf_token: Annotated[str, Form()]) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    existing = await get_connection(db, connection_id)
    name = _connection_name(existing) if existing else "account"
    deleted = await delete_connection(db, connection_id)
    flash(
        request,
        f"Removed {name}." if deleted else "Connection not found.",
        "success" if deleted else "error",
    )
    return RedirectResponse("/connections", status_code=303)


@dashboard_router.post("/dashboard/tools/permissions")
async def save_tool_permissions(request: Request, db: DbDep, csrf_token: Annotated[str, Form()]) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    await ensure_tool_permissions(db)
    granted: set[tuple[str, str]] = set()
    for key, value in request.form().items():
        if key.startswith("grant:") and value.lower() in {"1", "on", "true", "yes"}:
            parts = key.split(":", 2)
            if len(parts) == 3:
                granted.add((parts[1], parts[2]))
    from app.services.integrations import BUILTIN_INTEGRATIONS

    for integration in BUILTIN_INTEGRATIONS:
        for tool in integration.get("tools", []):
            name = tool.get("name") if isinstance(tool, dict) else None
            if name:
                await set_tool_permission(
                    db, integration["key"], name, (integration["key"], name) in granted
                )
    flash(request, "Tool permissions saved.")
    return RedirectResponse("/connections", status_code=303)
