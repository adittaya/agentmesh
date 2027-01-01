"""Owner sign-up, login and account management for the AgentMesh website."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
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
    response = render(request, "auth.html", mode="login", current_page="account", next=next_path)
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
