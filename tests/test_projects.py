"""Tests for isolated, project-scoped AgentMesh workspaces."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import AgentFile, ProviderConnection, SandboxProfile
from app.project_context import DEFAULT_PROJECT_ID, get_project_id, set_project_id
from app.security import encrypt_secret
from app.services.accounts import (
    get_oauth_config,
    save_oauth_config,
    set_tool_permission,
)
from app.services.api_keys import create_api_key
from app.services.integrations import (
    get_integration,
    set_integration_enabled,
    update_integration_config,
)
from app.services.projects import create_project

MCP_PATHS = (
    "/Collab/MCP",
    "/Sandbox/MCP",
    "/Package/MCP",
    "/GitHub/MCP",
    "/Drive/MCP",
    "/UniversalAPI/MCP",
)


def _csrf(client: TestClient, path: str = "/projects") -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, f"CSRF token not rendered on {path}"
    return match.group(1)


async def _create_project(name: str, project_id: str) -> str:
    async with AsyncSessionLocal() as db:
        return str((await create_project(db, name, project_id)).id)


async def _enable_github(
    project_id: str, token: str, deny_file_tool: bool = False
) -> None:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        await set_integration_enabled(db, "github_mcp", True)
        await update_integration_config(db, "github_mcp", {"access_token": token})
        db.add(
            ProviderConnection(
                project_id=project_id,
                provider="github",
                label=token,
                account=token,
                credential_encrypted=encrypt_secret(json.dumps({"access_token": token})),
                is_active=True,
                is_enabled=True,
                status="connected",
            )
        )
        if deny_file_tool:
            await set_tool_permission(db, "github_mcp", "get_file_contents", False)
        await db.commit()


async def _integration_config(project_id: str) -> dict[str, Any]:
    from app.services.integrations import dump_config

    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        record = await get_integration(db, "github_mcp")
        assert record is not None
        return dump_config(record)


async def _tool_enabled(project_id: str, tool_name: str) -> bool:
    from app.services.accounts import is_tool_enabled

    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        return await is_tool_enabled(db, "github_mcp", tool_name)


async def _oauth_redirect(project_id: str) -> str:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        config = await get_oauth_config(db, "https://agentmesh.example")
        return str(config["redirect_uri"])


async def _save_oauth(project_id: str) -> None:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        await save_oauth_config(
            db,
            "client-123.apps.googleusercontent.com",
            "secret-abc",
            f"http://testserver/{project_id}/auth/google/callback",
            "openid",
        )


async def _google_connections(project_id: str) -> list[str]:
    async with AsyncSessionLocal() as db:
        result = await db.scalars(
            select(ProviderConnection).where(
                ProviderConnection.project_id == project_id,
                ProviderConnection.provider == "colab",
            )
        )
        return [str(row.account) for row in result.all()]


async def _project_key(project_id: str) -> str:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        _record, raw = await create_api_key(
            db, name="Project A key", expires_in="never", scopes=["*"]
        )
        return raw


async def _create_sandbox(project_id: str, name: str) -> str:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        profile = SandboxProfile(
            project_id=project_id,
            name=name,
            csb_api_key=encrypt_secret("sandbox-key"),
            csb_sandbox_id=f"sb-{project_id}",
            status="active",
        )
        db.add(profile)
        await db.commit()
        await db.refresh(profile)
        return str(profile.id)


async def _sandbox_exists(profile_id: str) -> bool:
    async with AsyncSessionLocal() as db:
        return await db.get(SandboxProfile, profile_id) is not None


def _switch_project(client: TestClient, project_id: str) -> None:
    token = _csrf(client)
    response = client.post(
        f"/projects/{project_id}/select",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_project_pages_create_switch_rename_and_delete(client: TestClient) -> None:
    token = _csrf(client)
    created = client.post(
        "/projects",
        data={"csrf_token": token, "name": "Mobile app", "project_id": "mobile-app"},
        follow_redirects=False,
    )
    assert created.status_code == 303

    page = client.get("/projects")
    assert "Mobile app" in page.text
    assert "mobile-app" in page.text
    assert "http://testserver/mobile-app/Collab/MCP" in page.text
    assert "http://testserver/mobile-app/GitHub/MCP" in page.text
    assert "http://testserver/mobile-app/Drive/MCP" in page.text

    token = _csrf(client)
    switched = client.post(
        "/projects/mobile-app/select",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert switched.status_code == 303
    assert "Mobile app" in client.get("/connections").text

    token = _csrf(client)
    renamed = client.post(
        "/projects/mobile-app/rename",
        data={"csrf_token": token, "name": "Mobile workspace"},
        follow_redirects=False,
    )
    assert renamed.status_code == 303
    assert "Mobile workspace" in client.get("/projects").text

    token = _csrf(client)
    deleted = client.post(
        "/projects/mobile-app/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    assert "Mobile workspace" not in client.get("/projects").text
    assert client.get("/mobile-app/Collab/MCP").status_code == 404


def test_unknown_project_returns_404(client: TestClient) -> None:
    assert client.get("/does-not-exist/Collab/MCP").status_code == 404
    assert client.post("/does-not-exist/GitHub/MCP", json={"jsonrpc": "2.0"}).status_code == 404


@pytest.mark.parametrize("path", MCP_PATHS)
def test_all_prefixed_mcp_endpoints_report_their_project(
    client: TestClient, path: str
) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    response = client.get(f"/{project_id}{path}")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["endpoint"] == f"/{project_id}{path}"
    assert data["project_id"] == project_id


@pytest.mark.parametrize(
    ("path", "integration_key", "tool_name"),
    [
        ("/Collab/MCP", "colab_gpu", "colab_check_gpu"),
        ("/Sandbox/MCP", "codesandbox_compute", "sandbox_list"),
        ("/Package/MCP", "package_downloader", "resolve_dependencies"),
        ("/GitHub/MCP", "github_mcp", "github_repo_read"),
        ("/Drive/MCP", "google_drive", "drive_search_files"),
        ("/UniversalAPI/MCP", "universal_api", "api_call"),
    ],
)
def test_prefixed_mcp_tool_permissions_are_project_isolated(
    client: TestClient,
    path: str,
    integration_key: str,
    tool_name: str,
) -> None:
    project_a = client.portal.call(_create_project, "Project A", "project-a")
    project_b = client.portal.call(_create_project, "Project B", "project-b")

    async def _prepare(project_id: str, deny: bool) -> None:
        async with AsyncSessionLocal() as db:
            set_project_id(db, project_id)
            await set_integration_enabled(db, integration_key, True)
            await update_integration_config(
                db, integration_key, {"access_token": f"token-{project_id}"}
            )
            await set_tool_permission(db, integration_key, tool_name, not deny)

    client.portal.call(_prepare, project_a, True)
    client.portal.call(_prepare, project_b, False)

    def _names(project_id: str) -> set[str]:
        response = client.post(
            f"/{project_id}{path}", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1}
        )
        assert response.status_code == 200, response.text
        assert "error" not in response.json(), response.json()
        return {str(item["name"]) for item in response.json()["result"]["tools"]}

    assert tool_name not in _names(project_a)
    assert tool_name in _names(project_b)


def test_prefixed_universal_mcp_permissions_are_project_isolated(client: TestClient) -> None:
    project_a = client.portal.call(_create_project, "Project A", "project-a")
    project_b = client.portal.call(_create_project, "Project B", "project-b")

    async def _prepare(project_id: str, deny: bool) -> None:
        async with AsyncSessionLocal() as db:
            set_project_id(db, project_id)
            await set_integration_enabled(db, "colab_gpu", True)
            await update_integration_config(db, "colab_gpu", {"access_token": f"token-{project_id}"})
            await set_tool_permission(db, "colab_gpu", "colab_check_gpu", not deny)

    client.portal.call(_prepare, project_a, True)
    client.portal.call(_prepare, project_b, False)

    def _names(project_id: str) -> set[str]:
        response = client.post(
            f"/{project_id}/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1}
        )
        assert response.status_code == 200, response.text
        return {str(item["name"]) for item in response.json()["result"]["tools"]}

    assert "colab_check_gpu" not in _names(project_a)
    assert "colab_check_gpu" in _names(project_b)


def test_prefixed_universal_endpoint_reports_project_paths(client: TestClient) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    response = client.get(f"/{project_id}/MCP")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["endpoint"] == f"/{project_id}/MCP"
    assert data["project_id"] == project_id
    assert data["integrations"][0]["dedicated_path"] == f"/{project_id}/Collab/MCP"


def test_github_accounts_tools_and_integration_settings_are_isolated(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_a = client.portal.call(_create_project, "Project A", "project-a")
    project_b = client.portal.call(_create_project, "Project B", "project-b")
    client.portal.call(_enable_github, project_a, "token-a", True)
    client.portal.call(_enable_github, project_b, "token-b")

    assert client.portal.call(_integration_config, project_a).get("access_token") == "token-a"
    assert client.portal.call(_integration_config, project_b).get("access_token") == "token-b"
    assert client.portal.call(_tool_enabled, project_a, "get_file_contents") is False
    assert client.portal.call(_tool_enabled, project_b, "get_file_contents") is True

    async def fake_call(_integration: Any, name: str, _arguments: dict[str, Any]) -> Any:
        from app.security import decrypt_secret

        config = json.loads(decrypt_secret(_integration.config_encrypted))
        return {"tool": name, "token": config.get("access_token")}

    monkeypatch.setattr("app.routers.mcp_public.call_github_mcp", fake_call)
    body = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {
            "name": "get_file_contents",
            "arguments": {"owner": "o", "repo": "r", "path": "README.md"},
        },
        "id": 1,
    }

    denied = client.post(f"/{project_a}/GitHub/MCP", json=body)
    assert denied.json()["error"]["code"] == -32003

    allowed = client.post(f"/{project_b}/GitHub/MCP", json=body)
    assert allowed.json()["result"]["structuredContent"]["token"] == "token-b"

    # Machine-facing URLs ignore the browser's selected project. Even after
    # switching the website to project A, the unprefixed endpoint stays default.
    token = _csrf(client)
    client.post(
        f"/projects/{project_a}/select",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    unprefixed = client.post("/GitHub/MCP", json=body)
    assert unprefixed.json()["error"]["code"] == -32001


def test_oauth_redirect_uri_is_project_scoped(client: TestClient) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    assert client.portal.call(_oauth_redirect, DEFAULT_PROJECT_ID) == (
        "https://agentmesh.example/auth/google/callback"
    )
    assert client.portal.call(_oauth_redirect, project_id) == (
        f"https://agentmesh.example/{project_id}/auth/google/callback"
    )

    page = client.get("/projects")
    assert "http://testserver/auth/google/callback" in page.text
    assert f"http://testserver/{project_id}/auth/google/callback" in page.text


def test_projects_page_uses_saved_redirect_uri(client: TestClient) -> None:
    project_id = client.portal.call(_create_project, "Project B", "project-b")

    async def _save_custom_redirect() -> None:
        async with AsyncSessionLocal() as db:
            set_project_id(db, project_id)
            await save_oauth_config(
                db,
                "client-123.apps.googleusercontent.com",
                "secret-abc",
                "https://oauth.example.test/custom/callback",
            )

    client.portal.call(_save_custom_redirect)
    page = client.get("/projects")
    assert "https://oauth.example.test/custom/callback" in page.text
    assert f"http://testserver/{project_id}/auth/google/callback" not in page.text
    assert "secret-abc" not in page.text


def test_project_scoped_google_oauth_callback(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    client.portal.call(_save_oauth, project_id)
    token = _csrf(client)
    client.post(
        f"/projects/{project_id}/select",
        data={"csrf_token": token},
        follow_redirects=False,
    )

    start = client.get("/auth/google/start", follow_redirects=False)
    assert start.status_code == 303
    location = start.headers["location"]
    query = parse_qs(urlparse(location).query)
    assert query["redirect_uri"] == [
        f"http://testserver/{project_id}/auth/google/callback"
    ]
    state = query["state"][0]

    async def fake_exchange(db: Any, code: str, redirect_uri: str) -> dict[str, Any]:
        return {"access_token": "google-token", "expires_in": 3600}

    async def fake_profile(access_token: str) -> str:
        return "owner@gmail.com"

    monkeypatch.setattr("app.routers.connections.exchange_google_code", fake_exchange)
    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    callback = client.get(
        f"/{project_id}/auth/google/callback",
        params={"code": "auth-code", "state": state},
        follow_redirects=False,
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/connections"
    assert client.portal.call(_google_connections, project_id) == ["owner@gmail.com"]
    assert client.portal.call(_google_connections, DEFAULT_PROJECT_ID) == []


def test_generated_keys_are_bound_to_their_project(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    raw_key = client.portal.call(_project_key, project_id)
    monkeypatch.setattr(settings, "control_api_token", "static-token")
    headers = {"Authorization": f"Bearer {raw_key}"}

    assert client.get("/api/v1/sandboxes", headers=headers).status_code == 401

    scoped = client.get(f"/{project_id}/api/v1/sandboxes", headers=headers)
    assert scoped.status_code == 200, scoped.text
    assert scoped.json() == {"sandboxes": []}


def test_sandbox_actions_cannot_cross_projects(client: TestClient) -> None:
    project_a = client.portal.call(_create_project, "Project A", "project-a")
    project_b = client.portal.call(_create_project, "Project B", "project-b")
    sandbox_b = client.portal.call(_create_sandbox, project_b, "B sandbox")
    _switch_project(client, project_a)

    token = _csrf(client, "/")
    response = client.post(
        f"/dashboard/sandbox/{sandbox_b}/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.portal.call(_sandbox_exists, sandbox_b) is True

    _switch_project(client, project_b)
    token = _csrf(client, "/")
    response = client.post(
        f"/dashboard/sandbox/{sandbox_b}/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.portal.call(_sandbox_exists, sandbox_b) is False


def test_generated_manifest_url_targets_selected_project(client: TestClient) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    raw_key = client.portal.call(_project_key, project_id)
    _switch_project(client, project_id)

    keys_page = client.get("/keys")
    expected_url = f"http://testserver/{project_id}/agent.md?token={raw_key}"
    assert expected_url in keys_page.text

    manifest = client.get(f"/{project_id}/agent.md")
    assert manifest.status_code == 200, manifest.text
    assert f"http://testserver/{project_id}/api/v1/sandboxes" in manifest.text
    assert "http://testserver/api/v1/sandboxes" not in manifest.text


def test_manifest_explains_default_urls_with_unprefixed_base(client: TestClient) -> None:
    default_manifest = client.get("/agent.md")
    assert default_manifest.status_code == 200, default_manifest.text
    assert "`http://testserver/api/v1/...` both address the" in default_manifest.text

    project_id = client.portal.call(_create_project, "Project A", "project-a")
    project_manifest = client.get(f"/{project_id}/agent.md")
    assert project_manifest.status_code == 200, project_manifest.text
    assert "`http://testserver/api/v1/...` both address the" in project_manifest.text
    assert f"`http://testserver/{project_id}/api/v1/...` both address" not in project_manifest.text
    assert f"| Base URL | `http://testserver/{project_id}`" in project_manifest.text
    assert f"POST http://testserver/{project_id}/Collab/MCP" in project_manifest.text


def test_direct_sessions_default_to_default_project(client: TestClient) -> None:
    async def _read() -> str:
        async with AsyncSessionLocal() as db:
            return get_project_id(db)

    assert client.portal.call(_read) == DEFAULT_PROJECT_ID


def test_projects_api_lists_project_catalogue(client: TestClient) -> None:
    client.portal.call(_create_project, "Mobile app", "mobile-app")
    response = client.get("/api/v1/projects")
    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["projects"]]
    assert "default" in ids
    assert "mobile-app" in ids


def test_deleting_project_removes_stored_file_bytes(client: TestClient) -> None:
    from app.services.files import storage_path

    async def _create_project() -> str:
        async with AsyncSessionLocal() as db:
            return str((await create_project(db, "With files", "with-files")).id)

    async def _stored_name(token: str) -> str:
        async with AsyncSessionLocal() as db:
            record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
            return record.stored_name if record else ""

    project_id = client.portal.call(_create_project)
    uploaded = client.post(
        f"/{project_id}/api/v1/agent/upload",
        files={"file": ("kept.txt", b"bytes that must not leak", "text/plain")},
    )
    assert uploaded.status_code == 201, uploaded.text
    token = uploaded.json()["token"]
    stored_name = client.portal.call(_stored_name, token)
    assert stored_name and storage_path(stored_name).exists()

    csrf = _csrf(client, "/projects")
    deleted = client.post(
        f"/projects/{project_id}/delete",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    assert not storage_path(stored_name).exists(), "project delete orphaned stored bytes"
    assert client.portal.call(_stored_name, token) == ""
