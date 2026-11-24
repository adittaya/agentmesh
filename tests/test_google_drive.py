"""Tests for the Google Drive MCP integration and public endpoints."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.database import AsyncSessionLocal
from app.exceptions import AppError
from app.models import Integration, ProviderConnection, utcnow
from app.project_context import DEFAULT_PROJECT_ID, set_project_id
from app.security import encrypt_secret
from app.services.accounts import (
    DRIVE_FILE_SCOPE,
    DRIVE_READONLY_SCOPE,
    add_google_connection,
    build_google_authorize_url,
    drive_scopes_granted,
    get_oauth_config,
    merge_google_scopes,
    save_oauth_config,
    set_tool_permission,
)
from app.services.google_drive import (
    DRIVE_MCP_URL,
    DRIVE_REST_URL,
    DRIVE_TOOL_ALIASES,
    DRIVE_UPLOAD_URL,
    DriveNotConfigured,
    call_google_drive_tool,
    drive_catalog_tools,
)
from app.services.integrations import (
    ensure_builtin_integrations,
    get_integration,
    set_integration_enabled,
    update_integration_config,
)
from app.services.mcp_gateway import IntegrationNotReady, UpstreamServiceError
from app.services.projects import create_project

DRIVE_SCOPES = f"openid {DRIVE_READONLY_SCOPE} {DRIVE_FILE_SCOPE}"


@pytest.fixture(autouse=True)
def seed_integrations(client: TestClient) -> Any:
    async def _seed() -> None:
        async with AsyncSessionLocal() as db:
            await ensure_builtin_integrations(db)

    client.portal.call(_seed)
    yield


def _integration(config: dict[str, Any], *, enabled: bool = True) -> Integration:
    return Integration(
        key="google_drive",
        name="Google Drive MCP",
        type="mcp",
        enabled=1 if enabled else 0,
        status="active",
        config_encrypted=encrypt_secret(json.dumps(config)),
    )


def _rpc(name: str | None = None, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": "tools/call", "id": 1}
    if name is not None:
        body["params"] = {"name": name, "arguments": arguments or {}}
    return body


class _FakeResponse:
    def __init__(
        self, payload: dict[str, Any] | None = None, content: bytes = b"", status_code: int = 200
    ) -> None:
        self.status_code = status_code
        self.headers = {"content-type": "application/json"}
        if content:
            self.content = content
            self._payload = {}
        else:
            self._payload = payload or {}
            self.content = json.dumps(self._payload).encode("utf-8")

    def json(self) -> dict[str, Any]:
        return self._payload


def _fake_rest_http(
    monkeypatch: pytest.MonkeyPatch,
    captured: dict[str, Any],
    responses: list[_FakeResponse] | None = None,
) -> None:
    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured["client_kwargs"] = kwargs

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def _respond(self, method: str, url: str, **kwargs: object) -> _FakeResponse:
            captured.setdefault("calls", []).append(
                {"method": method, "url": url, **kwargs}
            )
            index = len(captured["calls"]) - 1
            if responses and index < len(responses):
                return responses[index]
            return _FakeResponse({"files": [], "nextPageToken": ""})

        async def request(self, method: str, url: str, **kwargs: object) -> _FakeResponse:
            return await self._respond(method, url, **kwargs)

        async def post(self, url: str, **kwargs: object) -> _FakeResponse:
            return await self._respond("POST", url, **kwargs)

    monkeypatch.setattr("app.services.google_drive.httpx.AsyncClient", FakeClient)


# ── Drive REST request contract ───────────────────────────────────────────────


def test_drive_rest_sends_bearer_token_and_normalized_query(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    _fake_rest_http(monkeypatch, captured)

    integration = _integration({"access_token": "server-side-token"})
    result = client.portal.call(
        lambda: call_google_drive_tool(
            integration, "drive_search_files", {"query": "title contains 'Report'"}
        )
    )

    assert result["ok"] is True
    assert result["endpoint"] == DRIVE_REST_URL
    assert result["tool"] == "search_files"
    call = captured["calls"][0]
    assert call["method"] == "GET"
    assert call["url"] == f"{DRIVE_REST_URL}/files"
    assert call["headers"]["Authorization"] == "Bearer server-side-token"
    # The old "title" spelling is translated to Drive API v3's "name".
    assert call["params"]["q"] == "name contains 'Report'"
    # files.list needs file fields nested under the response's files array.
    assert call["params"]["fields"].startswith("nextPageToken,files(")


def test_drive_accepts_canonical_names(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    _fake_rest_http(monkeypatch, captured)

    integration = _integration({"access_token": "server-side-token"})
    result = client.portal.call(
        lambda: call_google_drive_tool(
            integration, "search_files", {"query": "name contains 'Report'"}
        )
    )
    assert result["ok"] is True
    assert captured["calls"][0]["url"] == f"{DRIVE_REST_URL}/files"


def test_drive_file_tools_use_the_file_transfer_timeout(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    responses = [
        _FakeResponse({"files": [], "nextPageToken": ""}),
        _FakeResponse({"id": "file-1", "name": "note.txt", "mimeType": "text/plain"}),
        _FakeResponse(content=b"hello world"),
    ]
    _fake_rest_http(monkeypatch, captured, responses)
    integration = _integration({"access_token": "server-side-token"})

    client.portal.call(
        lambda: call_google_drive_tool(
            integration, "drive_search_files", {"query": "name contains 'Report'"}
        )
    )
    assert captured["client_kwargs"]["timeout"] == 60.0

    result = client.portal.call(
        lambda: call_google_drive_tool(
            integration, "drive_download_file_content", {"fileId": "file-1"}
        )
    )
    assert captured["client_kwargs"]["timeout"] == 120.0
    assert captured["calls"][-1]["params"]["alt"] == "media"
    text = result["result"]["content"][0]["text"]
    assert "encoding" in text and "base64" in text


def test_drive_create_uses_upload_endpoint(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    _fake_rest_http(
        monkeypatch,
        captured,
        [_FakeResponse({"id": "new-1", "name": "smoke.txt", "mimeType": "text/plain"})],
    )
    integration = _integration({"access_token": "server-side-token"})

    result = client.portal.call(
        lambda: call_google_drive_tool(
            integration,
            "drive_create_file",
            {"title": "smoke.txt", "textContent": "hello world"},
        )
    )
    call = captured["calls"][0]
    assert call["method"] == "POST"
    assert call["url"] == DRIVE_UPLOAD_URL
    assert call["params"]["uploadType"] == "multipart"
    assert call["headers"]["Content-Type"].startswith("multipart/related; boundary=")
    assert b"hello world" in call["content"]
    assert result["tool"] == "create_file"


def test_drive_delete_file_calls_rest_delete(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    _fake_rest_http(monkeypatch, captured)
    integration = _integration({"access_token": "server-side-token"})

    result = client.portal.call(
        lambda: call_google_drive_tool(integration, "drive_delete_file", {"fileId": "file-1"})
    )
    call = captured["calls"][0]
    assert call["method"] == "DELETE"
    assert call["url"] == f"{DRIVE_REST_URL}/files/file-1"
    assert result["tool"] == "delete_file"


def test_drive_list_subresources_wrap_fields(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    _fake_rest_http(monkeypatch, captured, [_FakeResponse({"permissions": []})])
    integration = _integration({"access_token": "server-side-token"})

    client.portal.call(
        lambda: call_google_drive_tool(
            integration, "drive_get_file_permissions", {"fileId": "file-1"}
        )
    )
    assert captured["calls"][0]["params"]["fields"].startswith(
        "nextPageToken,permissions("
    )

    captured.clear()
    _fake_rest_http(
        monkeypatch,
        captured,
        [
            _FakeResponse({"id": "file-1", "name": "note.txt", "mimeType": "text/plain"}),
            _FakeResponse(content=b"hello"),
            _FakeResponse({"comments": []}),
        ],
    )
    client.portal.call(
        lambda: call_google_drive_tool(
            integration,
            "drive_read_file_content",
            {"fileId": "file-1", "includeComments": True},
        )
    )
    assert captured["calls"][-1]["params"]["fields"].startswith(
        "nextPageToken,comments("
    )


def test_drive_rest_errors_are_reported(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_rest_http(
        monkeypatch,
        {},
        [_FakeResponse({"error": {"message": "API disabled"}}, status_code=403)],
    )
    integration = _integration({"access_token": "server-side-token"})
    with pytest.raises(UpstreamServiceError) as excinfo:
        client.portal.call(
            lambda: call_google_drive_tool(integration, "drive_search_files", {"query": "x"})
        )
    assert "API disabled" in str(excinfo.value)


def test_drive_unknown_tool_is_rejected(client: TestClient) -> None:
    integration = _integration({"access_token": "server-side-token"})
    with pytest.raises(AppError) as excinfo:
        client.portal.call(lambda: call_google_drive_tool(integration, "drive_delete_everything"))
    assert excinfo.value.code == "drive_tool_unknown"


def test_drive_requires_credentials_and_enabled_toggle(client: TestClient) -> None:
    with pytest.raises(DriveNotConfigured):
        client.portal.call(lambda: call_google_drive_tool(_integration({}), "drive_search_files"))
    with pytest.raises(IntegrationNotReady):
        client.portal.call(
            lambda: call_google_drive_tool(
                _integration({"access_token": "token"}, enabled=False), "drive_search_files"
            )
        )


def test_drive_catalog_matches_alias_registry() -> None:
    names = {str(item["name"]) for item in drive_catalog_tools()}
    assert names == set(DRIVE_TOOL_ALIASES)
    assert len(names) == 9
    assert all(name.startswith("drive_") for name in names)


def test_existing_drive_record_upgrades_endpoint_and_tools(client: TestClient) -> None:
    async def check() -> None:
        async with AsyncSessionLocal() as db:
            drive = await get_integration(db, "google_drive")
            assert drive is not None
            drive.endpoint = DRIVE_MCP_URL
            await db.commit()
            await ensure_builtin_integrations(db)
            await db.refresh(drive)
            assert drive.endpoint == DRIVE_REST_URL
            permissions = json.loads(drive.permissions_json or "{}")
            names = {tool["name"] for tool in permissions.get("tools", [])}
            assert "drive_delete_file" in names

    client.portal.call(check)


def test_drive_scopes_granted_requires_both_scopes() -> None:
    assert drive_scopes_granted(DRIVE_SCOPES)
    assert not drive_scopes_granted(f"openid {DRIVE_READONLY_SCOPE}")
    assert not drive_scopes_granted(f"openid {DRIVE_FILE_SCOPE}")
    assert not drive_scopes_granted("openid https://www.googleapis.com/auth/colaboratory")
    assert not drive_scopes_granted("")


def test_stale_saved_permissions_are_upgraded_with_drive_scopes() -> None:
    stale = "openid https://www.googleapis.com/auth/colaboratory"
    merged = merge_google_scopes(stale)
    assert drive_scopes_granted(merged)
    assert "openid" in merged
    assert "https://www.googleapis.com/auth/colaboratory" in merged


def test_authorize_url_always_requests_drive_scopes() -> None:
    from urllib.parse import parse_qs, urlparse

    stale = "openid https://www.googleapis.com/auth/colaboratory"
    url = build_google_authorize_url("client.apps.googleusercontent.com", "https://example.test/cb", "state", stale)
    query = parse_qs(urlparse(url).query)
    assert drive_scopes_granted(query["scope"][0])
    assert query["prompt"] == ["consent"]
    assert query["access_type"] == ["offline"]


def test_get_oauth_config_upgrades_stale_project_permissions(client: TestClient) -> None:
    async def check() -> None:
        async with AsyncSessionLocal() as db:
            set_project_id(db, DEFAULT_PROJECT_ID)
            await save_oauth_config(
                db,
                "client.apps.googleusercontent.com",
                "secret",
                "https://example.test/callback",
                "openid https://www.googleapis.com/auth/colaboratory",
            )
            config = await get_oauth_config(db)
        assert drive_scopes_granted(str(config["scopes"]))

    client.portal.call(check)


# ── Connection auto-enablement ────────────────────────────────────────────────


def test_google_connection_with_drive_scopes_enables_drive(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_profile(_access_token: str) -> str:
        return "drive-owner@gmail.com"

    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    async def connect() -> None:
        async with AsyncSessionLocal() as db:
            await ensure_builtin_integrations(db)
            await add_google_connection(
                db,
                {
                    "access_token": "google-access-token",
                    "refresh_token": "google-refresh-token",
                    "scope": DRIVE_SCOPES,
                },
            )

    client.portal.call(connect)

    async def read() -> dict[str, bool]:
        async with AsyncSessionLocal() as db:
            drive = await get_integration(db, "google_drive")
            colab = await get_integration(db, "colab_gpu")
            assert drive is not None and colab is not None
            return {"drive": bool(drive.enabled), "colab": bool(colab.enabled)}

    flags = client.portal.call(read)
    assert flags == {"drive": True, "colab": True}


def test_google_connection_without_drive_scopes_keeps_drive_off(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_profile(_access_token: str) -> str:
        return "colab-only@gmail.com"

    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    async def connect() -> None:
        async with AsyncSessionLocal() as db:
            await ensure_builtin_integrations(db)
            await add_google_connection(
                db,
                {
                    "access_token": "google-access-token",
                    "refresh_token": "google-refresh-token",
                    "scope": "openid https://www.googleapis.com/auth/colaboratory",
                },
            )

    client.portal.call(connect)

    async def read() -> dict[str, bool]:
        async with AsyncSessionLocal() as db:
            drive = await get_integration(db, "google_drive")
            colab = await get_integration(db, "colab_gpu")
            assert drive is not None and colab is not None
            return {"drive": bool(drive.enabled), "colab": bool(colab.enabled)}

    flags = client.portal.call(read)
    assert flags == {"drive": False, "colab": True}


# ── Public endpoint gating and dispatch ───────────────────────────────────────


async def _enable_drive(config: dict[str, Any] | None = None, project_id: str = DEFAULT_PROJECT_ID) -> None:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        await set_integration_enabled(db, "google_drive", True)
        if config:
            await update_integration_config(db, "google_drive", config)


async def _create_project(name: str, project_id: str) -> str:
    async with AsyncSessionLocal() as db:
        return str((await create_project(db, name, project_id)).id)


async def _connect_google(project_id: str, token: str, account: str) -> None:
    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        db.add(
            ProviderConnection(
                project_id=project_id,
                provider="colab",
                label=account,
                account=account,
                credential_encrypted=encrypt_secret(
                    json.dumps(
                        {
                            "access_token": token,
                            "account": account,
                            "scope": DRIVE_SCOPES,
                            "expires_at": (utcnow() + timedelta(days=1)).isoformat(),
                        }
                    )
                ),
                is_active=True,
                is_enabled=True,
                status="connected",
            )
        )
        await db.commit()


def test_drive_endpoint_is_disabled_by_default(client: TestClient) -> None:
    response = client.post("/Drive/MCP", json=_rpc("drive_search_files"))
    error = response.json()["error"]
    assert error["code"] == -32001
    assert error["data"]["integration"] == "google_drive"


def test_drive_enabled_but_unconfigured_is_gated(client: TestClient) -> None:
    client.portal.call(_enable_drive)
    response = client.post("/Drive/MCP", json=_rpc("drive_search_files"))
    error = response.json()["error"]
    assert error["code"] == -32002
    assert error["data"]["integration"] == "google_drive"


def test_drive_tools_list_uses_catalog(client: TestClient) -> None:
    client.portal.call(_enable_drive, {"access_token": "fake-token"})
    response = client.post("/Drive/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 7})
    data = response.json()
    assert data["id"] == 7
    names = {item["name"] for item in data["result"]["tools"]}
    assert names == {str(item["name"]) for item in drive_catalog_tools()}


def test_drive_tool_through_public_endpoint(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(_enable_drive, {"access_token": "fake-token"})

    async def fake_call(_integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        return {"tool": tool_name, "arguments": arguments}

    monkeypatch.setattr("app.routers.mcp_public.call_google_drive_tool", fake_call)
    response = client.post("/Drive/MCP", json=_rpc("drive_search_files", {"query": "budget"}))
    assert response.json()["result"]["structuredContent"] == {
        "tool": "drive_search_files",
        "arguments": {"query": "budget"},
    }


def test_drive_tool_permission_is_enforced(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client.portal.call(_enable_drive, {"access_token": "fake-token"})

    async def deny() -> None:
        async with AsyncSessionLocal() as db:
            await set_tool_permission(db, "google_drive", "drive_search_files", False)

    client.portal.call(deny)

    async def fake_call(_integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        return {"tool": tool_name}

    monkeypatch.setattr("app.routers.mcp_public.call_google_drive_tool", fake_call)
    response = client.post("/Drive/MCP", json=_rpc("drive_search_files"))
    error = response.json()["error"]
    assert error["code"] == -32003

    listed = client.post("/Drive/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 2})
    names = {item["name"] for item in listed.json()["result"]["tools"]}
    assert "drive_search_files" not in names
    assert "drive_copy_file" in names


def test_drive_info_and_no_store(client: TestClient) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    for path in ("/Drive/MCP", f"/{project_id}/Drive/MCP"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert response.headers.get("cache-control") == "no-store"
        data = response.json()
        assert data["integration"] == "google_drive"
        assert data["endpoint"] == path


def test_prefixed_drive_endpoint_uses_project_active_google_account(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    client.portal.call(_enable_drive)
    client.portal.call(_enable_drive, None, project_id)
    client.portal.call(_connect_google, DEFAULT_PROJECT_ID, "default-token", "default-owner@example.test")
    client.portal.call(_connect_google, project_id, "project-token", "project-owner@example.test")

    async def fake_call(integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        from app.security import decrypt_secret

        config = json.loads(decrypt_secret(integration.config_encrypted))
        return {"tool": tool_name, "access_token": config.get("access_token")}

    monkeypatch.setattr("app.routers.mcp_public.call_google_drive_tool", fake_call)
    body = _rpc("drive_list_recent_files")

    default = client.post("/Drive/MCP", json=body)
    assert default.json()["result"]["structuredContent"]["access_token"] == "default-token"

    scoped = client.post(f"/{project_id}/Drive/MCP", json=body)
    assert scoped.json()["result"]["structuredContent"]["access_token"] == "project-token"


def test_drive_tools_appear_in_universal_endpoint(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client.portal.call(_enable_drive, {"access_token": "fake-token"})

    async def fake_call(_integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        return {"tool": tool_name}

    monkeypatch.setattr("app.routers.mcp_public.call_google_drive_tool", fake_call)

    listed = client.post("/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 4})
    names = {item["name"] for item in listed.json()["result"]["tools"]}
    assert "drive_search_files" in names

    called = client.post("/MCP", json=_rpc("drive_search_files"))
    assert called.json()["result"]["structuredContent"]["tool"] == "drive_search_files"

    info = client.get("/MCP").json()
    by_key = {item["integration"]: item for item in info["integrations"]}
    assert by_key["google_drive"]["enabled"] is True
    assert by_key["google_drive"]["configured"] is True
    assert by_key["google_drive"]["dedicated_path"] == "/Drive/MCP"


def test_drive_universal_info_reports_connection_readiness(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_profile(_access_token: str) -> str:
        return "ready@gmail.com"

    monkeypatch.setattr("app.services.accounts.fetch_google_profile", fake_profile)

    async def connect() -> None:
        async with AsyncSessionLocal() as db:
            await ensure_builtin_integrations(db)
            await add_google_connection(
                db, {"access_token": "google-access-token", "scope": DRIVE_SCOPES}
            )

    client.portal.call(connect)
    info = client.get("/MCP").json()
    by_key = {item["integration"]: item for item in info["integrations"]}
    assert by_key["google_drive"]["enabled"] is True
    # No legacy config exists; readiness comes from the active Google connection.
    assert by_key["google_drive"]["configured"] is True