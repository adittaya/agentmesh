"""Tests for the edge-console bridge to the website's Google settings."""

from __future__ import annotations

import json
import re

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import AsyncSessionLocal
from app.models import ProviderConnection
from app.project_context import set_project_id
from app.security import encrypt_secret


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, f"{path}: {page.status_code}"
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, f"no CSRF token on {path}"
    return match.group(1)


def _signup(client: TestClient, email: str = "owner@example.com") -> None:
    response = client.post(
        "/signup",
        data={
            "csrf_token": _csrf(client, "/signup"),
            "email": email,
            "password": "owner-password-1",
            "confirm_password": "owner-password-1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _create_project(client: TestClient, project_id: str = "edge-project") -> None:
    response = client.post(
        "/projects",
        data={
            "csrf_token": _csrf(client, "/projects"),
            "name": "Edge project",
            "project_id": project_id,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


async def _seed_connection(project_id: str, connection_id: str = "conn-1") -> None:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        db.add(
            ProviderConnection(
                id=connection_id,
                project_id=project_id,
                provider="colab",
                label="agent@example.com",
                account="agent@example.com",
                credential_encrypted=encrypt_secret(
                    json.dumps({"access_token": "fake", "refresh_token": "fake"})
                ),
                is_active=True,
                is_enabled=True,
                status="connected",
            )
        )
        await db.commit()


def test_console_google_state_reads_website_store(client: TestClient) -> None:
    _signup(client)
    _create_project(client)
    client.portal.call(_seed_connection, "edge-project")

    response = client.get("/edge-project/api/v1/console/google")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["project_id"] == "edge-project"
    assert [item["id"] for item in data["connections"]] == ["conn-1"]
    assert data["oauth"]["configured"] is False


def test_console_saves_oauth_config_to_website_store(client: TestClient) -> None:
    _signup(client)
    _create_project(client)
    response = client.post(
        "/edge-project/api/v1/console/oauth-config",
        json={
            "client_id": "console-client.apps.googleusercontent.com",
            "client_secret": "console-secret-value",
            "redirect_uri": "http://testserver/edge-project/auth/google/callback",
            "scopes": "",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["oauth"]["client_id"].startswith("console-client")
    page = client.get("/connections").text
    assert "console-client" in page


def test_console_can_activate_and_delete_website_connection(client: TestClient) -> None:
    _signup(client)
    _create_project(client)
    client.portal.call(_seed_connection, "edge-project")

    activated = client.post("/edge-project/api/v1/console/connections/conn-1/activate")
    assert activated.status_code == 200, activated.text
    assert activated.json()["connection"]["is_active"] is True

    removed = client.delete("/edge-project/api/v1/console/connections/conn-1")
    assert removed.status_code == 200, removed.text

    async def _remaining() -> int:
        async with AsyncSessionLocal() as db:
            rows = await db.scalars(
                select(ProviderConnection).where(ProviderConnection.id == "conn-1")
            )
            return len(rows.all())

    assert client.portal.call(_remaining) == 0
    assert client.delete("/edge-project/api/v1/console/connections/conn-1").status_code == 404


async def _bad_client_row(project_id: str) -> None:
    from app.models import OAuthClientConfig, utcnow

    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        db.add(
            OAuthClientConfig(
                project_id=project_id,
                client_id="http://bad-client.apps.googleusercontent.com",
                redirect_uri="http://testserver/edge-project/auth/google/callback",
                scopes="",
                updated_at=utcnow(),
            )
        )
        await db.commit()


def test_oauth_client_id_url_prefix_is_auto_repaired(client: TestClient) -> None:
    _signup(client)
    _create_project(client)
    client.portal.call(_bad_client_row, "edge-project")

    page = client.get("/connections").text
    assert "http://bad-client" not in page
    assert "bad-client.apps.googleusercontent.com" in page

    saved = client.post(
        "/edge-project/api/v1/console/oauth-config",
        json={
            "client_id": "https://saved-client.apps.googleusercontent.com",
            "client_secret": "saved-secret-value",
            "redirect_uri": "http://testserver/edge-project/auth/google/callback",
            "scopes": "",
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["oauth"]["client_id"] == "saved-client.apps.googleusercontent.com"


def test_repair_oauth_client_ids_fixes_existing_rows(client: TestClient) -> None:
    from app.services.accounts import repair_oauth_client_ids

    _signup(client)
    _create_project(client)
    client.portal.call(_bad_client_row, "edge-project")

    async def _repair() -> int:
        async with AsyncSessionLocal() as db:
            return await repair_oauth_client_ids(db)

    assert client.portal.call(_repair) == 1
    assert client.portal.call(_repair) == 0
