"""Website-managed provider connections and MCP tool permissions."""

from __future__ import annotations

import hmac
import logging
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
    google_token_status,
    list_connections,
    list_tool_permissions,
    mint_colab_access_token,
    save_oauth_config,
    set_connection_active,
    set_connection_enabled,
    set_tool_permission,
)
from app.services.integrations import integration_public, list_integrations
from app.templating import flash, get_base_url, render

DbDep = Annotated[AsyncSession, Depends(get_db)]

logger = logging.getLogger(__name__)
public_router = APIRouter(include_in_schema=False)
dashboard_router = APIRouter(include_in_schema=False, dependencies=[Depends(require_site_auth)])

OAUTH_STATE_KEY = "_google_oauth_state"
TOKEN_MANAGER_PATH = "/token-manager"
OAUTH_INTENT_CONNECT = "connect"
OAUTH_INTENT_REFRESH_TOKEN = "refresh_token"


def _oauth_state_key(project_id: str) -> str:
    return f"{OAUTH_STATE_KEY}:{project_id}"


def _oauth_return_path(intent: str) -> str:
    return TOKEN_MANAGER_PATH if intent == OAUTH_INTENT_REFRESH_TOKEN else "/connections"


def _no_store(response: Any) -> Any:
    """Keep one-time token responses out of browser and CDN caches."""

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _start_google_authorization(
    request: Request, db: Any, config: dict[str, Any], intent: str, return_to: str = ""
) -> str:
    """Create the existing per-project OAuth state and return Google's URL."""

    project_id = get_project_id(db)
    state_key = _oauth_state_key(project_id)
    state = request.session.get(state_key)
    if not isinstance(state, dict) or time.time() - float(state.get("at", 0)) > 600:
        state = {"value": "", "at": time.time()}
    state["value"] = secrets.token_urlsafe(32)
    state["at"] = time.time()
    state["project_id"] = project_id
    state["intent"] = intent
    if return_to.startswith("/console"):
        state["return_to"] = return_to
    else:
        state.pop("return_to", None)
    request.session[state_key] = state
    return build_google_authorize_url(
        config["client_id"], config["redirect_uri"], state["value"], config["scopes"]
    )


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

    def _status(label: str, tone: str, detail: str, account: str = "") -> dict[str, str]:
        return {"label": label, "tone": tone, "detail": detail, "account": account}

    active_google = next((c for c in google if c["is_active"] and c["is_enabled"]), None)
    failed_google = next(
        (c for c in google if c["status"] in {"error", "expired", "disconnected"}), None
    )
    if failed_google:
        google_status = _status(
            "Needs attention",
            "status-bad",
            "A saved Google account reported a problem. Review it below and reconnect if needed.",
        )
    elif active_google:
        token_status = await google_token_status(db)
        if token_status.get("connected") and not token_status.get("drive_scope_ok"):
            google_status = _status(
                "Connected (Colab only)",
                "status-warn",
                "This Google account is active for Colab, but Drive permissions were not granted. "
                "Reconnect it and tick the Drive access boxes to enable the Drive MCP.",
                str(active_google["account"] or active_google["label"] or "Google account"),
            )
        else:
            google_status = _status(
                "Connected",
                "status-ok",
                "This Google account is active. Colab and Drive tools can use it.",
                str(active_google["account"] or active_google["label"] or "Google account"),
            )
    elif google:
        google_status = _status(
            "Saved",
            "status-warn",
            "A Google account is saved but not active. Select it below to use it.",
        )
    elif oauth_config["configured"]:
        google_status = _status(
            "Credentials saved",
            "status-warn",
            "OAuth client credentials are saved. Connect a Google account to finish setup.",
        )
    else:
        google_status = _status(
            "Not configured",
            "",
            "Save a Google client ID and secret, then connect an account.",
        )

    active_github = next((c for c in github if c["is_active"] and c["is_enabled"]), None)
    if active_github:
        github_status = _status(
            "Connected",
            "status-ok",
            "This GitHub token is active and available to agents.",
            str(active_github["account"] or active_github["label"] or "GitHub account"),
        )
    elif github:
        github_status = _status(
            "Saved", "status-warn", "A GitHub token is saved but not active. Select it below."
        )
    else:
        github_status = _status(
            "Not connected", "", "Add a GitHub token to enable repository and package tools."
        )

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
        google_status=google_status,
        github_status=github_status,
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
    # The console passes ?project=<id> because it manages every project from one
    # page; the dashboard keeps using the project selected in the session.
    requested = str(request.query_params.get("project") or "").strip()
    if requested:
        from app.models import Project
        from app.project_context import set_project_id

        if await db.get(Project, requested) is not None:
            set_project_id(db, requested)
            request.session["project_id"] = requested
    config = await get_oauth_config(db, get_base_url(request))
    if not config["configured"]:
        flash(request, "Add your Google OAuth client ID and secret first.", "error")
        return RedirectResponse("/connections", status_code=303)
    url = _start_google_authorization(
        request,
        db,
        config,
        OAUTH_INTENT_CONNECT,
        return_to=str(request.query_params.get("next") or ""),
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
    """Google OAuth callback — handles both /auth/google/callback and
    /{project_id}/auth/google/callback (via router prefix). Every failure path
    returns a redirect with a flash message so the browser never sees a raw
    JSON error page."""

    # Resolve the project: explicit path param (from {project_id} prefix) wins,
    # then the DB-scoped project, then the default project. Never raise here —
    # fallback to "default".
    try:
        path_project_id = request.path_params.get("project_id")
        resolved_project_id = str(path_project_id or get_project_id(db)) or "default"
    except Exception:
        logger.exception("Failed to resolve project for Google OAuth callback")
        resolved_project_id = "default"

    try:
        state_key = _oauth_state_key(resolved_project_id)
        saved = request.session.get(state_key)
        intent = OAUTH_INTENT_CONNECT
        if isinstance(saved, dict) and saved.get("intent") in {
            OAUTH_INTENT_CONNECT,
            OAUTH_INTENT_REFRESH_TOKEN,
        }:
            intent = str(saved["intent"])
        return_path = _oauth_return_path(intent)
        if isinstance(saved, dict) and str(saved.get("return_to") or "").startswith("/console"):
            return_path = str(saved["return_to"])
        if error:
            try:
                request.session.pop(state_key, None)
            except Exception:
                pass
            flash(request, f"Google authorization was cancelled: {error}", "error")
            return RedirectResponse(return_path, status_code=303)
        try:
            request.session.pop(state_key, None)
        except Exception:
            pass
        if (
            not isinstance(saved, dict)
            or not state
            or not hmac.compare_digest(str(saved.get("value", "")), state)
            or (saved.get("project_id") and saved["project_id"] != resolved_project_id)
        ):
            flash(request, "Invalid Google OAuth state. Try connecting again.", "error")
            return RedirectResponse(return_path, status_code=303)
        if not code:
            flash(request, "Google did not return an authorization code.", "error")
            return RedirectResponse(return_path, status_code=303)

        config = await get_oauth_config(db, get_base_url(request))
        token_data = await exchange_google_code(db, code, config["redirect_uri"])
        if intent == OAUTH_INTENT_REFRESH_TOKEN and not str(
            token_data.get("refresh_token") or ""
        ).strip():
            # Do not overwrite a working connection with a token-less one.
            raise AppError(
                "Google did not return a refresh token. Revoke this app's access in your "
                "Google account, then generate the refresh token again. Your existing "
                "connection was left unchanged.",
                status_code=502,
                code="google_refresh_token_missing",
            )
        connection = await add_google_connection(db, token_data)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse(return_path, status_code=303)
    except Exception:
        logger.exception(
            "Unexpected error during Google OAuth callback for project '%s'", resolved_project_id
        )
        flash(
            request,
            "Google sign-in failed while saving your connection. Please check your OAuth Client ID/Secret "
            "in Connected accounts and try again.",
            "error",
        )
        return RedirectResponse(return_path, status_code=303)

    # Post-success: persist project context and render the appropriate response.
    try:
        request.session["project_id"] = resolved_project_id
    except Exception:
        pass
    if intent == OAUTH_INTENT_REFRESH_TOKEN:
        refresh_token = str(token_data.get("refresh_token") or "")
        if not refresh_token:
            flash(
                request,
                "Google did not return a refresh token. Revoke this app's access in your "
                "Google account, then generate the refresh token again.",
                "error",
            )
            return RedirectResponse(TOKEN_MANAGER_PATH, status_code=303)
        return await _render_token_manager(request, db, refresh_token=refresh_token)
    flash(request, f"Connected Google account {connection.account or connection.label}.")
    return RedirectResponse("/connections", status_code=303)


async def _render_token_manager(
    request: Request,
    db: Any,
    *,
    refresh_token: str = "",
    access_token: dict[str, Any] | None = None,
) -> Any:
    """Render the project Token Manager, with a secret in at most one response."""

    response = render(
        request,
        "token_manager.html",
        token_status=await google_token_status(db),
        oauth_config=await get_oauth_config(db, get_base_url(request)),
        refresh_token=refresh_token,
        access_token=access_token,
        current_page="token_manager",
    )
    return _no_store(response)


@dashboard_router.get(TOKEN_MANAGER_PATH)
async def token_manager_page(request: Request, db: DbDep) -> Any:
    return await _render_token_manager(request, db)


@dashboard_router.post("/dashboard/google/token/refresh-token/start")
async def start_google_refresh_token(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
) -> Any:
    """Start the existing OAuth flow again to obtain a fresh refresh token."""

    _csrf_guard(request, csrf_token)
    config = await get_oauth_config(db, get_base_url(request))
    if not config["configured"]:
        flash(request, "Add your Google OAuth client ID and secret first.", "error")
        return RedirectResponse("/connections", status_code=303)
    url = _start_google_authorization(request, db, config, OAUTH_INTENT_REFRESH_TOKEN)
    return RedirectResponse(url, status_code=303)


@dashboard_router.post("/dashboard/google/token/access")
async def generate_google_access_token(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
) -> Any:
    """Mint a fresh access token with the encrypted per-project refresh token."""

    _csrf_guard(request, csrf_token)
    try:
        minted = await mint_colab_access_token(db)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse(TOKEN_MANAGER_PATH, status_code=303)
    if minted is None:
        flash(request, "Connect an active Google account before generating a token.", "error")
        return RedirectResponse("/connections", status_code=303)
    return await _render_token_manager(request, db, access_token=minted)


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


# ── Edge-console bridge ───────────────────────────────────────────────────────
# The /console UI is served by the Cloudflare worker. These JSON endpoints let
# it read and change the website's Google settings (the store MCP execution
# actually uses) after the worker proves its session at /api/console/whoami.
# They are registered on public_router so the /{project_id} copies work too.


@public_router.get("/api/v1/console/google")
async def console_google_state(
    request: Request,
    db: DbDep,
    _owner: Annotated[str, Depends(require_site_auth)],
) -> dict[str, Any]:
    """Google OAuth config and connections for the request's project."""

    config = await get_oauth_config(db, get_base_url(request))
    connections = [
        connection_public(row) for row in await list_connections(db, "colab")
    ]
    return {
        "ok": True,
        "project_id": get_project_id(db),
        "oauth": config,
        "connections": connections,
    }


@public_router.post("/api/v1/console/oauth-config")
async def console_save_oauth(
    request: Request,
    db: DbDep,
    _owner: Annotated[str, Depends(require_site_auth)],
) -> dict[str, Any]:
    body = await request.json()
    await save_oauth_config(
        db,
        str(body.get("client_id") or ""),
        str(body.get("client_secret") or ""),
        str(body.get("redirect_uri") or ""),
        str(body.get("scopes") or ""),
    )
    return {"ok": True, "oauth": await get_oauth_config(db, get_base_url(request))}


@public_router.post("/api/v1/console/connections/{connection_id}/activate")
async def console_activate_connection(
    connection_id: str,
    db: DbDep,
    _owner: Annotated[str, Depends(require_site_auth)],
) -> dict[str, Any]:
    connection = await set_connection_active(db, connection_id)
    if connection is None:
        raise HTTPException(status_code=404, detail="Connection not found.")
    return {"ok": True, "connection": connection_public(connection)}


@public_router.delete("/api/v1/console/connections/{connection_id}")
async def console_delete_connection(
    connection_id: str,
    db: DbDep,
    _owner: Annotated[str, Depends(require_site_auth)],
) -> dict[str, Any]:
    if not await delete_connection(db, connection_id):
        raise HTTPException(status_code=404, detail="Connection not found.")
    return {"ok": True}
