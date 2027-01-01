"""Owner sign-up, login and account management for the AgentMesh website."""

from __future__ import annotations

from typing import Annotated, Any

import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request, Query
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.security import (
    CSRF_SESSION_KEY,
    authenticate_api_request,
    get_csrf_token,
    require_site_auth,
    validate_csrf,
)
from app.services.accounts import (
    authenticate_owner,
    change_owner_password,
    create_owner,
    get_owner,
    get_user_by_id,
)
from app.templating import flash, render

DbDep = Annotated[AsyncSession, Depends(get_db)]

public_router = APIRouter(include_in_schema=False)
dashboard_router = APIRouter(include_in_schema=False, dependencies=[Depends(require_site_auth)])


def _csrf_guard(request: Request, token: str) -> None:
    if not validate_csrf(request, token):
        raise HTTPException(status_code=403, detail="Invalid CSRF token. Reload and try again.")


@public_router.get("/signup")
async def signup_page(request: Request, db: DbDep) -> Any:
    if await get_owner(db) is not None:
        flash(request, "The owner account already exists. Sign in instead.", "info")
        return RedirectResponse("/login", status_code=303)
    response = render(request, "auth.html", mode="signup", current_page="account")
    csrf_token = get_csrf_token(request)
    response.set_cookie(
        CSRF_SESSION_KEY,
        csrf_token,
        httponly=False,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return response


@public_router.post("/signup")
async def signup(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    confirm_password: Annotated[str, Form()] = "",
) -> Any:
    _csrf_guard(request, csrf_token)
    if password != confirm_password:
        flash(request, "Passwords do not match.", "error")
        return RedirectResponse("/signup", status_code=303)
    try:
        user = await create_owner(db, email, password)
    except Exception as exc:
        flash(request, str(getattr(exc, "message", exc)), "error")
        return RedirectResponse("/signup", status_code=303)
    request.session["site_user_id"] = user.id
    request.session.pop(CSRF_SESSION_KEY, None)
    get_csrf_token(request)
    flash(request, "Owner account created. Welcome to AgentMesh.")
    return RedirectResponse("/connections", status_code=303)


def _safe_next(value: str) -> str:
    """Accept only local redirect targets for post-login return-to."""

    value = str(value or "")
    if value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/account"


@public_router.get("/login")
async def login_page(request: Request, db: DbDep) -> Any:
    next_path = _safe_next(str(request.query_params.get("next") or ""))
    user_id = request.session.get("site_user_id")
    if user_id and await get_user_by_id(db, str(user_id)) is not None:
        return RedirectResponse(next_path, status_code=303)
    if await get_owner(db) is None:
        flash(request, "Create the owner account first.", "info")
        return RedirectResponse("/signup", status_code=303)
    response = render(
        request,
        "auth.html",
        mode="login",
        current_page="account",
        next=next_path,
        google_configured=_google_configured(),
    )
    # Set CSRF cookie as a fallback when the session cookie isn't persisted
    # across requests (e.g. Cloudflare Pages -> Render proxy).
    csrf_token = get_csrf_token(request)
    response.set_cookie(
        CSRF_SESSION_KEY,
        csrf_token,
        httponly=False,
        samesite="lax",
        secure=settings.cookie_secure,
    )
    return response


# ── Auth verification endpoint for edge callers ─────────────────────────────
# Edge workers (e.g. the Cloudflare gateway) call this to resolve a bearer
# token to its principal without duplicating auth logic. It delegates to
# authenticate_api_request so behaviour (static token, generated API keys,
# profile tokens, expiry/revocation, scope normalization) always matches the
# backend itself. Registered at both paths: the router is mounted at the root,
# so /auth/verify is canonical and /api/v1/auth/verify is the API-style alias.
@public_router.post("/auth/verify")
@public_router.post("/api/v1/auth/verify")
async def verify_api_token(
    request: Request,
    db: DbDep,
) -> Any:
    """Resolve the supplied bearer token / API key to its principal."""
    supplied = request.headers.get("authorization") or request.headers.get("x-api-key")
    if not supplied:
        return JSONResponse(
            status_code=401,
            content={
                "valid": False,
                "error": {"message": "Missing bearer token.", "code": "missing_token"},
            },
        )
    try:
        principal = await authenticate_api_request(request, db)
    except HTTPException:
        return JSONResponse(
            status_code=401,
            content={
                "valid": False,
                "error": {"message": "Invalid or missing API token.", "code": "invalid_token"},
            },
        )
    if principal.get("kind") == "anonymous":
        return JSONResponse(
            status_code=401,
            content={
                "valid": False,
                "error": {"message": "Invalid or missing API token.", "code": "invalid_token"},
            },
        )
    content: dict[str, Any] = {
        "valid": True,
        "kind": principal.get("kind"),
        "key_id": principal.get("key_id"),
        "scopes": principal.get("scopes") or [],
    }
    if principal.get("key_name"):
        content["key_name"] = principal["key_name"]
    if principal.get("profile_id"):
        content["profile_id"] = principal["profile_id"]
    return JSONResponse(status_code=200, content=content)


@public_router.post("/login")
async def login(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    next: Annotated[str, Form()] = "",
) -> Any:
    _csrf_guard(request, csrf_token)
    next_path = _safe_next(next)
    user = await authenticate_owner(db, email, password)
    if user is None:
        flash(request, "Invalid email or password.", "error")
        from urllib.parse import quote

        return RedirectResponse(f"/login?next={quote(next_path, safe='')}", status_code=303)
    request.session["site_user_id"] = user.id
    request.session.pop(CSRF_SESSION_KEY, None)
    get_csrf_token(request)
    flash(request, f"Signed in as {user.email}.")
    return RedirectResponse(next_path, status_code=303)


# ── Google OAuth login (deployment-wide shared client) ──────────────────────
# One Google OAuth Web client shared by all projects. Credentials come from
# Render environment variables GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET. No
# per-project client IDs or secrets needed.
_GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
_GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
_GOOGLE_SCOPES = "openid email profile"


def _google_configured() -> bool:
    return bool(settings.google_client_id and settings.google_client_secret)


def _google_redirect_uri(request: Request) -> str:
    """Stable callback URL derived from the configured public base URL."""

    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return f"{base}/auth/google/callback"


def _store_oauth_state(request: Request, project_id: str) -> str:
    """Create a single-use state token that binds the originating project."""

    state = secrets.token_urlsafe(32)
    request.session[f"_google_oauth_state:{state}"] = project_id
    request.session["_google_oauth_state_latest"] = state
    return state


def _consume_oauth_state(request: Request, state: str) -> str | None:
    """Validate and consume a state token, returning the originating project."""

    stored = request.session.get(f"_google_oauth_state:{state}")
    if not stored:
        return None
    request.session.pop(f"_google_oauth_state:{state}", None)
    if request.session.get("_google_oauth_state_latest") == state:
        request.session.pop("_google_oauth_state_latest", None)
    return stored


@public_router.get("/auth/google/start")
async def google_oauth_start(
    request: Request,
    db: DbDep,
    project_id: Annotated[str | None, Query()] = None,
    next: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """Redirect the user to Google's OAuth authorization page.

    Uses the shared deployment-wide Google client credentials from Render env
    vars. The state token binds the originating project so the callback can
    recover project context without trusting the callback query string.
    """

    if not _google_configured():
        flash(
            request,
            "Google login is not configured. The administrator must set "
            "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET on Render.",
            "error",
        )
        return RedirectResponse("/login", status_code=303)

    owner = await get_owner(db)
    if owner is None:
        flash(request, "Create the owner account first.", "info")
        return RedirectResponse("/signup", status_code=303)

    # Resolve project: prefer explicit project_id, else default project.
    project_id = project_id or "default"

    # Store the next URL for post-login redirect.
    if next:
        request.session[f"_google_oauth_next:{project_id}"] = next

    state = _store_oauth_state(request, project_id)

    params = {
        "client_id": settings.google_client_id,
        "redirect_uri": _google_redirect_uri(request),
        "scope": _GOOGLE_SCOPES,
        "response_type": "code",
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return RedirectResponse(f"{_GOOGLE_AUTH_URL}?{urlencode(params)}", status_code=303)


@public_router.get("/auth/google/callback")
async def google_oauth_callback(
    request: Request,
    db: DbDep,
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
    error: Annotated[str | None, Query()] = None,
) -> RedirectResponse:
    """Handle Google's OAuth callback.

    Validates the state token, exchanges the authorization code for tokens,
    fetches the user's profile, and creates/signs in the dashboard account.
    """

    if error:
        flash(request, f"Google sign-in was cancelled: {error}", "error")
        return RedirectResponse("/login", status_code=303)

    if not code or not state:
        flash(request, "Google sign-in failed: missing authorization code.", "error")
        return RedirectResponse("/login", status_code=303)

    project_id = _consume_oauth_state(request, state)
    if project_id is None:
        flash(request, "Google sign-in failed: invalid or expired state.", "error")
        return RedirectResponse("/login", status_code=303)

    if not _google_configured():
        flash(request, "Google login is not configured on the server.", "error")
        return RedirectResponse("/login", status_code=303)

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            # Exchange authorization code for tokens.
            token_resp = await client.post(
                _GOOGLE_TOKEN_URL,
                data={
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": _google_redirect_uri(request),
                },
            )
            token_resp.raise_for_status()
            tokens = token_resp.json()

            # Fetch user profile from Google.
            userinfo_resp = await client.get(
                _GOOGLE_USERINFO_URL,
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
            userinfo_resp.raise_for_status()
            profile = userinfo_resp.json()
    except Exception:
        flash(request, "Google sign-in failed. Please try again.", "error")
        return RedirectResponse("/login", status_code=303)

    email = profile.get("email")
    if not email:
        flash(request, "Google sign-in failed: no email from Google.", "error")
        return RedirectResponse("/login", status_code=303)

    # Look up or create the owner account by Google email.
    user = await authenticate_owner_by_email(db, email)
    if user is None:
        # Create a new owner account from Google profile.
        try:
            user = await create_owner_from_google(db, email, profile.get("name", ""))
        except Exception as exc:
            flash(request, f"Failed to create account: {exc}", "error")
            return RedirectResponse("/signup", status_code=303)

    request.session["site_user_id"] = user.id
    request.session.pop(CSRF_SESSION_KEY, None)
    get_csrf_token(request)

    # Restore the next URL if stored.
    next_path = request.session.pop(f"_google_oauth_next:{project_id}", None) or "/account"
    flash(request, f"Signed in as {email} via Google.")
    return RedirectResponse(next_path, status_code=303)


@dashboard_router.post("/logout")
async def logout(
    request: Request,
    csrf_token: Annotated[str, Form()],
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    request.session.pop("site_user_id", None)
    request.session.pop(CSRF_SESSION_KEY, None)
    get_csrf_token(request)
    flash(request, "Signed out.")
    return RedirectResponse("/login", status_code=303)


@dashboard_router.get("/account")
async def account_page(request: Request, db: DbDep) -> Any:
    user = await get_owner(db)
    if user is None:
        flash(request, "Create the owner account first.", "info")
        return RedirectResponse("/signup", status_code=303)
    return render(
        request,
        "account.html",
        mode="account",
        account_user=user,
        current_page="account",
    )


@dashboard_router.post("/account/password")
async def update_password(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    new_password: Annotated[str, Form()],
    confirm_password: Annotated[str, Form()] = "",
) -> RedirectResponse:
    _csrf_guard(request, csrf_token)
    if new_password != confirm_password:
        flash(request, "Passwords do not match.", "error")
        return RedirectResponse("/account", status_code=303)
    user = await get_owner(db)
    if user is None:
        flash(request, "Owner account not found.", "error")
        return RedirectResponse("/signup", status_code=303)
    try:
        await change_owner_password(db, user, new_password)
    except Exception as exc:
        flash(request, str(getattr(exc, "message", exc)), "error")
        return RedirectResponse("/account", status_code=303)
    flash(request, "Password updated.")
    return RedirectResponse("/account", status_code=303)
