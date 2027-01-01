"""Authentication, encryption and CSRF helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.exceptions import AppError
from app.models import ApiKey, User, as_utc, utcnow
from app.project_context import get_project_id

# Capability scopes for website-managed AgentMesh access tokens.
ALL_SCOPES = "*"
KNOWN_SCOPES = {
    "sandbox",
    "files",
    "orchestrate",
    "integrations",
    "colab",
    "universal_api",
    "github_mcp",
    "google_drive",
    "packages",
    "ai_gateway",
    "admin",
}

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


def normalize_scopes(scopes: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if scopes is None:
        return [ALL_SCOPES]
    if isinstance(scopes, str):
        raw_items = [part.strip() for part in scopes.replace(";", ",").split(",")]
    else:
        raw_items = [str(part).strip() for part in scopes]
    items = [item for item in raw_items if item]
    if not items or ALL_SCOPES in items or "all" in items:
        return [ALL_SCOPES]
    # Fail closed: unknown or malformed scopes must never expand to full access.
    deduped: list[str] = []
    for item in items:
        if item in KNOWN_SCOPES and item not in deduped:
            deduped.append(item)
    return deduped


def principal_has_scope(principal: dict[str, object], scope: str) -> bool:
    scopes = principal.get("scopes")
    if not isinstance(scopes, list):
        return False
    return ALL_SCOPES in scopes or "admin" in scopes or scope in scopes


def require_scope(principal: dict[str, object], scope: str) -> None:
    if principal_has_scope(principal, scope):
        return
    raise AppError(
        f"This capability does not permit '{scope}' access.",
        status_code=status.HTTP_403_FORBIDDEN,
        code="insufficient_scope",
        details={"required_scope": scope},
    )


async def find_valid_api_key(db: AsyncSession, raw: str | None) -> ApiKey | None:
    """Return a non-revoked, non-expired generated key, if it exists."""

    if not raw:
        return None
    record = await db.scalar(
        select(ApiKey).where(
            ApiKey.key_hash == hash_api_key(raw),
            ApiKey.project_id == get_project_id(db),
        )
    )
    if record is None or record.revoked_at is not None:
        return None
    if record.expires_at is not None and as_utc(record.expires_at) <= utcnow():
        return None
    return record


async def authenticate_api_request(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    """Resolve API authentication principal.

    Accepts the static ``CONTROL_API_TOKEN``, a generated control-plane API
    key, or a profile-scoped bearer token stored in the database. Control-plane
    keys can expire; the static token never does. Profile tokens grant only
    ``ai_gateway`` access bound to one profile. If ``CONTROL_API_TOKEN`` is
    blank, authentication is intentionally disabled for local development.
    Returns a principal dict for downstream permission checks.
    """

    expected = settings.control_api_token
    supplied = _extract_bearer(request.headers.get("authorization")) or request.headers.get(
        "x-api-key"
    )

    if expected and supplied and hmac.compare_digest(supplied, expected):
        principal = {"kind": "static", "scopes": [ALL_SCOPES], "key_id": None}
        request.state.auth = principal
        return principal

    if supplied:
        record = await find_valid_api_key(db, supplied)
        if record is not None:
            if record.last_used_at is None or (
                utcnow() - as_utc(record.last_used_at)
            ).total_seconds() > 300:
                record.last_used_at = utcnow()
                await db.commit()
            principal = {
                "kind": "api_key",
                "scopes": normalize_scopes(getattr(record, "scopes", ALL_SCOPES)),
                "key_id": record.id,
                "key_name": record.name,
            }
            request.state.auth = principal
            return principal

        # Profile bearer tokens are least-privilege: only the AI gateway (and
        # the same provider's transparent bridge) and only the bound profile.
        from app.ai.profile_tokens import find_valid_profile_token

        profile_token = await find_valid_profile_token(db, supplied)
        if profile_token is not None:
            if profile_token.last_used_at is None or (
                utcnow() - as_utc(profile_token.last_used_at)
            ).total_seconds() > 300:
                profile_token.last_used_at = utcnow()
                await db.commit()
            principal = {
                "kind": "profile_token",
                "scopes": ["ai_gateway"],
                "key_id": profile_token.id,
                "key_name": profile_token.name,
                "profile_id": profile_token.profile_id,
            }
            request.state.auth = principal
            return principal

    if not expected:
        principal = {"kind": "anonymous", "scopes": [ALL_SCOPES], "key_id": None}
        request.state.auth = principal
        return principal

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API token.",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def require_api_token(
    request: Request,
    principal: dict[str, object] = Depends(authenticate_api_request),
) -> dict[str, object]:
    """Compatibility dependency that validates API auth and returns principal."""
    return principal


def require_api_scope(scope: str):
    async def _dependency(
        principal: dict[str, object] = Depends(require_api_token),
    ) -> dict[str, object]:
        require_scope(principal, scope)
        return principal

    return _dependency


async def require_dashboard_auth(
    credentials: HTTPBasicCredentials | None = Depends(basic_auth),
) -> str:
    """Optional HTTP Basic protection for human-facing dashboard routes."""

    if not settings.dashboard_auth_enabled:
        return "anonymous"

    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Dashboard authentication required.",
        headers={"WWW-Authenticate": 'Basic realm="AgentMesh"'},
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


_EDGE_SESSION_TTL_SECONDS = 60.0
_EDGE_SESSION_CACHE: dict[str, tuple[float, str | None]] = {}


async def edge_session_email(request: Request) -> str | None:
    """Return the email behind a valid edge-console session, if any.

    The edge owns its own D1-backed session cookie. The backend verifies it
    against the worker's ``/api/console/whoami`` endpoint (the cookie is the
    credential), so signing into the console also unlocks the website without
    duplicating passwords. Results are cached briefly to keep dashboard pages
    from paying a round trip each.
    """

    cookie = request.headers.get("cookie", "")
    if "agentmesh_edge_session=" not in cookie:
        return None
    base = (settings.public_base_url or "").rstrip("/")
    if not base:
        return None
    cache_key = hashlib.sha256(f"{base}|{cookie}".encode()).hexdigest()
    now = time.monotonic()
    cached = _EDGE_SESSION_CACHE.get(cache_key)
    if cached is not None and now - cached[0] < _EDGE_SESSION_TTL_SECONDS:
        return cached[1]
    email: str | None = None
    try:
        async with httpx.AsyncClient(timeout=2.5) as client:
            response = await client.get(
                f"{base}/api/console/whoami", headers={"cookie": cookie}
            )
        if response.status_code == 200:
            data = response.json()
            if data.get("authenticated") and data.get("email"):
                email = str(data["email"])
    except Exception:
        logger.debug("Could not verify edge console session.", exc_info=True)
    if len(_EDGE_SESSION_CACHE) > 256:
        _EDGE_SESSION_CACHE.clear()
    _EDGE_SESSION_CACHE[cache_key] = (now, email)
    return email


async def require_site_auth(
    request: Request,
    credentials: HTTPBasicCredentials | None = Depends(basic_auth),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Authenticate a human on the owner website.

    Accepts either the new session login or the legacy Basic dashboard login so
    existing deployments keep working. Provider credentials themselves are
    always stored in the database, never in environment variables.
    """

    user_id = request.session.get("site_user_id")
    if user_id:
        user = await db.get(User, user_id)
        if user is not None:
            return user.email

    # A signed-in edge console session is accepted as website auth too. Both
    # UIs share one owner account, and the console is the control plane being
    # built to replace this dashboard.
    edge_email = await edge_session_email(request)
    if edge_email:
        return edge_email

    if credentials is not None and settings.dashboard_auth_enabled:
        username_ok = hmac.compare_digest(
            credentials.username.encode("utf-8"),
            settings.dashboard_username.encode("utf-8"),
        )
        password_ok = hmac.compare_digest(
            credentials.password.encode("utf-8"),
            settings.dashboard_password.encode("utf-8"),
        )
        if username_ok and password_ok:
            return credentials.username

    # Once an owner exists, dashboard routes are never anonymous. Before first
    # sign-up (and in legacy no-login deployments) keep the old behaviour so
    # existing fixtures and installs can bootstrap.
    if await db.scalar(select(User).limit(1)) is not None:
        # One unified login experience: browsers go to the proper login page
        # (with return-to), never a native Basic-auth popup. Non-browser
        # clients still get a plain 401 (no WWW-Authenticate challenge, so no
        # popup); proactive Basic credentials above remain accepted.
        if "text/html" in request.headers.get("accept", ""):
            from urllib.parse import quote

            next_path = request.url.path
            if request.url.query:
                next_path = f"{next_path}?{request.url.query}"
            if not next_path.startswith("/") or next_path.startswith("//"):
                next_path = "/account"
            # 303 via HTTPException: returning a Response from a dependency
            # does not reliably short-circuit in this FastAPI version.
            raise HTTPException(
                status_code=status.HTTP_303_SEE_OTHER,
                detail="Redirecting to login.",
                headers={"Location": f"/login?next={quote(next_path, safe='')}"},
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Website authentication required.",
        )
    return "anonymous"


def get_csrf_token(request: Request) -> str:
    token = request.session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        request.session[CSRF_SESSION_KEY] = token
    return token


def validate_csrf(request: Request, supplied: str | None) -> bool:
    expected = request.session.get(CSRF_SESSION_KEY)
    # Fall back to CSRF cookie when the session cookie isn't persisted across
    # requests (e.g. Cloudflare Pages -> Render proxy where Render sets a
    # session cookie for its own domain, but the browser is on Pages domain).
    if not expected:
        expected = request.cookies.get(CSRF_SESSION_KEY)
    if not expected or not supplied:
        return False
    return hmac.compare_digest(expected, supplied)
