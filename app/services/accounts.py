"""Website owner accounts, provider connections and tool permissions.

All provider credentials are stored encrypted in the database and managed from
the website. No provider secret needs to be placed in ``.env``.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import AppError
from app.models import (
    OAuthClientConfig,
    ProviderConnection,
    ToolPermission,
    User,
    as_utc,
    utcnow,
)
from app.project_context import DEFAULT_PROJECT_ID, get_project_id
from app.security import decrypt_secret, encrypt_secret
from app.services.integrations import BUILTIN_INTEGRATIONS, set_integration_enabled

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
COLAB_OAUTH_SCOPE = "https://www.googleapis.com/auth/colaboratory"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
DRIVE_OAUTH_SCOPES = (DRIVE_READONLY_SCOPE, DRIVE_FILE_SCOPE)
GOOGLE_SCOPES = (
    "openid https://www.googleapis.com/auth/userinfo.email "
    + COLAB_OAUTH_SCOPE
    + " "
    + " ".join(DRIVE_OAUTH_SCOPES)
)
# One Google connection per project serves every Google-backed integration.
PROVIDER_BY_INTEGRATION = {
    "colab_gpu": "colab",
    "github_mcp": "github",
    "google_drive": "colab",
}


def drive_scopes_granted(scope_value: str) -> bool:
    """True when a connection's granted scopes cover the Drive MCP server."""

    granted = set(str(scope_value or "").split())
    return all(scope in granted for scope in DRIVE_OAUTH_SCOPES)


def merge_google_scopes(saved: str = "") -> str:
    """Add scopes required by built-in Google integrations to saved settings.

    Older projects saved a Permissions string before Drive scopes existed. If
    that stale value were sent to Google, re-authorizing would never grant
    Drive access and the Drive MCP endpoint would stay unusable forever.
    """

    extra = [part for part in str(saved or "").split() if part]
    return " ".join(dict.fromkeys([*GOOGLE_SCOPES.split(), *extra]))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str) -> str:
    """Return a salted PBKDF2-HMAC-SHA256 password hash."""

    if len(password) < 8:
        raise AppError("Password must be at least 8 characters.", status_code=400, code="weak_password")
    iterations = 100_000  # Keep <= Cloudflare WebCrypto's PBKDF2 cap (100k).
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations_raw, salt_raw, digest_raw = encoded.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), _unb64(salt_raw), int(iterations_raw)
        )
        return hmac.compare_digest(_b64(digest), digest_raw)
    except Exception:
        return False


async def get_owner(db: AsyncSession) -> User | None:
    result = await db.execute(select(User).order_by(User.created_at).limit(1))
    return result.scalar_one_or_none()


async def create_owner(db: AsyncSession, email: str, password: str) -> User:
    if await get_owner(db) is not None:
        raise AppError("Owner account already exists.", status_code=409, code="owner_exists")
    normalized_email = email.strip().lower()
    if "@" not in normalized_email or len(normalized_email) > 255:
        raise AppError("Enter a valid email address.", status_code=400, code="invalid_email")
    user = User(email=normalized_email, password_hash=hash_password(password), is_owner=True)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def get_user_by_id(db: AsyncSession, user_id: str) -> User | None:
    return await db.get(User, user_id)


async def authenticate_owner(db: AsyncSession, email: str, password: str) -> User | None:
    user = await get_owner(db)
    if user is None:
        return None
    if not hmac.compare_digest(user.email, email.strip().lower()):
        return None
    if not verify_password(password, user.password_hash):
        return None
    user.last_login_at = utcnow()
    await db.commit()
    return user


async def change_owner_password(db: AsyncSession, user: User, new_password: str) -> None:
    user.password_hash = hash_password(new_password)
    await db.commit()


async def authenticate_owner_by_email(db: AsyncSession, email: str) -> User | None:
    """Look up the owner account by email (case-insensitive)."""

    user = await get_owner(db)
    if user is None:
        return None
    if not hmac.compare_digest(user.email, email.strip().lower()):
        return None
    user.last_login_at = utcnow()
    await db.commit()
    return user


async def create_owner_from_google(db: AsyncSession, email: str, name: str) -> User:
    """Create a new owner account from a Google profile.

    Google accounts use passwordless login, so no password hash is stored.
    """

    if await get_owner(db) is not None:
        raise AppError("Owner account already exists.", status_code=409, code="owner_exists")
    normalized_email = email.strip().lower()
    if "@" not in normalized_email or len(normalized_email) > 255:
        raise AppError("Enter a valid email address.", status_code=400, code="invalid_email")
    user = User(email=normalized_email, password_hash="", is_owner=True, google_sub=name or "")
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


# ---------------------------------------------------------------------------
# Google OAuth application settings
# ---------------------------------------------------------------------------


def normalize_oauth_client_id(value: str) -> str:
    """Return just the OAuth client id, repairing pasted URL prefixes.

    Google client ids are bare values like ``123-abc.apps.googleusercontent.com``.
    Users sometimes paste them as URLs (``http://123-abc...``), which Google then
    rejects. Normalizing on read and write makes that self-healing.
    """

    cleaned = str(value or "").strip()
    while True:
        lowered = cleaned.lower()
        if lowered.startswith("https://"):
            cleaned = cleaned[len("https://") :]
        elif lowered.startswith("http://"):
            cleaned = cleaned[len("http://") :]
        else:
            break
    return cleaned.strip().rstrip("/").strip()


async def repair_oauth_client_ids(db: AsyncSession) -> int:
    """Strip URL prefixes from stored Google client ids. Idempotent."""

    records = (await db.scalars(select(OAuthClientConfig))).all()
    fixed = 0
    for record in records:
        normalized = normalize_oauth_client_id(record.client_id)
        if normalized != record.client_id:
            record.client_id = normalized
            record.updated_at = utcnow()
            fixed += 1
    if fixed:
        await db.commit()
    return fixed


def default_redirect_uri(base_url: str, project_id: str | None = None) -> str:
    """Return the OAuth callback URL for a project.

    The default workspace keeps the original unprefixed callback so existing
    Google client configurations and generated links keep working. Additional
    projects get their own callback path, which makes parallel OAuth flows safe.
    """

    root = base_url.rstrip("/")
    if project_id and project_id != DEFAULT_PROJECT_ID:
        return f"{root}/{project_id}/auth/google/callback"
    return f"{root}/auth/google/callback"


async def get_oauth_config(db: AsyncSession, base_url: str = "") -> dict[str, Any]:
    project_id = get_project_id(db)
    record = await db.scalar(
        select(OAuthClientConfig).where(OAuthClientConfig.project_id == project_id)
    )
    client_id = normalize_oauth_client_id(record.client_id) if record else ""
    redirect_uri = record.redirect_uri if record else ""
    scopes = merge_google_scopes(record.scopes if record else "")
    secret_configured = bool(record and record.client_secret_encrypted)
    return {
        "client_id": client_id,
        "redirect_uri": redirect_uri or default_redirect_uri(base_url, project_id),
        "scopes": scopes,
        "configured": bool(client_id and secret_configured),
        "secret_configured": secret_configured,
    }


async def save_oauth_config(
    db: AsyncSession, client_id: str, client_secret: str, redirect_uri: str, scopes: str = ""
) -> OAuthClientConfig:
    client_id = normalize_oauth_client_id(client_id)
    client_secret = client_secret.strip()
    redirect_uri = redirect_uri.strip()
    if not client_id or not redirect_uri:
        raise AppError(
            "Client ID and redirect URI are required.",
            status_code=400,
            code="oauth_config_incomplete",
        )
    project_id = get_project_id(db)
    record = await db.scalar(
        select(OAuthClientConfig).where(OAuthClientConfig.project_id == project_id)
    )
    if record is None:
        record = OAuthClientConfig(project_id=project_id)
        db.add(record)
    if client_secret:
        record.client_secret_encrypted = encrypt_secret(client_secret)
    elif not record.client_secret_encrypted:
        raise AppError(
            "A client secret is required for the first save.",
            status_code=400,
            code="oauth_secret_required",
        )
    record.client_id = client_id
    record.redirect_uri = redirect_uri
    record.scopes = merge_google_scopes(scopes)
    record.updated_at = utcnow()
    await db.commit()
    await db.refresh(record)
    return record


async def google_oauth_secret(db: AsyncSession) -> str:
    project_id = get_project_id(db)
    record = await db.scalar(
        select(OAuthClientConfig).where(OAuthClientConfig.project_id == project_id)
    )
    if record is None or not record.client_secret_encrypted:
        raise AppError(
            "Google OAuth client is not configured. Add it in Connections.",
            status_code=409,
            code="google_oauth_not_configured",
        )
    return decrypt_secret(record.client_secret_encrypted)


def build_google_authorize_url(client_id: str, redirect_uri: str, state: str, scopes: str) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": merge_google_scopes(scopes) or GOOGLE_SCOPES,
        "state": state,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
    }
    return f"{GOOGLE_AUTH_URL}?{httpx.QueryParams(params)}"


async def exchange_google_code(db: AsyncSession, code: str, redirect_uri: str) -> dict[str, Any]:
    try:
        client_secret = await google_oauth_secret(db)
    except AppError:
        raise
    except Exception as exc:
        raise AppError(
            "Stored Google OAuth client secret could not be decrypted. Re-enter your Client ID "
            "and Client secret in Connected accounts for this project and save again.",
            status_code=409,
            code="oauth_secret_undecryptable",
        ) from exc
    config = await get_oauth_config(db)
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        try:
            response = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": config["client_id"],
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise AppError(
                "Could not reach Google to finish sign-in. Please try again in a moment.",
                status_code=502,
                code="google_token_exchange_network_error",
            ) from exc
    if response.status_code >= 400:
        error = ""
        try:
            failure = response.json()
            if isinstance(failure, dict):
                error = str(failure.get("error") or "")
        except ValueError:
            pass
        if error == "invalid_client":
            raise AppError(
                "Google rejected this OAuth client (invalid_client). Re-enter the current "
                "Client ID and Client secret in Connected accounts for this project, and "
                "make sure both come from the same Google Cloud project as the redirect "
                "URI and test users.",
                status_code=502,
                code="google_invalid_client",
            )
        if error == "redirect_uri_mismatch":
            raise AppError(
                "Google rejected the redirect address. Copy the exact address shown in "
                "Connected accounts into Authorized redirect URIs in Google Cloud.",
                status_code=502,
                code="google_redirect_uri_mismatch",
            )
        if error == "invalid_grant":
            raise AppError(
                "Google rejected the sign-in code. Try connecting the account again.",
                status_code=502,
                code="google_invalid_grant",
            )
        raise AppError(
            f"Google token exchange failed ({response.status_code}"
            + (f", {error}" if error else "")
            + ").",
            status_code=502,
            code="google_token_exchange_failed",
        )
    data = response.json()
    if not isinstance(data, dict) or not data.get("access_token"):
        raise AppError("Google did not return an access token.", status_code=502, code="google_token_missing")
    return data


async def fetch_google_profile(access_token: str) -> str:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        response = await client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
    if response.status_code >= 400:
        return ""
    data = response.json()
    return str(data.get("email") or data.get("sub") or "") if isinstance(data, dict) else ""


def _google_account_id(token_data: dict[str, Any]) -> str:
    """Read the stable Google account ID from a token-endpoint ID token.

    The ID token arrives directly from Google's HTTPS token endpoint. Its
    payload is decoded only to display ``sub``; it is not used for auth.
    """

    raw = token_data.get("id_token")
    if not isinstance(raw, str) or raw.count(".") < 2:
        return ""
    try:
        payload = json.loads(_unb64(raw.split(".")[1]))
    except Exception:
        return ""
    return str(payload.get("sub") or "") if isinstance(payload, dict) else ""


def _expiry_from(token_data: dict[str, Any]) -> datetime | None:
    expires_in = token_data.get("expires_in")
    if not isinstance(expires_in, (int, float)):
        return None
    return utcnow() + timedelta(seconds=float(expires_in))


async def add_google_connection(db: AsyncSession, token_data: dict[str, Any]) -> ProviderConnection:
    access_token = str(token_data.get("access_token") or "").strip()
    if not access_token:
        raise AppError("Google access token missing.", status_code=502, code="google_token_missing")
    email = await fetch_google_profile(access_token)
    account_id = str(
        token_data.get("account_id")
        or token_data.get("sub")
        or _google_account_id(token_data)
        or email
        or ""
    )
    expires_at = _expiry_from(token_data)
    stored = {
        "access_token": access_token,
        "refresh_token": token_data.get("refresh_token") or "",
        "token_type": token_data.get("token_type") or "Bearer",
        "scope": token_data.get("scope") or GOOGLE_SCOPES,
        "account_id": account_id,
        "expires_at": expires_at.isoformat() if expires_at else "",
    }
    # Re-authentication of an already-saved account updates its row in
    # place instead of piling up a duplicate saved account every cycle
    # (Testing-mode refresh tokens expire weekly, so reconnects are routine).
    account_value = email or account_id
    existing = None
    if account_value:
        existing = await db.scalar(
            select(ProviderConnection).where(
                ProviderConnection.project_id == get_project_id(db),
                ProviderConnection.provider == "colab",
                ProviderConnection.account == account_value,
            )
        )
    if existing is not None:
        existing.label = email or account_id or existing.label
        existing.credential_encrypted = encrypt_secret(json.dumps(stored))
        existing.is_enabled = True
        existing.status = "connected"
        existing.expires_at = expires_at
        connection = existing
    else:
        connection = ProviderConnection(
            project_id=get_project_id(db),
            provider="colab",
            label=email or account_id or "Google account",
            account=email or account_id,
            credential_encrypted=encrypt_secret(json.dumps(stored)),
            is_active=False,
            is_enabled=True,
            status="connected",
            expires_at=expires_at,
        )
    # Deactivate and FLUSH the previous active row before activating this one;
    # uq_provider_connections_active allows only one active connection per
    # (project, provider).
    await _deactivate_others(
        db, "colab", except_id=connection.id or "", flush=True
    )
    connection.is_active = True
    if existing is None:
        db.add(connection)
    await db.commit()
    await db.refresh(connection)
    # A website Google connection is the credential for this project's Colab
    # bridge. Enable the bridge so its MCP endpoint is ready immediately;
    # the owner can still disable it explicitly in MCP Connections.
    await set_integration_enabled(db, "colab_gpu", True)
    # The same connection backs the Drive MCP bridge, but only when the
    # consent actually granted the Drive scopes; older connections keep
    # working for Colab until the owner re-authorizes with Drive access.
    if drive_scopes_granted(stored["scope"]):
        await set_integration_enabled(db, "google_drive", True)
    return connection


# ---------------------------------------------------------------------------
# Provider connections
# ---------------------------------------------------------------------------


async def _deactivate_others(
    db: AsyncSession,
    provider: str,
    except_id: str = "",
    *,
    flush: bool = False,
) -> None:
    rows = await list_connections(db, provider)
    changed = False
    for row in rows:
        if row.id != except_id and row.is_active:
            row.is_active = False
            changed = True
    if changed and flush:
        # uq_provider_connections_active is a partial unique index; the old
        # active row must be flushed inactive before another is activated.
        await db.flush()


async def add_github_connection(db: AsyncSession, label: str, token: str) -> ProviderConnection:
    token = token.strip()
    if not token:
        raise AppError("GitHub token is required.", status_code=400, code="github_token_required")
    account = label.strip()
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            response = await client.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        if response.status_code < 400:
            data = response.json()
            if isinstance(data, dict) and data.get("login"):
                account = str(data["login"])
    except Exception:
        pass
    connection = ProviderConnection(
        project_id=get_project_id(db),
        provider="github",
        label=label.strip() or account or "GitHub token",
        account=account,
        credential_encrypted=encrypt_secret(json.dumps({"access_token": token})),
        is_active=True,
        is_enabled=True,
        status="connected",
    )
    await _deactivate_others(db, "github", flush=True)
    db.add(connection)
    await db.commit()
    await db.refresh(connection)
    await set_integration_enabled(db, "github_mcp", True)
    return connection


async def list_connections(db: AsyncSession, provider: str | None = None) -> list[ProviderConnection]:
    statement = select(ProviderConnection).where(
        ProviderConnection.project_id == get_project_id(db)
    )
    if provider:
        statement = statement.where(ProviderConnection.provider == provider)
    statement = statement.order_by(ProviderConnection.created_at)
    result = await db.execute(statement)
    return list(result.scalars().all())


async def get_connection(db: AsyncSession, connection_id: str) -> ProviderConnection | None:
    connection = await db.get(ProviderConnection, connection_id)
    if connection is None or connection.project_id != get_project_id(db):
        return None
    return connection


async def active_connection(db: AsyncSession, provider: str) -> ProviderConnection | None:
    result = await db.execute(
        select(ProviderConnection).where(
            ProviderConnection.project_id == get_project_id(db),
            ProviderConnection.provider == provider,
            ProviderConnection.is_active.is_(True),
            ProviderConnection.is_enabled.is_(True),
        )
    )
    return result.scalars().first()


async def set_connection_active(db: AsyncSession, connection_id: str) -> ProviderConnection | None:
    connection = await get_connection(db, connection_id)
    if connection is None:
        return None
    await _deactivate_others(
        db, connection.provider, except_id=connection.id, flush=True
    )
    connection.is_active = True
    connection.is_enabled = True
    connection.status = "connected"
    await db.commit()
    await db.refresh(connection)
    return connection


async def set_connection_enabled(db: AsyncSession, connection_id: str, enabled: bool) -> ProviderConnection | None:
    connection = await get_connection(db, connection_id)
    if connection is None:
        return None
    connection.is_enabled = enabled
    if enabled:
        if await active_connection(db, connection.provider) is None:
            connection.is_active = True
    else:
        connection.is_active = False
    connection.status = "connected" if enabled else "disabled"
    await db.commit()
    return connection


async def delete_connection(db: AsyncSession, connection_id: str) -> bool:
    connection = await get_connection(db, connection_id)
    if connection is None:
        return False
    provider = connection.provider
    was_active = bool(connection.is_active)
    await db.delete(connection)
    if was_active:
        # Flush the delete first so promoting a replacement cannot collide with
        # uq_provider_connections_active.
        await db.flush()
        remaining = await list_connections(db, provider)
        for candidate in remaining:
            if candidate.is_enabled:
                candidate.is_active = True
                break
    await db.commit()
    return True


async def refresh_google_token(db: AsyncSession, connection: ProviderConnection) -> str:
    try:
        stored = json.loads(decrypt_secret(connection.credential_encrypted))
    except Exception as exc:
        raise AppError(
            "Stored Google credential could not be read (the server secret may have changed). "
            "Reconnect the account in Connected accounts.",
            status_code=409,
            code="google_reconnect_required",
        ) from exc
    refresh_token = str(stored.get("refresh_token") or "")
    if not refresh_token:
        raise AppError(
            "Google connection expired and has no refresh token. Connect the account again.",
            status_code=409,
            code="google_reconnect_required",
        )
    config = await get_oauth_config(db)
    client_secret = await google_oauth_secret(db)
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        response = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": config["client_id"],
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
            headers={"Accept": "application/json"},
        )
    if response.status_code >= 400:
        error = ""
        try:
            failure = response.json()
            if isinstance(failure, dict):
                error = str(failure.get("error") or "")
        except ValueError:
            pass
        if error == "invalid_grant":
            # Refresh token expired/revoked — the classic Testing-mode
            # 7-day expiry. Mark the connection so the dashboard prompts a
            # reconnect instead of silently failing every tool call.
            connection.status = "expired"
            await db.commit()
            raise AppError(
                "Google refresh token expired or was revoked (apps in Testing mode "
                "expire after 7 days). Reconnect the account in Connected accounts.",
                status_code=409,
                code="google_reconnect_required",
            )
        raise AppError(
            f"Google token refresh failed ({response.status_code}" + (f", {error}" if error else "") + ").",
            status_code=502,
            code="google_refresh_failed",
        )
    data = response.json()
    access_token = str(data.get("access_token") or "")
    if not access_token:
        raise AppError("Google did not return a refreshed token.", status_code=502, code="google_token_missing")
    stored["access_token"] = access_token
    stored["refresh_token"] = data.get("refresh_token") or refresh_token
    expires_at = _expiry_from(data)
    if expires_at:
        stored["expires_at"] = expires_at.isoformat()
    connection.credential_encrypted = encrypt_secret(json.dumps(stored))
    connection.expires_at = expires_at
    connection.status = "connected"
    await db.commit()
    return access_token


async def mint_colab_access_token(db: AsyncSession) -> dict[str, Any] | None:
    """Mint a fresh Google OAuth access token for the project's active Colab account.

    Only the freshly minted access token and display metadata leave this
    function. The refresh token, OAuth client secret and stored token never
    appear in a return value, template context, URL or log message.
    """

    connection = await active_connection(db, "colab")
    if connection is None:
        return None
    access_token = await refresh_google_token(db, connection)
    stored = json.loads(decrypt_secret(connection.credential_encrypted))
    scopes = str(stored.get("scope") or "").split()
    expires_at = connection.expires_at
    return {
        "access_token": access_token,
        "expires_at": expires_at.isoformat() if expires_at else "",
        "expires_label": expires_at.strftime("%Y-%m-%d %H:%M UTC") if expires_at else "",
        "account": str(connection.account or connection.label or "Google account"),
        "account_id": str(stored.get("account_id") or ""),
        "scope_ok": COLAB_OAUTH_SCOPE in scopes,
        "drive_scope_ok": drive_scopes_granted(str(stored.get("scope") or "")),
    }


async def google_token_status(db: AsyncSession) -> dict[str, Any]:
    """Return display-safe metadata for this project's Google connection.

    No access token, refresh token or OAuth client secret is included. The
    result is intended only for the Token Manager page.
    """

    connections = await list_connections(db, "colab")
    connection = next(
        (item for item in connections if item.is_active and item.is_enabled), None
    )
    if connection is None and connections:
        connection = connections[0]
    if connection is None:
        return {
            "connected": False,
            "active": False,
            "enabled": False,
            "account": "",
            "account_id": "",
            "has_refresh_token": False,
            "scope_ok": False,
            "drive_scope_ok": False,
            "expires_at": "",
            "expires_label": "",
            "expired": False,
            "auto_refresh": False,
            "status": "Not connected",
            "detail": "Connect a Google account for this project before generating tokens.",
        }

    try:
        stored = json.loads(decrypt_secret(connection.credential_encrypted))
    except Exception:
        stored = {}
    expires_at = as_utc(connection.expires_at) if connection.expires_at is not None else None
    if expires_at is None and stored.get("expires_at"):
        try:
            expires_at = as_utc(datetime.fromisoformat(str(stored["expires_at"])))
        except ValueError:
            expires_at = None
    has_refresh_token = bool(stored.get("refresh_token"))
    scope_ok = COLAB_OAUTH_SCOPE in str(stored.get("scope") or "").split()
    drive_scope_ok = drive_scopes_granted(str(stored.get("scope") or ""))
    auto_refresh = has_refresh_token and connection.is_active and connection.is_enabled
    if not connection.is_enabled:
        status, detail = "Turned off", "Turn this Google connection on to generate tokens."
    elif not connection.is_active:
        status, detail = "Saved", "Select this Google account as the active account to generate tokens."
    elif not has_refresh_token:
        status, detail = "Needs attention", "Google did not return a refresh token. Reconnect the account and grant offline access."
    elif not scope_ok:
        status, detail = "Needs attention", "This connection is missing the Colab scope. Reconnect it to call the Colab MCP endpoint."
    else:
        status = "Ready"
        detail = "Access tokens refresh automatically from the encrypted refresh token when they expire."

    return {
        "connected": True,
        "active": bool(connection.is_active),
        "enabled": bool(connection.is_enabled),
        "account": str(connection.account or connection.label or "Google account"),
        "account_id": str(stored.get("account_id") or ""),
        "has_refresh_token": has_refresh_token,
        "scope_ok": scope_ok,
        "drive_scope_ok": drive_scope_ok,
        "expires_at": expires_at.isoformat() if expires_at else "",
        "expires_label": expires_at.strftime("%Y-%m-%d %H:%M UTC") if expires_at else "Unknown",
        "expired": bool(expires_at is not None and expires_at <= utcnow()),
        "auto_refresh": auto_refresh,
        "status": status,
        "detail": detail,
    }


async def resolve_active_token(db: AsyncSession, provider: str) -> tuple[str, ProviderConnection | None]:
    """Return a usable bearer token from the active website connection."""

    connection = await active_connection(db, provider)
    if connection is None:
        return "", None
    try:
        stored = json.loads(decrypt_secret(connection.credential_encrypted))
    except Exception as exc:
        raise AppError(
            "Stored credential could not be read (the server secret may have changed). "
            "Reconnect the account in Connected accounts.",
            status_code=409,
            code="google_reconnect_required",
        ) from exc
    access_token = str(stored.get("access_token") or "")
    if provider == "colab":
        expires_raw = stored.get("expires_at") or ""
        expires_at: datetime | None = None
        if expires_raw:
            try:
                expires_at = datetime.fromisoformat(str(expires_raw))
                expires_at = as_utc(expires_at)
            except ValueError:
                expires_at = None
        if expires_at is not None and expires_at <= utcnow() + timedelta(seconds=60):
            access_token = await refresh_google_token(db, connection)
    connection.last_used_at = utcnow()
    await db.commit()
    return access_token, connection


async def has_active_connection(db: AsyncSession, integration_key: str) -> bool:
    provider = PROVIDER_BY_INTEGRATION.get(integration_key)
    if not provider:
        return False
    return await active_connection(db, provider) is not None


def connection_public(connection: ProviderConnection) -> dict[str, Any]:
    return {
        "id": connection.id,
        "provider": connection.provider,
        "label": connection.label,
        "account": connection.account,
        "is_active": bool(connection.is_active),
        "is_enabled": bool(connection.is_enabled),
        "status": connection.status,
        "expires_at": connection.expires_at.isoformat() if connection.expires_at else None,
        "last_used_at": connection.last_used_at.isoformat() if connection.last_used_at else None,
        "created_at": connection.created_at.isoformat() if connection.created_at else None,
    }


# ---------------------------------------------------------------------------
# Per-tool permissions
# ---------------------------------------------------------------------------


async def ensure_tool_permissions(db: AsyncSession) -> None:
    project_id = get_project_id(db)
    existing = {
        (row.integration_key, row.tool_name)
        for row in (
            await db.execute(
                select(ToolPermission).where(ToolPermission.project_id == project_id)
            )
        ).scalars().all()
    }
    added = False
    for integration in BUILTIN_INTEGRATIONS:
        for tool in integration.get("tools", []):
            name = tool.get("name") if isinstance(tool, dict) else None
            if not name or (integration["key"], name) in existing:
                continue
            db.add(
                ToolPermission(
                    project_id=project_id,
                    integration_key=integration["key"],
                    tool_name=name,
                    enabled=True,
                )
            )
            added = True
    if added:
        await db.commit()


async def list_tool_permissions(db: AsyncSession) -> dict[str, dict[str, bool]]:
    result: dict[str, dict[str, bool]] = {}
    rows = (
        await db.execute(
            select(ToolPermission).where(ToolPermission.project_id == get_project_id(db))
        )
    ).scalars().all()
    for row in rows:
        result.setdefault(row.integration_key, {})[row.tool_name] = bool(row.enabled)
    return result


async def is_tool_enabled(db: AsyncSession, integration_key: str, tool_name: str) -> bool:
    row = await db.execute(
        select(ToolPermission).where(
            ToolPermission.project_id == get_project_id(db),
            ToolPermission.integration_key == integration_key,
            ToolPermission.tool_name == tool_name,
        )
    )
    permission = row.scalar_one_or_none()
    return True if permission is None else bool(permission.enabled)


async def set_tool_permission(db: AsyncSession, integration_key: str, tool_name: str, enabled: bool) -> None:
    row = await db.execute(
        select(ToolPermission).where(
            ToolPermission.project_id == get_project_id(db),
            ToolPermission.integration_key == integration_key,
            ToolPermission.tool_name == tool_name,
        )
    )
    permission = row.scalar_one_or_none()
    if permission is None:
        permission = ToolPermission(
            project_id=get_project_id(db),
            integration_key=integration_key,
            tool_name=tool_name,
            enabled=enabled,
        )
        db.add(permission)
    else:
        permission.enabled = enabled
    await db.commit()


async def reset_tool_permissions(db: AsyncSession) -> None:
    await db.execute(
        delete(ToolPermission).where(ToolPermission.project_id == get_project_id(db))
    )
    await db.commit()
    await ensure_tool_permissions(db)
