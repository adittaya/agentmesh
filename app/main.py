"""AgentMesh FastAPI application entrypoint."""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncIterator

from fastapi import Depends, FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.config import BASE_DIR, settings
from app.database import engine, get_db, init_db
from app.exceptions import AppError
from app.features.packages.router import router as package_router
from app.middleware import (
    PathNormalizationMiddleware,
    SimpleRateLimitMiddleware,
    TrustedProxyHeadersMiddleware,
)
from app.routers import (
    accounts,
    agent_files,
    ai_admin,
    ai_bridge,
    ai_gateway,
    ai_mcp,
    api,
    colab,
    connections,
    dashboard,
    github_mcp,
    google_drive,
    integrations,
    mcp_public,
    orchestrate,
    projects,
    ui_actions,
    universal_api,
    workspace_pages,
)
from app.services.bridge import BridgeClient
from app.services.files import (
    cleanup_worker,
    ensure_supabase_bucket,
    mark_stale_tasks_interrupted,
)
from app.services.projects import (
    ensure_default_project,
    list_projects,
    seed_project_records,
)
from app.services.seed import seed_default_profile

logging.basicConfig(
    level=logging.DEBUG if settings.debug else logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def _scheduled_ai_scan_worker(interval_seconds: int = 900) -> None:
    """Periodically run opt-in scheduled AI model scans.

    Providers only participate when their configuration sets
    ``scan_interval_hours``; otherwise this worker is a cheap no-op. It never
    makes inference calls — discovery only reads provider model lists.
    """

    from app.ai.scanner import run_due_scheduled_scans

    while True:
        await asyncio.sleep(interval_seconds)
        try:
            reports = await run_due_scheduled_scans()
            for report in reports:
                logger.info(
                    "Scheduled AI scan for %s finished: %s",
                    report.get("provider_key"),
                    report.get("status"),
                )
        except Exception:
            logger.exception("Scheduled AI scan worker error; continuing.")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings.ensure_directories()
    settings.log_security_warnings()
    await init_db()
    try:
        from app.ai.catalog import load_capability_definitions

        registered = await load_capability_definitions()
        if registered:
            logger.info("Re-registered %s custom capability definition(s).", registered)
    except Exception:
        logger.exception("Failed to load custom capability definitions; continuing startup.")
    if settings.supabase_storage_enabled:
        try:
            await ensure_supabase_bucket()
        except Exception:
            logger.exception("Supabase Storage bucket check failed; uploads may fail.")
    await seed_default_profile()
    try:
        from app.database import AsyncSessionLocal

        async with AsyncSessionLocal() as _db:
            await ensure_default_project(_db)
            for _project in await list_projects(_db):
                await seed_project_records(_db, _project.id)
            # Guarantee the permanent "Default" model profile exists.
            from app.ai.catalog import ensure_default_profile

            if await ensure_default_profile(_db) is not None:
                logger.info("Default model profile is present.")
            from app.services.accounts import repair_oauth_client_ids

            repaired = await repair_oauth_client_ids(_db)
            if repaired:
                logger.warning("Repaired %s malformed Google OAuth client id(s).", repaired)
    except Exception:
        logger.exception("Failed to seed built-in integrations; continuing startup.")
    stale = await mark_stale_tasks_interrupted()
    if stale:
        logger.warning("Marked %s interrupted task(s) as failed on startup.", stale)

    app.state.bridge = BridgeClient()
    cleanup_task: asyncio.Task[None] | None = None
    if settings.cleanup_enabled:
        cleanup_task = asyncio.create_task(cleanup_worker(), name="agent-file-cleanup")
        logger.info(
            "File retention worker started (TTL=%s days, interval=%ss).",
            settings.file_ttl_days,
            settings.cleanup_interval_seconds,
        )
    scan_task = asyncio.create_task(
        _scheduled_ai_scan_worker(), name="ai-scheduled-scans"
    )
    try:
        yield
    finally:
        if cleanup_task is not None:
            cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup_task
        scan_task.cancel()
        with suppress(asyncio.CancelledError):
            await scan_task
        await app.state.bridge.close()
        await engine.dispose()


app = FastAPI(
    title="AgentMesh",
    description=(
        "A unified, extensible MCP bridge platform for AI agents. "
        "Website-managed connections, modular integrations, MCP-style tools, "
        "auto-wake orchestration, and a configurable-retention file dropzone."
    ),
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url=None,
)

if settings.trust_proxy_headers:
    app.add_middleware(TrustedProxyHeadersMiddleware)
app.add_middleware(PathNormalizationMiddleware)
app.add_middleware(SimpleRateLimitMiddleware)

# CORS for browser-based AI clients (OpenAI SDK in browser, etc.).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-Id"],
)

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="agentmesh_session",
    max_age=12 * 60 * 60,
    same_site="lax",
    https_only=settings.cookie_secure,
)

app.mount("/static", StaticFiles(directory=BASE_DIR / "app" / "static"), name="static")

app.include_router(api.router)
app.include_router(orchestrate.router)
app.include_router(agent_files.router)
app.include_router(integrations.api_router)
app.include_router(colab.router)
app.include_router(universal_api.router)
app.include_router(github_mcp.router)
app.include_router(google_drive.router)
app.include_router(package_router)
app.include_router(mcp_public.router)
app.include_router(ai_gateway.router)
app.include_router(ai_gateway.profile_router)
app.include_router(ai_gateway.root_router)
app.include_router(ai_bridge.router)
app.include_router(projects.router)
app.include_router(projects.public_router)
app.include_router(accounts.public_router)
app.include_router(connections.public_router)
app.include_router(accounts.dashboard_router)
app.include_router(connections.dashboard_router)
app.include_router(dashboard.public_router)
app.include_router(dashboard.router)
app.include_router(integrations.dashboard_router)
app.include_router(ui_actions.router)
app.include_router(workspace_pages.router)
app.include_router(ai_admin.dashboard_router)
app.include_router(ai_admin.api_router)
app.include_router(ai_mcp.router)

# Project-prefixed copies of the machine-facing APIs. They share handlers with
# the unprefixed routes; get_db() scopes each request from the path parameter.
for _project_api_router in (
    ai_admin.api_router,
    api.router,
    orchestrate.router,
    agent_files.router,
    integrations.api_router,
    colab.router,
    universal_api.router,
    github_mcp.router,
    google_drive.router,
    package_router,
    dashboard.public_router,
    connections.public_router,
    connections.dashboard_router,
    integrations.dashboard_router,
    # Human-facing page routers also get the project-prefixed copy so that
    # /{project_id}/dashboard, /{project_id}/account, /{project_id}/signup and
    # /{project_id}/workspace/... resolve instead of falling through to the
    # catch-all 404. They share handlers with the unprefixed routes; get_db()
    # scopes each request from the path parameter.
    accounts.public_router,
    accounts.dashboard_router,
    dashboard.router,
    workspace_pages.router,
    # projects.router is mounted at root (line 216) and prefixed below. Its
    # {project_id} path parameters were renamed to {target_id} in
    # app/routers/projects.py to avoid a duplicate parameter once the router
    # carries the /{project_id} prefix.
    projects.router,
):
    app.include_router(
        _project_api_router,
        prefix="/{project_id}",
        include_in_schema=False,
    )


@app.middleware("http")
async def request_id_middleware(request: Request, call_next: Any) -> Any:
    """Add a request ID to every response for distributed tracing."""

    request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers.setdefault("X-Request-Id", request_id)
    return response


@app.middleware("http")
async def security_headers(request: Request, call_next: Any) -> Any:
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "font-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'self'; "
        "form-action 'self' https://accounts.google.com",
    )
    if settings.cookie_secure or (settings.public_base_url or "").startswith("https://"):
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    path = request.url.path
    # Machine-facing MCP responses must never be cached, including the
    # project-prefixed paths and the dedicated tool endpoints.
    if path.endswith("/MCP") or "/MCP/" in path:
        response.headers["Cache-Control"] = "no-store"
    segments = [part for part in path.split("/") if part]
    prefixed_page = (
        len(segments) >= 2
        and segments[1] in {
            "dashboard",
            "agent-guide",
            "keys",
            "mcp",
            "files",
            "integrations",
            "developer",
            "security",
            "colab",
            "agent.md",
            "connections",
            "projects",
            "token-manager",
            "account",
        }
    )
    if (
        prefixed_page
        or path == "/"
        or path.startswith("/dashboard")
        or path.startswith("/agent-guide")
        or path.startswith("/keys")
        or path.startswith("/mcp")
        or path.startswith("/files")
        or path.startswith("/integrations")
        or path.startswith("/connections")
        or path.startswith("/token-manager")
        or path.startswith("/account")
        or path.startswith("/projects")
        or path.startswith("/developer")
        or path.startswith("/security")
        or path.startswith("/colab")
        or path.startswith("/agent.md")
    ):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
async def healthz(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    """Public liveness/readiness summary (never includes secrets).

    HEAD mirrors GET's status with an empty body, so uptime monitors that are
    stuck on their default HEAD request work without a paid plan.
    """

    try:
        await db.execute(text("SELECT 1"))
        database_ok = True
    except Exception:
        database_ok = False

    bridge = getattr(app.state, "bridge", None)
    bridge_online = False
    bridge_retired = False
    bridge_info: dict[str, Any] = {}
    if bridge is not None:
        try:
            bridge_info = await bridge.health()
            bridge_retired = bridge_info.get("status") == "retired"
            bridge_online = not bridge_retired
        except Exception:
            bridge_online = False
            bridge_retired = False

    healthy = database_ok and (bridge_online or bridge_retired)
    status_code = 200 if healthy else 503
    if request.method == "HEAD":
        return Response(status_code=status_code)
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "ok" if healthy else "degraded",
            "database": "ok" if database_ok else "error",
            "bridge": "retired" if bridge_retired else ("online" if bridge_online else "offline"),
            "bridge_info": bridge_info,
            "mock": bool(bridge_info.get("mock")),
        },
    )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(BASE_DIR / "app" / "static" / "favicon.svg")


@app.get("/robots.txt", include_in_schema=False)
async def robots() -> Any:
    return RedirectResponse("/static/robots.txt", status_code=307)


@app.get("/{project_id}/", include_in_schema=False)
async def project_root_redirect(project_id: str) -> RedirectResponse:
    """Redirect /{project_id}/ to /{project_id}/dashboard."""
    return RedirectResponse(f"/{project_id}/dashboard", status_code=307)


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"], include_in_schema=False)
async def catch_all_debug(request: Request, path: str) -> JSONResponse:
    """Catch-all for unmatched routes: logs method, path, headers and returns 404.

    Helps troubleshoot client mismatches (wrong base URL, missing /v1, etc.).
    Registered last so all specific routes take precedence.
    """
    logger.warning(
        "Unmatched route: %s %s | headers=%s",
        request.method,
        request.url.path,
        dict(request.headers),
    )
    return JSONResponse(
        status_code=404,
        content={
            "error": {
                "message": f"No route matches {request.method} {request.url.path}.",
                "type": "not_found_error",
                "code": "route_not_found",
                "details": {
                    "method": request.method,
                    "path": request.url.path,
                    "suggested_base": "https://agentmesh-y4mf.onrender.com/v1",
                },
            }
        },
    )


@app.exception_handler(AppError)
async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": exc.code,
                "message": exc.message,
                "details": exc.details,
            }
        },
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    _request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    detail = exc.detail if isinstance(exc.detail, str) else "Request failed."
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": f"http_{exc.status_code}",
                "message": detail,
                "details": {},
            }
        },
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _request: Request, exc: RequestValidationError
) -> JSONResponse:
    errors = [
        {
            "loc": list(error.get("loc", [])),
            "msg": error.get("msg", "Invalid value."),
            "type": error.get("type", "value_error"),
        }
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=getattr(
            status, "HTTP_422_UNPROCESSABLE_CONTENT", 422
        ),
        content={
            "error": {
                "code": "validation_error",
                "message": "Request validation failed.",
                "details": {"errors": errors},
            }
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled exception")
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "internal_error",
                "message": "An internal server error occurred.",
                "details": {},
            }
        },
    )
