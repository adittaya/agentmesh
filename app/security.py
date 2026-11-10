"""Authentication, encryption and CSRF helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.config import settings

logger = logging.getLogger(__name__)
basic_auth = HTTPBasic(auto_error=False)

CSRF_SESSION_KEY = "_csrf_token"


class CredentialError(RuntimeError):
    """Raised when an encrypted API key cannot be read."""


def _fernet() -> Fernet:
    """Derive a stable Fernet key from SECRET_KEY.

    Fernet needs 32 url-safe base64-encoded bytes. Hashing the configured secret
    gives us a deterministic key of the right shape.
    """

    digest = hashlib.sha256(settings.secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        raise ValueError("Cannot encrypt an empty secret.")
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError) as exc:
        raise CredentialError(
            "Unable to decrypt the stored CodeSandbox API key. "
            "Re-enter the key (the SECRET_KEY may have changed)."
        ) from exc


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


async def require_api_token(request: Request) -> None:
    """Protect agent-facing API routes.

    Accepts either ``Authorization: Bearer ...`` or ``X-API-Key: ...``.
    If CONTROL_API_TOKEN is blank, auth is intentionally disabled for local use.
    """

    expected = settings.control_api_token
    if not expected:
        return

    supplied = _extract_bearer(request.headers.get("authorization")) or request.headers.get(
        "x-api-key"
    )
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def require_dashboard_auth(
    credentials: HTTPBasicCredentials | None = Depends(basic_auth),
) -> str:
    """Optional HTTP Basic protection for human-facing dashboard routes."""

    if not settings.dashboard_auth_enabled:
        return "anonymous"

    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Dashboard authentication required.",
        headers={"WWW-Authenticate": 'Basic realm="Sandbox Commander"'},
    )
    if credentials is None:
        raise unauthorized

    username_ok = hmac.compare_digest(
        credentials.username.encode("utf-8"),
        settings.dashboard_username.encode("utf-8"),
    )
    password_ok = hmac.compare_digest(
        credentials.password.encode("utf-8"),
        settings.dashboard_password.encode("utf-8"),
    )
    if not (username_ok and password_ok):
        raise unauthorized
    return credentials.username


def get_csrf_token(request: Request) -> str:
    token = request.session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[CSRF_SESSION_KEY] = token
    return token


def validate_csrf(request: Request, supplied: str | None) -> bool:
    expected = request.session.get(CSRF_SESSION_KEY)
    if not expected or not supplied:
        return False
    return hmac.compare_digest(expected, supplied)
