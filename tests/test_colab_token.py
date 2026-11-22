"""Tests for the one-tap Google Colab access-token tab."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models import ProviderConnection
from app.project_context import DEFAULT_PROJECT_ID
from app.security import decrypt_secret

REFRESH_SECRET = "do-not-show-refresh-token"
CLIENT_SECRET = "do-not-show-client-secret"
NEW_ACCESS_TOKEN = "fresh-google-access-token"
COLAB_SCOPE = "https://www.googleapis.com/auth/colaboratory"


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, f"CSRF token not rendered on {path}"
    return match.group(1)


class _TokenResponse:
    status_code = 200

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def json(self) -> dict[str, Any]:
        return self.payload


class _TokenHttpClient:
    def __init__(
        self, holder: list[_TokenHttpClient], status_code: int, payload: dict[str, Any]
    ) -> None:
        self.holder = holder
        self.status_code = status_code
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
    *,
    status_code: int = 200,
    payload: dict[str, Any] | None = None,
) -> None:
    def factory(*args: Any, **kwargs: Any) -> _TokenHttpClient:
        client = _TokenHttpClient(holder, status_code, payload or {})
        holder.append(client)
        return client

    monkeypatch.setattr("app.services.accounts.httpx.AsyncClient", factory)


def _seed_google_connection(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Create an owner, save Google OAuth config and connect an account."""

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

    async def fake_exchange(db: Any, code: str, redirect_uri: str) -> dict[str, Any]:
        return {
            "access_token": "old-access-token",
            "refresh_token": REFRESH_SECRET,
            "expires_in": 3600,
            "scope": f"openid {COLAB_SCOPE}",
        }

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


def test_colab_token_page_is_owner_only(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_google_connection(client, monkeypatch)
    client.cookies.clear()
    assert client.get("/colab/token").status_code == 401

    token = _csrf(client, "/login")
    logged_in = client.post(
        "/login",
        data={"csrf_token": token, "email": "owner@example.com", "password": "correct-horse-battery"},
        follow_redirects=False,
    )
    assert logged_in.status_code == 303
    page = client.get("/colab/token")
    assert page.status_code == 200
    assert "Generate &amp; show token" in page.text
    assert REFRESH_SECRET not in page.text
    assert CLIENT_SECRET not in page.text


def test_generate_colab_token_mints_and_shows_only_access_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_google_connection(client, monkeypatch)
    holder: list[_TokenHttpClient] = []
    _mock_google_token(
        monkeypatch,
        holder,
        payload={
            "access_token": NEW_ACCESS_TOKEN,
            "expires_in": 3600,
            "scope": f"openid {COLAB_SCOPE}",
        },
    )

    token = _csrf(client, "/colab/token")
    response = client.post(
        "/dashboard/colab/token",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert NEW_ACCESS_TOKEN in response.text
    assert REFRESH_SECRET not in response.text
    assert CLIENT_SECRET not in response.text
    assert "old-access-token" not in response.text
    assert "location" not in {key.lower() for key in response.headers}
    assert response.headers.get("cache-control") == "no-store"
    assert 'data-copy-source="#colab-access-token"' in response.text
    assert "Expires:" in response.text
    assert "Generate &amp; show token" in response.text
    assert "Refresh token" in response.text

    assert len(holder) == 1
    call = holder[0].calls[0]
    assert call["url"] == "https://oauth2.googleapis.com/token"
    assert call["data"]["grant_type"] == "refresh_token"
    assert call["data"]["refresh_token"] == REFRESH_SECRET
    assert call["data"]["client_secret"] == CLIENT_SECRET

    async def _stored() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            connection = (
                await db.execute(
                    select(ProviderConnection).where(
                        ProviderConnection.project_id == DEFAULT_PROJECT_ID,
                        ProviderConnection.provider == "colab",
                    )
                )
            ).scalar_one()
            return json.loads(decrypt_secret(connection.credential_encrypted))

    stored = client.portal.call(_stored)
    assert stored["access_token"] == NEW_ACCESS_TOKEN
    assert stored["refresh_token"] == REFRESH_SECRET
    assert "fresh-google-access-token" not in str(stored.get("scope"))


def test_generate_colab_token_requires_csrf(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_google_connection(client, monkeypatch)
    holder: list[_TokenHttpClient] = []
    _mock_google_token(monkeypatch, holder, payload={"access_token": NEW_ACCESS_TOKEN})

    response = client.post(
        "/dashboard/colab/token",
        data={"csrf_token": "wrong-token"},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert NEW_ACCESS_TOKEN not in response.text
    assert holder == []


def test_colab_token_is_project_scoped(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_google_connection(client, monkeypatch)
    holder: list[_TokenHttpClient] = []
    _mock_google_token(monkeypatch, holder, payload={"access_token": NEW_ACCESS_TOKEN})

    token = _csrf(client, "/projects")
    created = client.post(
        "/projects",
        data={"csrf_token": token, "name": "Other", "project_id": "other-project"},
        follow_redirects=False,
    )
    assert created.status_code == 303

    token = _csrf(client, "/colab/token")
    response = client.post(
        "/dashboard/colab/token",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/connections"
    assert NEW_ACCESS_TOKEN not in response.text
    assert holder == []


def test_generate_colab_token_reports_google_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_google_connection(client, monkeypatch)
    holder: list[_TokenHttpClient] = []
    _mock_google_token(monkeypatch, holder, status_code=400, payload={"error": "invalid_grant"})

    token = _csrf(client, "/colab/token")
    response = client.post(
        "/dashboard/colab/token",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/colab/token"
    assert NEW_ACCESS_TOKEN not in response.text
    assert len(holder) == 1
