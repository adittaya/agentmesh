"""Jinja2 environment, template helpers, flash messages and URL utilities."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import BASE_DIR, settings
from app.security import get_csrf_token

TEMPLATES_DIR = BASE_DIR / "app" / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def timeago(value: datetime | None) -> str:
    value = _as_utc(value)
    if value is None:
        return "—"
    seconds = max(0, int((datetime.now(timezone.utc) - value).total_seconds()))
    if seconds < 45:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    if seconds < 86400 * 30:
        return f"{seconds // 86400}d ago"
    return value.strftime("%b %d, %Y")


def datetime_utc(value: datetime | None, fmt: str = "%Y-%m-%d %H:%M UTC") -> str:
    value = _as_utc(value)
    return value.strftime(fmt) if value else "—"


def datetime_local(value: datetime | None) -> str:
    value = _as_utc(value)
    return value.isoformat() if value else ""


templates.env.filters["timeago"] = timeago


def timeuntil(value: datetime | None) -> str:
    value = _as_utc(value)
    if value is None:
        return "—"
    seconds = int((value - datetime.now(timezone.utc)).total_seconds())
    if seconds <= 0:
        return "expired"
    if seconds < 3600:
        return f"in {max(1, seconds // 60)}m"
    if seconds < 86400:
        return f"in {seconds // 3600}h"
    return f"in {seconds // 86400}d"


templates.env.filters["timeuntil"] = timeuntil
templates.env.filters["datetime_utc"] = datetime_utc
templates.env.filters["datetime_local"] = datetime_local
templates.env.globals["app_name"] = settings.app_name
templates.env.globals["current_year"] = datetime.now(timezone.utc).year
templates.env.globals["environment"] = settings.environment
templates.env.globals["file_ttl_days"] = settings.file_ttl_days
templates.env.globals["max_upload_bytes"] = settings.max_upload_bytes


def get_base_url(request: Request) -> str:
    return (settings.public_base_url or str(request.base_url)).rstrip("/")


def flash(request: Request, message: str, category: str = "success") -> None:
    items = request.session.setdefault("_flashes", [])
    items.append({"message": message, "category": category})
    request.session["_flashes"] = items[-10:]


def _pop_flashes(request: Request) -> list[dict[str, str]]:
    return request.session.pop("_flashes", [])


def render(
    request: Request,
    template_name: str,
    *,
    status_code: int = 200,
    **context: Any,
) -> HTMLResponse:
    """Render a template with the shared dashboard context."""

    base_url = get_base_url(request)
    context.update(
        {
            "request": request,
            "csrf_token": get_csrf_token(request),
            "flashes": _pop_flashes(request),
            "api_base_url": base_url,
            "api_token_configured": settings.api_auth_enabled,
            "dashboard_auth_enabled": settings.dashboard_auth_enabled,
            "environment": settings.environment,
            "file_ttl_days": settings.file_ttl_days,
            "max_upload_bytes": settings.max_upload_bytes,
            "public_base_url": base_url,
            "bridge_url": settings.bridge_url,
            "control_api_token": settings.control_api_token,
            "api_token_masked": (
                f"••••••••{settings.control_api_token[-4:]}"
                if settings.control_api_token
                else "not configured"
            ),
        }
    )
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
        status_code=status_code,
    )


def render_partial(
    request: Request,
    template_name: str,
    **context: Any,
) -> HTMLResponse:
    context.setdefault("request", request)
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
    )


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
