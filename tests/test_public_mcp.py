"""Tests for public, toggle-gated JSON-RPC MCP endpoints."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import Integration, ProviderConnection, utcnow
from app.project_context import DEFAULT_PROJECT_ID, set_project_id
from app.services.integrations import (
    ensure_builtin_integrations,
    get_integration,
    set_integration_enabled,
    update_integration_config,
)
from app.services.projects import create_project

PATHS = (
    "/Collab/MCP",
    "/Sandbox/MCP",
    "/Package/MCP",
    "/GitHub/MCP",
    "/Drive/MCP",
    "/UniversalAPI/MCP",
)


def _rpc(name: str | None = None, arguments: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": "tools/call", "id": 1}
    if name is not None:
        body["params"] = {"name": name, "arguments": arguments or {}}
    body.update(extra)
    return body


async def _enable(key: str, config: dict[str, Any] | None = None) -> None:
    async with AsyncSessionLocal() as db:
        assert await get_integration(db, key) is not None
        await set_integration_enabled(db, key, True)
        if config:
            await update_integration_config(db, key, config)


async def _create_project(name: str, project_id: str) -> str:
    async with AsyncSessionLocal() as db:
        return str((await create_project(db, name, project_id)).id)


async def _enable_colab(project_id: str, token: str) -> None:
    from app.project_context import set_project_id

    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        await set_integration_enabled(db, "colab_gpu", True)
        await update_integration_config(db, "colab_gpu", {"access_token": token})


async def _connect_google(project_id: str, token: str, account: str) -> None:
    from app.security import encrypt_secret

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
                            "expires_at": (utcnow() + timedelta(days=1)).isoformat(),
                        }
                    )
                ),
                is_active=True,
                is_enabled=True,
                status="connected",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        await db.commit()


async def _integration_token(project_id: str) -> str:
    from app.security import decrypt_secret

    async with AsyncSessionLocal() as db:
        set_project_id(db, project_id)
        record = await get_integration(db, "colab_gpu")
        assert record is not None
        return str(json.loads(decrypt_secret(record.config_encrypted)).get("access_token"))


async def _reset_integrations() -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Integration))
        await db.commit()
        await ensure_builtin_integrations(db)


@pytest.fixture(autouse=True)
def reset_integrations(client: TestClient) -> Any:
    client.portal.call(_reset_integrations)
    yield
    client.portal.call(_reset_integrations)


def test_public_endpoints_are_registered_and_discoverable(client: TestClient) -> None:
    for path in PATHS:
        response = client.get(path)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["endpoint"] == path
        assert data["protocol"] == "jsonrpc-2.0"
        assert data["methods"] == ["initialize", "tools/list", "tools/call"]


def test_public_endpoint_needs_no_bearer_token(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "control_api_token", "production-secret-token")
    # The regular API is protected when a token is configured.
    assert client.get("/api/v1/sandboxes").status_code == 401
    # The friendly MCP endpoint is not, but the integration toggle still applies.
    # Sandbox tools are Colab-backed since the CodeSandbox bridge retired.
    client.portal.call(_enable, "codesandbox_compute")
    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})

    async def fake_call(_integration: Any, name: str, arguments: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        assert name == "list_runtimes"
        return {"result": {"structuredContent": {"runtimes": [{"name": "runtimes/r-1"}]}}}

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)
    response = client.post("/Sandbox/MCP", json=_rpc("sandbox_list"))
    assert response.status_code == 200, response.text
    assert response.json()["result"]["structuredContent"]["sandboxes"] == [
        {"id": "runtimes/r-1", "name": "runtimes/r-1", "status": "active"}
    ]


def test_sandbox_tools_execute_through_public_endpoint(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # CodeSandbox bridge retired: sandbox_* tools run on Colab now.
    client.portal.call(_enable, "codesandbox_compute")
    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, arguments: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        args = arguments or {}
        calls.append((name, args))
        if name == "list_runtimes":
            return {"result": {"structuredContent": {"runtimes": [{"name": "runtimes/r-1"}]}}}
        if name == "list_sessions":
            return {
                "result": {
                    "structuredContent": {
                        "sessions": [{"name": "runtimes/r-1/sessions/s-1"}]
                    }
                }
            }
        if name == "execute_code":
            assert args["session"] == "runtimes/r-1/sessions/s-1"
            marker = "AGENTMESH_RESULT=" + json.dumps(
                {"exit_code": 0, "stdout": "42\n", "stderr": "", "timed_out": False}
            )
            return {"result": {"structuredContent": {"stdout": marker + "\n"}}}
        raise AssertionError(f"unexpected Colab tool: {name}")

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)

    listed = client.post("/Sandbox/MCP", json=_rpc("sandbox_list"))
    assert listed.json()["result"]["structuredContent"]["sandboxes"][0]["id"] == "runtimes/r-1"

    run = client.post(
        "/Sandbox/MCP",
        json=_rpc("sandbox_run", {"sandbox_id": "legacy-profile-id", "command": "echo hi"}),
    )
    data = run.json()
    assert data["result"]["structuredContent"]["stdout"] == "42\n"
    assert data["result"]["structuredContent"]["exit_code"] == 0
    assert data["result"]["structuredContent"]["sandbox_id"] == "runtimes/r-1/sessions/s-1"
    assert any(name == "execute_code" for name, _args in calls)


def test_sandbox_fs_specs_hibernate_remap_to_colab(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(_enable, "codesandbox_compute")
    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, arguments: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        args = arguments or {}
        calls.append((name, args))
        if name == "list_runtimes":
            return {"result": {"structuredContent": {"runtimes": [{"name": "runtimes/r-1"}]}}}
        if name == "list_sessions":
            return {
                "result": {
                    "structuredContent": {
                        "sessions": [{"name": "runtimes/r-1/sessions/s-1"}]
                    }
                }
            }
        if name == "colab_download_file":
            assert args["save_to_dropzone"] is False
            return {"ok": True, "path": "/content/a.txt", "encoding": "text", "content": "hello", "bytes": 5}
        if name == "colab_upload_file":
            return {"ok": True, "path": args["path"], "bytes_written": 5}
        if name == "list_runtime_specs":
            return {"result": {"structuredContent": {"runtimeSpecs": [{"key": {"variant": "VARIANT_CPU"}}]}}}
        if name == "delete_session":
            return {"result": {"structuredContent": {}}}
        raise AssertionError(f"unexpected Colab tool: {name}")

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)

    read = client.post(
        "/Sandbox/MCP",
        json=_rpc("sandbox_fs_read", {"sandbox_id": "x", "path": "content/a.txt"}),
    )
    assert read.json()["result"]["structuredContent"]["content"] == "hello"

    written = client.post(
        "/Sandbox/MCP",
        json=_rpc(
            "sandbox_fs_write",
            {"sandbox_id": "x", "path": "content/a.txt", "content": "hello"},
        ),
    )
    assert written.json()["result"]["structuredContent"]["bytes_written"] == 5

    specs = client.post("/Sandbox/MCP", json=_rpc("sandbox_specs", {"sandbox_id": "x"}))
    assert specs.json()["result"]["structuredContent"]["runtime_specs"]

    hibernated = client.post(
        "/Sandbox/MCP",
        json=_rpc("sandbox_hibernate", {"sandbox_id": "runtimes/r-1/sessions/s-1"}),
    )
    assert hibernated.json()["result"]["structuredContent"]["status"] == "sleeping"
    assert any(name == "delete_session" for name, _args in calls)


def test_orchestrate_parallel_remaps_to_colab(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(_enable, "codesandbox_compute")
    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})
    counter = {"n": 0}

    async def fake_call(_integration: Any, name: str, arguments: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        if name == "list_runtimes":
            return {"result": {"structuredContent": {"runtimes": [{"name": "runtimes/r-1"}]}}}
        if name == "create_session":
            counter["n"] += 1
            return {
                "result": {
                    "structuredContent": {
                        "name": f"runtimes/r-1/sessions/s-{counter['n']}"
                    }
                }
            }
        if name == "execute_code":
            marker = "AGENTMESH_RESULT=" + json.dumps(
                {"exit_code": 0, "stdout": "ok\n", "stderr": "", "timed_out": False}
            )
            return {"result": {"structuredContent": {"stdout": marker + "\n"}}}
        raise AssertionError(f"unexpected Colab tool: {name}")

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)
    response = client.post(
        "/Sandbox/MCP",
        json=_rpc(
            "orchestrate_parallel",
            {
                "tasks": [
                    {"name": "a", "action": "run", "command": "echo a"},
                    {"name": "b", "action": "run", "command": "echo b"},
                ],
                "max_concurrency": 2,
            },
        ),
    )
    results = response.json()["result"]["structuredContent"]["results"]
    assert [item["status"] for item in results] == ["success", "success"]
    assert results[0]["result"]["stdout"] == "ok\n"


def test_artifact_multipart_tools(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})
    monkeypatch.setattr(
        "app.routers.mcp_public.s3_multipart_init",
        lambda stored, ct=None: {"upload_id": "up-1", "key": stored},
    )
    monkeypatch.setattr(
        "app.routers.mcp_public.s3_multipart_part_url",
        lambda stored, upload_id, n, expires_in=3600: f"https://storage.example/{stored}?part={n}",
    )
    created = client.post(
        "/Collab/MCP",
        json=_rpc(
            "artifact_multipart_create",
            {"filename": "big.bin", "size_bytes": 12_000_000, "part_size_bytes": 5_500_000},
        ),
    )
    sc = created.json()["result"]["structuredContent"]
    assert sc["upload_id"] == "up-1" and len(sc["parts"]) == 3 and sc["part_size_bytes"] == 5_500_000
    token = sc["token"]

    captured: dict[str, Any] = {}

    def fake_complete(stored: str, upload_id: str, parts: list[dict[str, Any]]) -> dict[str, Any]:
        captured.update(stored=stored, upload_id=upload_id, parts=parts)
        return {"etag": "final"}

    monkeypatch.setattr("app.routers.mcp_public.s3_multipart_complete", fake_complete)
    done = client.post(
        "/Collab/MCP",
        json=_rpc(
            "artifact_multipart_complete",
            {
                "token": token,
                "upload_id": "up-1",
                "parts": [
                    {"part_number": 2, "etag": "e2"},
                    {"part_number": 1, "etag": "e1"},
                ],
                "size_bytes": 12_000_000,
                "sha256": "b" * 64,
            },
        ),
    )
    assert done.json()["result"]["structuredContent"]["ok"] is True
    assert captured["parts"] == [
        {"PartNumber": 1, "ETag": "e1"},
        {"PartNumber": 2, "ETag": "e2"},
    ]


def test_tools_list_uses_catalog(client: TestClient) -> None:
    response = client.post("/Sandbox/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 7})
    data = response.json()
    assert data["id"] == 7
    names = {item["name"] for item in data["result"]["tools"]}
    assert {"sandbox_list", "sandbox_run", "sandbox_fs_write"} <= names


def test_colab_advanced_tools_are_advertised(client: TestClient) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    client.portal.call(_enable_colab, DEFAULT_PROJECT_ID, "default-token")
    client.portal.call(_enable_colab, project_id, "project-a-token")

    response = client.post("/Collab/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 5})
    data = response.json()
    names = {item["name"] for item in data["result"]["tools"]}
    for name in (
        "colab_run_parallel",
        "colab_execute_script",
        "colab_download_file_to_dropzone",
        "colab_upload_file_from_url",
    ):
        assert name in names, name
    schema = next(item for item in data["result"]["tools"] if item["name"] == "colab_run_parallel")
    assert schema["inputSchema"]["type"] == "object"
    assert "properties" in schema["inputSchema"] and schema["inputSchema"]["properties"]
    assert "tasks" in schema["inputSchema"]["properties"]


def test_initialize_returns_server_info(client: TestClient) -> None:
    response = client.post("/Sandbox/MCP", json={"jsonrpc": "2.0", "method": "initialize", "id": 3})
    assert response.json()["result"]["capabilities"] == {"tools": {}}


def test_protocol_notifications_and_ping_are_not_gated(client: TestClient) -> None:
    # Colab is disabled by default; lifecycle traffic must still succeed.
    for path in ("/Collab/MCP", "/MCP"):
        note = client.post(
            path, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
        )
        assert note.status_code == 200, path
        assert "error" not in note.json(), path

        ping = client.post(path, json={"jsonrpc": "2.0", "method": "ping", "id": 9})
        assert ping.json() == {"jsonrpc": "2.0", "result": {}, "id": 9}, path


def test_disabled_integration_is_gated(client: TestClient) -> None:
    # Colab is disabled by default in the built-in catalog.
    response = client.post("/Collab/MCP", json=_rpc("colab_list_runtimes"))
    error = response.json()["error"]
    assert error["code"] == -32001
    assert error["data"]["integration"] == "colab_gpu"


def test_enabled_but_unconfigured_integration_is_gated(client: TestClient) -> None:
    client.portal.call(_enable, "github_mcp")
    response = client.post("/GitHub/MCP", json=_rpc("get_file_contents", {"path": "README.md"}))
    error = response.json()["error"]
    assert error["code"] == -32002
    assert error["data"]["integration"] == "github_mcp"


def test_invalid_jsonrpc_requests(client: TestClient) -> None:
    unknown = client.post("/Sandbox/MCP", json=_rpc("no_such_tool"))
    assert unknown.json()["error"]["code"] == -32601

    missing_arg = client.post("/Sandbox/MCP", json=_rpc("sandbox_run", {}))
    assert missing_arg.json()["error"]["code"] == -32602

    bad_version = client.post(
        "/Sandbox/MCP", json={"jsonrpc": "1.0", "method": "tools/list", "id": 1}
    )
    assert bad_version.json()["error"]["code"] == -32600

    bad_method = client.post(
        "/Sandbox/MCP", json={"jsonrpc": "2.0", "method": "resources/list", "id": 1}
    )
    assert bad_method.json()["error"]["code"] == -32601


def test_app_errors_become_jsonrpc_errors(client: TestClient) -> None:
    # Colab is disabled by default in the reset catalog, so the Colab-backed
    # sandbox tools surface a clear configuration error.
    response = client.post(
        "/Sandbox/MCP",
        json=_rpc("sandbox_run", {"sandbox_id": "does-not-exist", "command": "echo hi"}),
    )
    error = response.json()["error"]
    assert error["code"] == -32000
    assert error["data"]["code"] == "colab_not_configured"


def test_package_tool_through_public_endpoint(client: TestClient) -> None:
    response = client.post(
        "/Package/MCP",
        json=_rpc(
            "resolve_dependencies",
            {"target": {"os": "alpine", "arch": "x86_64"}, "packages": [{"name": "curl"}]},
        ),
    )
    data = response.json()
    assert data["result"]["structuredContent"]["manager"] == "apk"
    assert "content" in data["result"]


def test_colab_tool_through_public_endpoint(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})

    async def fake_call(_integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        return {"tool": tool_name, "arguments": arguments}

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)
    response = client.post(
        "/Collab/MCP", json=_rpc("colab_execute_code", {"code": "print(1)"})
    )
    assert response.json()["result"]["structuredContent"]["tool"] == "colab_execute_code"


@pytest.mark.parametrize(
    "tool_name",
    sorted(
        {
            "create_runtime",
            "list_runtimes",
            "get_runtime",
            "delete_runtime",
            "create_session",
            "list_sessions",
            "delete_session",
            "execute_code",
            "get_subscription",
            "list_runtime_specs",
            "colab_start_runtime",
            "colab_create_runtime",
            "colab_list_runtimes",
            "colab_get_runtime",
            "colab_check_gpu",
            "colab_list_runtime_specs",
            "colab_create_session",
            "colab_execute_code",
            "colab_get_execution",
            "colab_install_packages",
            "colab_upload_file",
            "colab_upload_file_from_agent_file",
            "colab_download_file",
            "colab_list_sessions",
            "colab_delete_session",
            "colab_stop_runtime",
            "colab_delete_runtime",
            "colab_get_subscription",
            "colab_run_parallel",
            "colab_execute_script",
            "colab_download_file_to_dropzone",
            "colab_upload_file_from_url",
        }
    ),
)
def test_every_colab_tool_is_dispatchable_on_default_and_prefixed_endpoints(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tool_name: str
) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    client.portal.call(_enable_colab, DEFAULT_PROJECT_ID, "default-token")
    client.portal.call(_enable_colab, project_id, "project-a-token")

    async def fake_call(_integration: Any, name: str, arguments: dict[str, Any]) -> Any:
        return {"tool": name, "arguments": arguments}

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)
    body = _rpc(tool_name, {"code": "print(1)"})
    for path in ("/Collab/MCP", f"/{project_id}/Collab/MCP"):
        response = client.post(path, json=body)
        assert response.status_code == 200, (path, response.text)
        assert "error" not in response.json(), (path, response.json())
        assert response.json()["result"]["structuredContent"]["tool"] == tool_name


def test_mcp_responses_are_not_cacheable(client: TestClient) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    for path in (
        "/Collab/MCP",
        f"/{project_id}/Collab/MCP",
        "/Drive/MCP",
        f"/{project_id}/Drive/MCP",
        f"/{project_id}/MCP",
    ):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert response.headers.get("cache-control") == "no-store"


def test_colab_tool_through_prefixed_endpoint_uses_project_scope(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    client.portal.call(_enable_colab, project_id, "project-a-token")

    assert client.portal.call(_integration_token, project_id) == "project-a-token"

    async def fake_call(integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        from app.security import decrypt_secret

        config = json.loads(decrypt_secret(integration.config_encrypted))
        return {
            "tool": tool_name,
            "arguments": arguments,
            "token": config.get("access_token"),
        }

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)
    response = client.post(
        f"/{project_id}/Collab/MCP",
        json=_rpc("colab_execute_code", {"code": "print(1)"}),
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["structuredContent"]["token"] == "project-a-token"


def test_prefixed_colab_endpoint_uses_project_active_google_account(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_id = client.portal.call(_create_project, "Project A", "project-a")
    client.portal.call(_enable_colab, DEFAULT_PROJECT_ID, "fallback-token")
    client.portal.call(_enable_colab, project_id, "fallback-token")
    client.portal.call(_connect_google, DEFAULT_PROJECT_ID, "default-token", "default-owner@example.test")
    client.portal.call(_connect_google, project_id, "project-token", "project-owner@example.test")

    async def fake_call(integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        from app.security import decrypt_secret

        config = json.loads(decrypt_secret(integration.config_encrypted))
        return {
            "tool": tool_name,
            "access_token": config.get("access_token"),
            "account": config.get("account"),
        }

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)
    body = _rpc("colab_get_subscription")

    default_result = client.post("/Collab/MCP", json=body).json()["result"]["structuredContent"]
    assert default_result["access_token"] == "default-token"
    assert default_result["account"] == "default-owner@example.test"

    project_result = client.post(
        f"/{project_id}/Collab/MCP", json=body
    ).json()["result"]["structuredContent"]
    assert project_result["access_token"] == "project-token"
    assert project_result["account"] == "project-owner@example.test"


def test_github_tool_through_public_endpoint(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(_enable, "github_mcp", {"access_token": "fake-token"})

    async def fake_call(_integration: Any, tool_name: str, arguments: dict[str, Any]) -> Any:
        return {"tool": tool_name, "arguments": arguments}

    monkeypatch.setattr("app.routers.mcp_public.call_github_mcp", fake_call)
    response = client.post(
        "/GitHub/MCP",
        json=_rpc("get_file_contents", {"owner": "o", "repo": "r", "path": "README.md"}),
    )
    assert response.json()["result"]["structuredContent"]["tool"] == "get_file_contents"


def test_universal_api_tool_through_public_endpoint(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(_enable, "universal_api", {"base_url": "https://example.invalid"})

    async def fake_call(_integration: Any, **kwargs: Any) -> Any:
        return {"ok": True, "method": kwargs.get("method")}

    monkeypatch.setattr("app.routers.universal_api.call_configured_api", fake_call)
    response = client.post(
        "/UniversalAPI/MCP", json=_rpc("api_call", {"method": "GET", "path": "/v1/items"})
    )
    assert response.json()["result"]["structuredContent"] == {"ok": True, "method": "GET"}


def test_universal_endpoint_reports_toggle_state(client: TestClient) -> None:
    response = client.get("/MCP")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["mode"] == "universal"
    by_key = {item["integration"]: item for item in data["integrations"]}
    assert by_key["codesandbox_compute"]["enabled"] is True
    assert by_key["colab_gpu"]["enabled"] is False
    assert by_key["github_mcp"]["dedicated_path"] == "/GitHub/MCP"
    assert by_key["google_drive"]["dedicated_path"] == "/Drive/MCP"
    assert by_key["google_drive"]["enabled"] is False

    alias = client.get("/UniversalMCP")
    assert alias.status_code == 200
    assert alias.json()["mode"] == "universal"


def test_universal_tools_list_follows_toggles(client: TestClient) -> None:
    before = {
        item["name"] for item in client.post("/MCP", json=_rpc(method="tools/list")).json()["result"]["tools"]
    }
    assert "colab_check_gpu" not in before

    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})
    after = {
        item["name"] for item in client.post("/MCP", json=_rpc(method="tools/list")).json()["result"]["tools"]
    }
    assert "colab_check_gpu" in after
    assert any(
        item["integration"] == "colab_gpu"
        for item in client.post("/MCP", json=_rpc(method="tools/list")).json()["result"]["tools"]
    )


def test_universal_call_routes_to_toggled_integration(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    disabled = client.post("/MCP", json=_rpc("colab_check_gpu"))
    assert disabled.json()["error"]["code"] == -32001

    client.portal.call(_enable, "colab_gpu", {"access_token": "fake-token"})

    async def fake_call(_integration: Any, tool_name: str, _arguments: dict[str, Any] | None = None, **_kwargs: Any) -> Any:
        return {"tool": tool_name, "via": "universal"}

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)
    allowed = client.post("/MCP", json=_rpc("colab_check_gpu"))
    assert allowed.json()["result"]["structuredContent"] == {
        "tool": "colab_check_gpu",
        "via": "universal",
    }

    alias = client.post("/UniversalMCP", json=_rpc("sandbox_list"))
    assert "sandboxes" in alias.json()["result"]["structuredContent"]


def test_universal_unknown_tool(client: TestClient) -> None:
    response = client.post("/MCP", json=_rpc("definitely_not_a_tool"))
    assert response.json()["error"]["code"] == -32601
