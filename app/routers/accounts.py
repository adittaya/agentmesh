"""Owner sign-up, login and account management for the AgentMesh website."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.security import (
    CSRF_SESSION_KEY,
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
    return render(request, "account.html", mode="signup", current_page="account")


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


@public_router.get("/login")
async def login_page(request: Request, db: DbDep) -> Any:
    user_id = request.session.get("site_user_id")
    if user_id and await get_user_by_id(db, str(user_id)) is not None:
        return RedirectResponse("/account", status_code=303)
    if await get_owner(db) is None:
        flash(request, "Create the owner account first.", "info")
        return RedirectResponse("/signup", status_code=303)
    return render(request, "account.html", mode="login", current_page="account")


@public_router.post("/login")
async def login(
    request: Request,
    db: DbDep,
    csrf_token: Annotated[str, Form()],
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
) -> Any:
    _csrf_guard(request, csrf_token)
    user = await authenticate_owner(db, email, password)
    if user is None:
        flash(request, "Invalid email or password.", "error")
        return RedirectResponse("/login", status_code=303)
    request.session["site_user_id"] = user.id
    request.session.pop(CSRF_SESSION_KEY, None)
    get_csrf_token(request)
    flash(request, f"Signed in as {user.email}.")
    return RedirectResponse("/account", status_code=303)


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
