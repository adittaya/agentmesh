"""Tests for project-scoped MCP endpoint readiness and one-click enablement."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.database import AsyncSessionLocal
from app.services.accounts import add_google_connection
from app.services.integrations import (
    ensure_builtin_integrations,
    get_integration,
    set_integration_enabled,
)
from tests.conftest import csrf_token


def _colab_card(html: str) -> str:
    start = html.index("/Collab/MCP")
    end = html.index("</article>", start)
    return html[start:end]


def test_google_connection_enables_the_colab_bridge(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_profile(_access_token: str) -> str:
        return "ready@gmail.com"

    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    async def connect() -> None:
        async with AsyncSessionLocal() as db:
            await ensure_builtin_integrations(db)
            await add_google_connection(
                db,
                {
                    "access_token": "google-access-token",
                    "refresh_token": "google-refresh-token",
                    "expires_in": 3600,
                },
            )

    client.portal.call(connect)

    async def read() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            record = await get_integration(db, "colab_gpu")
            assert record is not None
            return {"enabled": bool(record.enabled)}

    assert client.portal.call(read)["enabled"] is True


def test_mcp_page_shows_ready_account_and_can_reenable(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_profile(_access_token: str) -> str:
        return "ready@gmail.com"

    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    async def connect() -> None:
        async with AsyncSessionLocal() as db:
            await ensure_builtin_integrations(db)
            await add_google_connection(db, {"access_token": "google-access-token"})

    client.portal.call(connect)

    page = client.get("/mcp")
    assert "Using ready@gmail.com." in _colab_card(page.text)
    assert "Enable this bridge" not in _colab_card(page.text)

    async def disable() -> None:
        async with AsyncSessionLocal() as db:
            await set_integration_enabled(db, "colab_gpu", False)

    client.portal.call(disable)
    page = client.get("/mcp")
    assert "Enable this bridge" in _colab_card(page.text)
    assert "Using ready@gmail.com." not in _colab_card(page.text)

    response = client.post(
        "/dashboard/mcp/enable/colab_gpu",
        data={"csrf_token": csrf_token(client)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/mcp"
    assert "Using ready@gmail.com." in _colab_card(client.get("/mcp").text)


def test_mcp_page_explains_missing_authorization(client: TestClient) -> None:
    async def enable() -> None:
        async with AsyncSessionLocal() as db:
            await ensure_builtin_integrations(db)
            await set_integration_enabled(db, "colab_gpu", True)

    client.portal.call(enable)
    page = client.get("/mcp")
    card = _colab_card(page.text)
    assert "Authorize this project in" in card
    assert "Connected accounts" in card
    assert "Enable this bridge" not in card


def test_enable_route_requires_valid_csrf(client: TestClient) -> None:
    response = client.post(
        "/dashboard/mcp/enable/colab_gpu",
        data={"csrf_token": "wrong"},
        follow_redirects=False,
    )
    assert response.status_code in {400, 403}
