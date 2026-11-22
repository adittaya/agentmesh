"""Integration registry and MCP connection management APIs/UI routes."""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.exceptions import AppError
from app.security import require_api_scope, require_site_auth, validate_csrf
from app.services.accounts import list_connections, list_tool_permissions, mint_colab_access_token
from app.services.api_keys import EXPIRY_OPTIONS, key_rows, list_api_keys
from app.services.integrations import (
    get_integration,
    integration_public,
    list_integrations,
    set_integration_enabled,
    test_integration,
    update_integration_config,
)
from app.templating import flash, get_project_base_url, render

DbDep = Annotated[AsyncSession, Depends(get_db)]

api_router = APIRouter(prefix="/api/v1/integrations", tags=["Integrations"], dependencies=[Depends(require_api_scope("integrations"))])
dashboard_router = APIRouter(include_in_schema=False, dependencies=[Depends(require_site_auth)])


def _csrf_guard(request: Request, token: str) -> None:
    if not validate_csrf(request, token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token. Reload and try again.")


@api_router.get("")
async def api_list_integrations(db: DbDep) -> dict[str, Any]:
    records = await list_integrations(db)
    return {"integrations": [integration_public(r) for r in records]}


@api_router.get("/tools")
async def api_tool_registry(db: DbDep) -> dict[str, Any]:
    records = await list_integrations(db)
    tools = []
    for r in records:
        for t in integration_public(r).get("tools", []):
            tools.append({"integration": r.key, "integration_name": r.name, "enabled": bool(r.enabled), **t})
    return {"tools": tools, "count": len(tools)}


@api_router.get("/{key}")
async def api_get_integration(key: str, db: DbDep) -> dict[str, Any]:
    rec = await get_integration(db, key)
    if rec is None:
        raise HTTPException(status_code=404, detail="Integration not found.")
    return {"integration": integration_public(rec)}


@api_router.post("/{key}/test")
async def api_test_integration(key: str, db: DbDep) -> dict[str, Any]:
    rec = await test_integration(db, key)
    if rec is None:
        raise HTTPException(status_code=404, detail="Integration not found.")
    return {"integration": integration_public(rec)}


@dashboard_router.get("/integrations")
async def integrations_page(request: Request, db: DbDep) -> Any:
    records = await list_integrations(db)
    return render(
        request,
        "integrations.html",
        integrations=[integration_public(r) for r in records],
        current_page="integrations",
    )


@dashboard_router.post("/dashboard/integrations/{key}/toggle")
async def toggle_integration(
    key: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    enabled: Annotated[str, Form()] = "false",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    rec = await set_integration_enabled(db, key, enabled.lower() in {"1", "true", "on", "yes"})
    if rec is None:
        flash(request, f"Integration {key} not found.", "error")
    else:
        flash(request, f"{rec.name} {'enabled' if rec.enabled else 'disabled'}.")
    return RedirectResponse("/integrations", status_code=303)


@dashboard_router.post("/dashboard/integrations/{key}/config")
async def configure_integration(
    key: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    config_json: Annotated[str, Form()] = "{}",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    try:
        cfg = json.loads(config_json or "{}")
        if not isinstance(cfg, dict):
            raise ValueError("Configuration must be a JSON object.")
    except Exception as exc:
        flash(request, f"Invalid configuration JSON: {exc}", "error")
        return RedirectResponse("/integrations", status_code=303)
    rec = await update_integration_config(db, key, cfg)
    if rec is None:
        flash(request, f"Integration {key} not found.", "error")
    else:
        flash(request, f"{rec.name} configuration updated.")
    return RedirectResponse("/integrations", status_code=303)


@dashboard_router.post("/dashboard/integrations/github_mcp/controls")
async def configure_github_controls(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    toolsets: Annotated[str, Form()] = "",
    tools: Annotated[str, Form()] = "",
    exclude_tools: Annotated[str, Form()] = "",
    readonly: Annotated[str, Form()] = "",
    lockdown: Annotated[str, Form()] = "",
    insiders: Annotated[str, Form()] = "",
    features: Annotated[str, Form()] = "",
    endpoint: Annotated[str, Form()] = "",
    rest_endpoint: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Save structured GitHub MCP and REST controls from the website."""

    _csrf_guard(request, csrf_token)
    rec = await get_integration(db, "github_mcp")
    if rec is None:
        flash(request, "GitHub MCP integration is not registered.", "error")
        return RedirectResponse("/integrations", status_code=303)

    headers: dict[str, str] = {}
    _HEADER_FIELDS = (
        ("X-MCP-Toolsets", toolsets),
        ("X-MCP-Tools", tools),
        ("X-MCP-Exclude-Tools", exclude_tools),
        ("X-MCP-Readonly", readonly),
        ("X-MCP-Lockdown", lockdown),
        ("X-MCP-Insiders", insiders),
        ("X-MCP-Features", features),
    )
    for header, value in _HEADER_FIELDS:
        if value.strip():
            headers[header] = value.strip()

    patch: dict[str, Any] = {"headers": headers}
    if endpoint.strip():
        patch["endpoint"] = endpoint.strip()
    if rest_endpoint.strip():
        patch["rest_endpoint"] = rest_endpoint.strip()
    await update_integration_config(db, "github_mcp", patch)
    flash(request, "GitHub controls updated.")
    return RedirectResponse("/integrations", status_code=303)


@dashboard_router.post("/dashboard/integrations/{key}/test")
async def test_integration_action(
    key: str,
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    rec = await test_integration(db, key)
    if rec is None:
        flash(request, f"Integration {key} not found.", "error")
    elif rec.last_error:
        flash(request, f"{rec.name}: {rec.last_error}", "error")
    else:
        flash(request, f"{rec.name} configuration check completed.")
    return RedirectResponse("/integrations", status_code=303)


@dashboard_router.get("/developer")
async def developer_console(request: Request, db: DbDep) -> Any:
    records = await list_integrations(db)
    base_url = get_project_base_url(request)
    keys = key_rows(await list_api_keys(db), base_url)
    return render(
        request,
        "developer.html",
        base_url=base_url,
        integrations=[integration_public(r) for r in records],
        keys=keys,
        key_expiry_options=EXPIRY_OPTIONS,
        current_page="developer",
    )


@dashboard_router.get("/security")
async def security_page(request: Request, db: DbDep) -> Any:
    base_url = get_project_base_url(request)
    keys = key_rows(await list_api_keys(db), base_url)
    records = [integration_public(r) for r in await list_integrations(db)]
    return render(
        request,
        "security.html",
        base_url=base_url,
        keys=keys,
        integrations=records,
        connections=await list_connections(db),
        permissions=await list_tool_permissions(db),
        current_page="security",
    )


@dashboard_router.get("/colab")
async def colab_console(request: Request, db: DbDep) -> Any:
    from app.routers.colab import COLAB_TOOLS

    rec = await get_integration(db, "colab_gpu")
    permissions = (await list_tool_permissions(db)).get("colab_gpu", {})
    return render(
        request,
        "colab.html",
        integration=integration_public(rec) if rec else None,
        tools=[
            {"name": name, "enabled": permissions.get(name, True)}
            for name in sorted(COLAB_TOOLS)
        ],
        current_page="colab",
    )


def _render_colab_token(request: Request, minted: dict[str, Any] | None = None) -> Any:
    """Render the token page. A minted token appears in exactly one response."""

    return render(request, "colab_token.html", token=minted, current_page="colab")


@dashboard_router.get("/colab/token")
async def colab_token_page(request: Request) -> Any:
    return _render_colab_token(request)


@dashboard_router.post("/dashboard/colab/token")
async def generate_colab_token(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
) -> Any:
    """Mint a fresh access token from the stored Google refresh token.

    The result is rendered directly instead of redirected or flashed so the
    token is never placed in a URL, session, flash message or log.
    """

    _csrf_guard(request, csrf_token)
    try:
        minted = await mint_colab_access_token(db)
    except AppError as exc:
        flash(request, exc.message, "error")
        return RedirectResponse("/colab/token", status_code=303)
    if minted is None:
        flash(request, "Connect an active Google account before generating a token.", "error")
        return RedirectResponse("/connections", status_code=303)
    return _render_colab_token(request, minted)
