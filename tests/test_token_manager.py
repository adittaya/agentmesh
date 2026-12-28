"""Tests for the project-level Google Token Manager."""

from __future__ import annotations

import base64
import json
import re
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.database import AsyncSessionLocal
from app.models import OAuthClientConfig, ProviderConnection, utcnow
from app.project_context import DEFAULT_PROJECT_ID, set_project_id
from app.security import decrypt_secret, encrypt_secret
from app.services.accounts import resolve_active_token

CLIENT_SECRET = "token-manager-client-secret"
OLD_REFRESH = "old-encrypted-refresh-token"
NEW_REFRESH = "new-one-time-refresh-token"
OLD_ACCESS = "old-google-access-token"
NEW_ACCESS = "new-google-access-token"
GOOGLE_ID = "google-account-123"
COLAB_SCOPE = "https://www.googleapis.com/auth/colaboratory"


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, f"CSRF token not rendered on {path}"
    return match.group(1)


def _id_token(subject: str = GOOGLE_ID) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": subject}).encode("ascii")
    ).decode("ascii").rstrip("=")
    return f"header.{payload}.signature"


def _exchange_payload(*, refresh_token: str = NEW_REFRESH) -> dict[str, Any]:
    return {
        "access_token": OLD_ACCESS,
        "refresh_token": refresh_token,
        "expires_in": 3600,
        "scope": f"openid {COLAB_SCOPE}",
        "id_token": _id_token(),
    }


class _TokenResponse:
    status_code = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def json(self) -> dict[str, Any]:
        return self.payload


class _TokenHttpClient:
    def __init__(self, holder: list[_TokenHttpClient], payload: dict[str, Any]) -> None:
        self.holder = holder
        self.payload = payload
        self.calls: list[dict[str, Any]] = []

    async def __aenter__(self) -> _TokenHttpClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def post(
        self, url: str, *, data: dict[str, Any], headers: dict[str, str]
    ) -> _TokenResponse:
        self.calls.append({"url": url, "data": dict(data), "headers": dict(headers)})
        return _TokenResponse(self.payload)


def _mock_google_token(
    monkeypatch: pytest.MonkeyPatch,
    holder: list[_TokenHttpClient],
    payload: dict[str, Any],
) -> None:
    def factory(*args: Any, **kwargs: Any) -> _TokenHttpClient:
        client = _TokenHttpClient(holder, payload)
        holder.append(client)
        return client

    monkeypatch.setattr("app.services.accounts.httpx.AsyncClient", factory)


async def _stored_google(project_id: str = DEFAULT_PROJECT_ID) -> dict[str, Any] | None:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        connection = (
            await db.execute(
                select(ProviderConnection)
                .where(
                    ProviderConnection.project_id == project_id,
                    ProviderConnection.provider == "colab",
                )
                .order_by(ProviderConnection.created_at.desc())
            )
        ).scalars().first()
        if connection is None:
            return None
        return json.loads(decrypt_secret(connection.credential_encrypted))


async def _expire_stored_access_token(project_id: str = DEFAULT_PROJECT_ID) -> None:
    past = (utcnow() - timedelta(hours=2)).isoformat()
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        connection = (
            await db.execute(
                select(ProviderConnection).where(
                    ProviderConnection.project_id == project_id,
                    ProviderConnection.provider == "colab",
                    ProviderConnection.is_active.is_(True),
                )
            )
        ).scalars().first()
        assert connection is not None
        stored = json.loads(decrypt_secret(connection.credential_encrypted))
        stored["expires_at"] = past
        connection.credential_encrypted = encrypt_secret(json.dumps(stored))
        connection.expires_at = utcnow() - timedelta(hours=2)
        await db.commit()


def _seed_owner(client: TestClient) -> None:
    token = _csrf(client, "/signup")
    created = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "owner@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303

    token = _csrf(client, "/connections")
    saved = client.post(
        "/dashboard/oauth/config",
        data={
            "csrf_token": token,
            "client_id": "client-123.apps.googleusercontent.com",
            "client_secret": CLIENT_SECRET,
            "redirect_uri": "http://testserver/auth/google/callback",
            "scopes": f"openid {COLAB_SCOPE}",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303


def _connect_google(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    refresh_token: str = OLD_REFRESH,
) -> None:
    async def fake_exchange(db: Any, code: str, redirect_uri: str) -> dict[str, Any]:
        return _exchange_payload(refresh_token=refresh_token)

    async def fake_profile(access_token: str) -> str:
        return "owner@gmail.com"

    monkeypatch.setattr("app.routers.connections.exchange_google_code", fake_exchange)
    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    start = client.get("/auth/google/start", follow_redirects=False)
    assert start.status_code == 303
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(
        "/auth/google/callback",
        params={"code": "auth-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 303


def test_token_manager_page_shows_account_status_without_secrets(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    _connect_google(client, monkeypatch)

    page = client.get("/token-manager")
    assert page.status_code == 200
    assert "Generate Google Refresh Token" in page.text
    assert "Generate New Google Access Token" in page.text
    assert "owner@gmail.com" in page.text
    assert GOOGLE_ID in page.text
    assert "auto" in page.text.lower()
    assert page.headers.get("cache-control") == "no-store"
    assert OLD_REFRESH not in page.text
    assert OLD_ACCESS not in page.text
    assert CLIENT_SECRET not in page.text

    client.cookies.clear()
    assert client.get("/token-manager").status_code == 401


def test_token_manager_csp_allows_google_oauth_redirect(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    page = client.get("/token-manager")
    assert page.status_code == 200
    csp = page.headers.get("content-security-policy", "")
    assert "form-action 'self' https://accounts.google.com" in csp


def test_refresh_token_button_always_gives_feedback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)

    async def _remove_oauth_config() -> None:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(OAuthClientConfig))
            await db.commit()

    client.portal.call(_remove_oauth_config)
    page = client.get("/token-manager")
    assert page.status_code == 200
    assert "Save the Google OAuth client ID and secret" in page.text
    assert "disabled title=" not in page.text

    token = _csrf(client, "/token-manager")
    response = client.post(
        "/dashboard/google/token/refresh-token/start",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/connections"


def test_generate_refresh_token_returns_it_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    _connect_google(client, monkeypatch)

    async def fake_exchange(db: Any, code: str, redirect_uri: str) -> dict[str, Any]:
        return _exchange_payload(refresh_token=NEW_REFRESH)

    async def fake_profile(access_token: str) -> str:
        return "owner@gmail.com"

    monkeypatch.setattr("app.routers.connections.exchange_google_code", fake_exchange)
    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    token = _csrf(client, "/token-manager")
    start = client.post(
        "/dashboard/google/token/refresh-token/start",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert start.status_code == 303
    location = start.headers["location"]
    query = parse_qs(urlparse(location).query)
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    state = query["state"][0]

    response = client.get(
        "/auth/google/callback",
        params={"code": "new-auth-code", "state": state},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert NEW_REFRESH in response.text
    assert OLD_REFRESH not in response.text
    assert CLIENT_SECRET not in response.text
    assert "location" not in {key.lower() for key in response.headers}
    assert response.headers.get("cache-control") == "no-store"
    assert 'data-copy-source="#google-refresh-token"' in response.text
    assert GOOGLE_ID in response.text
    assert "Copy this now" in response.text

    stored = client.portal.call(_stored_google)
    assert stored is not None
    assert stored["refresh_token"] == NEW_REFRESH
    assert stored["account_id"] == GOOGLE_ID

    again = client.get("/token-manager")
    assert again.status_code == 200
    assert NEW_REFRESH not in again.text


def test_missing_refresh_token_leaves_existing_connection_intact(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    _connect_google(client, monkeypatch)

    async def fake_exchange(db: Any, code: str, redirect_uri: str) -> dict[str, Any]:
        payload = _exchange_payload()
        payload.pop("refresh_token", None)
        return payload

    async def fake_profile(access_token: str) -> str:
        return "owner@gmail.com"

    monkeypatch.setattr("app.routers.connections.exchange_google_code", fake_exchange)
    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    token = _csrf(client, "/token-manager")
    start = client.post(
        "/dashboard/google/token/refresh-token/start",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    state = parse_qs(urlparse(start.headers["location"]).query)["state"][0]
    callback = client.get(
        "/auth/google/callback",
        params={"code": "no-refresh-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/token-manager"

    page = client.get("/token-manager")
    assert "did not return a refresh token" in page.text
    stored = client.portal.call(_stored_google)
    assert stored is not None
    assert stored["refresh_token"] == OLD_REFRESH


def test_generate_access_token_mints_and_shows_only_access_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    _connect_google(client, monkeypatch)
    holder: list[_TokenHttpClient] = []
    _mock_google_token(
        monkeypatch,
        holder,
        {"access_token": NEW_ACCESS, "expires_in": 3600, "scope": COLAB_SCOPE},
    )

    token = _csrf(client, "/token-manager")
    response = client.post(
        "/dashboard/google/token/access",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert NEW_ACCESS in response.text
    assert OLD_ACCESS not in response.text
    assert OLD_REFRESH not in response.text
    assert CLIENT_SECRET not in response.text
    assert response.headers.get("cache-control") == "no-store"
    assert 'data-copy-source="#google-access-token"' in response.text
    assert "Expires:" in response.text
    assert GOOGLE_ID in response.text

    assert len(holder) == 1
    call = holder[0].calls[0]
    assert call["data"]["grant_type"] == "refresh_token"
    assert call["data"]["refresh_token"] == OLD_REFRESH
    assert call["data"]["client_secret"] == CLIENT_SECRET

    stored = client.portal.call(_stored_google)
    assert stored is not None
    assert stored["access_token"] == NEW_ACCESS
    assert stored["refresh_token"] == OLD_REFRESH


def test_token_manager_actions_require_csrf(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    _connect_google(client, monkeypatch)
    holder: list[_TokenHttpClient] = []
    _mock_google_token(monkeypatch, holder, {"access_token": NEW_ACCESS})

    refresh_start = client.post(
        "/dashboard/google/token/refresh-token/start",
        data={"csrf_token": "wrong"},
        follow_redirects=False,
    )
    assert refresh_start.status_code == 403
    assert "accounts.google.com" not in refresh_start.headers.get("location", "")

    access = client.post(
        "/dashboard/google/token/access",
        data={"csrf_token": "wrong"},
        follow_redirects=False,
    )
    assert access.status_code == 403
    assert NEW_ACCESS not in access.text
    assert holder == []


def test_refresh_token_flow_is_project_scoped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    token = _csrf(client, "/projects")
    created = client.post(
        "/projects",
        data={"csrf_token": token, "name": "Project B", "project_id": "project-b"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    token = _csrf(client, "/projects")
    selected = client.post(
        "/projects/project-b/select",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert selected.status_code == 303

    token = _csrf(client, "/connections")
    saved = client.post(
        "/dashboard/oauth/config",
        data={
            "csrf_token": token,
            "client_id": "client-b.apps.googleusercontent.com",
            "client_secret": CLIENT_SECRET,
            "redirect_uri": "http://testserver/project-b/auth/google/callback",
            "scopes": f"openid {COLAB_SCOPE}",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303

    async def fake_exchange(db: Any, code: str, redirect_uri: str) -> dict[str, Any]:
        assert redirect_uri == "http://testserver/project-b/auth/google/callback"
        return _exchange_payload()

    async def fake_profile(access_token: str) -> str:
        return "owner@gmail.com"

    monkeypatch.setattr("app.routers.connections.exchange_google_code", fake_exchange)
    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    token = _csrf(client, "/token-manager")
    start = client.post(
        "/dashboard/google/token/refresh-token/start",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    query = parse_qs(urlparse(start.headers["location"]).query)
    assert query["redirect_uri"] == ["http://testserver/project-b/auth/google/callback"]
    state = query["state"][0]

    callback = client.get(
        "/auth/google/callback",
        params={"code": "project-b-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 200
    assert NEW_REFRESH in callback.text

    assert client.portal.call(_stored_google, "project-b") is not None
    assert client.portal.call(_stored_google, DEFAULT_PROJECT_ID) is None


def test_expired_access_token_refreshes_automatically(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    _connect_google(client, monkeypatch)
    client.portal.call(_expire_stored_access_token)
    holder: list[_TokenHttpClient] = []
    _mock_google_token(
        monkeypatch,
        holder,
        {"access_token": NEW_ACCESS, "expires_in": 3600, "scope": COLAB_SCOPE},
    )

    async def _resolve() -> str:
        async with AsyncSessionLocal() as db:
            token, _ = await resolve_active_token(db, "colab")
            return token

    assert client.portal.call(_resolve) == NEW_ACCESS
    assert len(holder) == 1
    assert holder[0].calls[0]["data"]["refresh_token"] == OLD_REFRESH


def test_access_token_failure_redirects_without_showing_a_secret(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_owner(client)
    _connect_google(client, monkeypatch)

    async def failing_refresh(db: Any, connection: Any) -> str:
        from app.exceptions import AppError

        raise AppError("Google token refresh failed.", status_code=502, code="google_refresh_failed")

    monkeypatch.setattr("app.services.accounts.refresh_google_token", failing_refresh)
    token = _csrf(client, "/token-manager")
    response = client.post(
        "/dashboard/google/token/access",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/token-manager"
    assert NEW_ACCESS not in response.text
    assert OLD_REFRESH not in response.text


def test_refresh_invalid_grant_marks_connection_expired(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Testing-mode refresh tokens expire ~7 days: refresh must mark the
    connection expired and demand reconnect, not fail as a generic 502."""
    from app.exceptions import AppError

    _seed_owner(client)
    _connect_google(client, monkeypatch)
    client.portal.call(_expire_stored_access_token)

    class _ErrResponse:
        status_code = 400

        def json(self) -> dict[str, Any]:
            return {"error": "invalid_grant"}

    class _ErrClient:
        async def __aenter__(self) -> _ErrClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, *, data: dict[str, Any], headers: dict[str, str]) -> _ErrResponse:
            return _ErrResponse()

    monkeypatch.setattr("app.services.accounts.httpx.AsyncClient", lambda *a, **k: _ErrClient())

    async def _resolve() -> str:
        async with AsyncSessionLocal() as db:
            token, _ = await resolve_active_token(db, "colab")
            return token

    with pytest.raises(AppError) as excinfo:
        client.portal.call(_resolve)
    assert excinfo.value.code == "google_reconnect_required"
    assert excinfo.value.status_code == 409

    async def _stored_status() -> str | None:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    select(ProviderConnection)
                    .where(ProviderConnection.provider == "colab")
                    .order_by(ProviderConnection.created_at.desc())
                )
            ).scalars().first()
            return row.status if row else None

    assert client.portal.call(_stored_status) == "expired"


def test_reconnect_same_google_account_updates_row_in_place(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-authentication (e.g. weekly Testing-mode expiry) must update the
    existing saved account, not pile up duplicates."""
    _seed_owner(client)
    _connect_google(client, monkeypatch, refresh_token="refresh-one")
    _connect_google(client, monkeypatch, refresh_token="refresh-two")

    async def _rows() -> list[tuple[int, str, str]]:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(ProviderConnection).where(ProviderConnection.provider == "colab")
                )
            ).scalars().all()
            return [
                (
                    1 if r.is_active else 0,
                    r.status,
                    str(json.loads(decrypt_secret(r.credential_encrypted)).get("refresh_token") or ""),
                )
                for r in rows
            ]

    rows = client.portal.call(_rows)
    assert len(rows) == 1
    assert rows[0] == (1, "connected", "refresh-two")
