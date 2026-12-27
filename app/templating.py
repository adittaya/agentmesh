"""Jinja2 environment, template helpers, flash messages and URL utilities."""

from __future__ import annotations

import hashlib
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.config import BASE_DIR, settings
from app.project_context import DEFAULT_PROJECT_ID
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


def _matches(value: Any, pattern: str) -> bool:
    """Jinja ``match`` test: True when *value* matches the regex *pattern*."""

    return re.search(pattern, str(value)) is not None


templates.env.tests["match"] = _matches
templates.env.globals["app_name"] = settings.app_name
templates.env.globals["current_year"] = datetime.now(timezone.utc).year
templates.env.globals["environment"] = settings.environment
templates.env.globals["file_ttl_days"] = settings.file_ttl_days
templates.env.globals["max_upload_bytes"] = settings.max_upload_bytes


def _static_version() -> str:
    """Content hash for static assets, used as a cache-busting query string.

    The app is fronted by a CDN that caches `/static/*`; a content-derived
    version guarantees browsers and the edge pick up new CSS/JS after deploy
    without a manual cache purge.
    """

    digest = hashlib.sha256()
    for relative in (
        "app/static/css/app.css",
        "app/static/js/app.js",
        "app/static/js/ai.js",
        "app/static/js/ai_wizard.js",
        "app/static/js/ai_model_detail.js",
    ):
        path = BASE_DIR / relative
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(relative.encode())
    return digest.hexdigest()[:10]


templates.env.globals["static_version"] = _static_version()


def get_base_url(request: Request) -> str:
    return (settings.public_base_url or str(request.base_url)).rstrip("/")


def get_api_base_url(request: Request) -> str:
    """BIC-free base URL for client-facing API endpoints.

    Uses the request's origin (from ``X-Forwarded-Host``) so client-facing API
    URLs work whether the website is accessed via Cloudflare Pages or via
    Render directly. Falls back to ``API_PUBLIC_BASE_URL`` when the request
    host is not available.
    """

    # Use the request's origin so client-facing API URLs work whether the
    # website is accessed via Cloudflare Pages or via Render directly.
    forwarded_host = request.headers.get("x-forwarded-host")
    if forwarded_host:
        scheme = request.headers.get("x-forwarded-proto", "https")
        return f"{scheme}://{forwarded_host}".rstrip("/")

    configured = (settings.api_public_base_url or "").strip()
    if configured:
        return configured.rstrip("/")
    render_host = os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip()
    if render_host:
        return f"https://{render_host}"
    return get_base_url(request)


logging.getLogger(__name__).info(
    "API origin config: api_public_base_url=%r public_base_url=%r render_host=%r",
    settings.api_public_base_url,
    settings.public_base_url,
    os.getenv("RENDER_EXTERNAL_HOSTNAME", ""),
)


def project_prefix(request: Request) -> str:
    """Return the URL prefix for the request's active project."""

    project = getattr(request.state, "project", None)
    project_id = getattr(project, "id", DEFAULT_PROJECT_ID)
    return "" if project_id == DEFAULT_PROJECT_ID else f"/{project_id}"


def get_project_base_url(request: Request) -> str:
    """Base URL that includes the current project prefix."""

    return f"{get_base_url(request)}{project_prefix(request)}"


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

    context.update(
        {
            "request": request,
            "csrf_token": get_csrf_token(request),
            "flashes": _pop_flashes(request),
            "environment": settings.environment,
            "file_ttl_days": settings.file_ttl_days,
            "max_upload_bytes": settings.max_upload_bytes,
            "current_project": getattr(request.state, "project", None),
            "project_choices": getattr(request.state, "project_choices", []),
            "project_prefix": project_prefix(request),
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
