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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.models import ApiKey, as_utc, utcnow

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


API_KEY_PREFIX = "sc_"


def hash_api_key(raw: str) -> str:
    """Return the stable SHA-256 hash stored for a generated API key."""

    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()


async def find_valid_api_key(db: AsyncSession, raw: str | None) -> ApiKey | None:
    """Return a non-revoked, non-expired generated key, if it exists."""

    if not raw:
        return None
    record = await db.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(raw)))
    if record is None or record.revoked_at is not None:
        return None
    if record.expires_at is not None and as_utc(record.expires_at) <= utcnow():
        return None
    return record


async def require_api_token(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Protect agent-facing API routes.

    Accepts the static ``CONTROL_API_TOKEN`` or a generated, non-revoked key
    stored in the database. Keys can expire; the static token never does. If
    ``CONTROL_API_TOKEN`` is blank, authentication is intentionally disabled
    for local development.
    """

    expected = settings.control_api_token
    supplied = _extract_bearer(request.headers.get("authorization")) or request.headers.get(
        "x-api-key"
    )

    if expected and supplied and hmac.compare_digest(supplied, expected):
        return

    if supplied:
        record = await find_valid_api_key(db, supplied)
        if record is not None:
            # Throttle writes: one update every five minutes is enough for the
            # dashboard without adding a write to every API request.
            if record.last_used_at is None or (
                utcnow() - as_utc(record.last_used_at)
            ).total_seconds() > 300:
                record.last_used_at = utcnow()
                await db.commit()
            return

    if not expected:
        return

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
