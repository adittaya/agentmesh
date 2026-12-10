"""Tests for the complete Colab tool dispatcher (canonical tools + file transfer)."""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.database import AsyncSessionLocal
from app.models import Integration
from app.security import encrypt_secret
from app.services.accounts import set_tool_permission
from app.services.colab import (
    ADVANCED_TOOLS,
    CANONICAL_TOOLS,
    LEGACY_TOOLS,
    SUPPORTED_TOOLS,
    call_colab_tool,
)
from app.services.integrations import (
    ensure_builtin_integrations,
    get_integration,
    set_integration_enabled,
    update_integration_config,
)
from app.services.mcp_gateway import _decode_mcp_response, load_config


def _integration() -> Integration:
    return Integration(
        key="colab_gpu",
        name="Google Colab GPU MCP",
        type="compute",
        endpoint="https://colaboratory.googleapis.com/mcp",
        enabled=1,
        config_encrypted=encrypt_secret(json.dumps({"access_token": "fake-token"})),
        permissions_json=json.dumps({"tools": []}),
    )


def _rpc(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
    }


@pytest.mark.parametrize(
    ("tool", "canonical", "arguments"),
    [
        ("colab_start_runtime", "create_runtime", {"runtime": {"runtimeSpec": {}}}),
        ("colab_create_runtime", "create_runtime", {}),
        ("colab_list_runtimes", "list_runtimes", {}),
        ("colab_get_runtime", "get_runtime", {"name": "runtimes/r-1"}),
        ("colab_check_gpu", "list_runtime_specs", {}),
        ("colab_list_runtime_specs", "list_runtime_specs", {}),
        ("colab_create_session", "create_session", {"parent": "runtimes/r-1", "sessionId": "bad"}),
        ("colab_execute_code", "execute_code", {"session": "runtimes/r-1/sessions/s-1"}),
        ("colab_get_execution", "execute_code", {"executionId": "e-1"}),
        ("colab_list_sessions", "list_sessions", {"parent": "runtimes/r-1"}),
        ("colab_delete_session", "delete_session", {"name": "runtimes/r-1/sessions/s-1"}),
        ("colab_stop_runtime", "delete_runtime", {"name": "runtimes/r-1"}),
        ("colab_delete_runtime", "delete_runtime", {"name": "runtimes/r-1"}),
        ("colab_get_subscription", "get_subscription", {}),
    ],
)
async def test_legacy_aliases_reach_current_mcp_tools(
    monkeypatch: pytest.MonkeyPatch, tool: str, canonical: str, arguments: dict[str, Any]
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None, **_: Any) -> dict[str, Any]:
        calls.append((name, dict(args or {})))
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_mcp_http", fake_call)
    result = await call_colab_tool(_integration(), tool, arguments)
    assert result == {"ok": True}
    assert calls[0][0] == canonical
    if canonical == "create_session":
        assert "sessionId" not in calls[0][1]


async def test_unknown_tool_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(Exception, match="Unknown Colab tool"):
        await call_colab_tool(_integration(), "colab_not_a_tool", {})


async def test_all_documented_tools_are_dispatchable() -> None:
    assert set(CANONICAL_TOOLS).issubset(SUPPORTED_TOOLS)
    assert set(LEGACY_TOOLS).issubset(SUPPORTED_TOOLS)
    assert "colab_upload_file" in SUPPORTED_TOOLS
    assert "colab_download_file" in SUPPORTED_TOOLS
    assert set(ADVANCED_TOOLS).issubset(SUPPORTED_TOOLS)


class _FakeResponse:
    def __init__(self, status_code: int, content: bytes) -> None:
        self.status_code = status_code
        self.content = content
        self.text = content.decode("utf-8", errors="replace")


class _FakeClient:
    calls: list[tuple[str, str, dict[str, Any] | None, dict[str, str] | None]] = []

    def __init__(self, **_: Any) -> None:
        return None

    async def __aenter__(self) -> "_FakeClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def put(
        self, url: str, *, headers: dict[str, str], json: dict[str, Any]
    ) -> _FakeResponse:
        self.calls.append(("PUT", url, json, headers))
        return _FakeResponse(201, b"{}")

    async def get(
        self, url: str, *, headers: dict[str, str]
    ) -> _FakeResponse:
        self.calls.append(("GET", url, None, headers))
        return _FakeResponse(200, b"uploaded bytes\n")


async def test_upload_and_download_transfer_real_file_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeClient.calls = []

    async def fake_connection(_integration: Any, _arguments: dict[str, Any]) -> tuple[str, str]:
        return "https://abc123.colab.dev", "proxy-token-value"

    monkeypatch.setattr("app.services.colab._runtime_connection", fake_connection)
    monkeypatch.setattr("app.services.colab.httpx.AsyncClient", _FakeClient)

    uploaded = await call_colab_tool(
        _integration(),
        "colab_upload_file",
        {"runtime": "runtimes/r-1", "path": "content/data.txt", "content": "uploaded bytes\n"},
    )
    assert uploaded["ok"] is True
    assert uploaded["status_code"] == 201

    downloaded = await call_colab_tool(
        _integration(),
        "colab_download_file",
        {"runtime": "runtimes/r-1", "path": "data.txt", "encoding": "base64"},
    )
    assert downloaded["content"] == base64.b64encode(b"uploaded bytes\n").decode("ascii")
    assert downloaded["bytes"] == len(b"uploaded bytes\n")

    assert _FakeClient.calls[0][0] == "PUT"
    assert _FakeClient.calls[0][1] == "https://abc123.colab.dev/api/contents/content/data.txt"
    assert _FakeClient.calls[0][2] == {
        "type": "file",
        "format": "text",
        "content": "uploaded bytes\n",
    }
    assert _FakeClient.calls[1][0] == "GET"
    assert _FakeClient.calls[1][1] == "https://abc123.colab.dev/files/content/data.txt"
    assert all(call[3] == {"X-Colab-Runtime-Proxy-Token": "proxy-token-value"} for call in _FakeClient.calls)
    assert "proxy-token-value" not in json.dumps(uploaded)
    assert "proxy-token-value" not in json.dumps(downloaded)


async def test_upload_rejects_traversal_path(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_connection(_integration: Any, _arguments: dict[str, Any]) -> tuple[str, str]:
        raise AssertionError("Connection info must not be fetched for an unsafe path")

    monkeypatch.setattr("app.services.colab._runtime_connection", fake_connection)
    with pytest.raises(Exception, match="safe runtime file path"):
        await call_colab_tool(
            _integration(),
            "colab_upload_file",
            {"runtime": "runtimes/r-1", "path": "../secrets.txt", "content": "x"},
        )


async def test_install_packages_uses_execute_code(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_call(_integration: Any, name: str, args: dict[str, Any] | None, **_: Any) -> dict[str, Any]:
        calls.append((name, dict(args or {})))
        return {"ok": True}

    monkeypatch.setattr("app.services.colab.call_mcp_http", fake_call)
    await call_colab_tool(
        _integration(),
        "colab_install_packages",
        {"session": "runtimes/r-1/sessions/s-1", "packages": "numpy pandas"},
    )
    assert calls[0][0] == "execute_code"
    assert "pip" in calls[0][1]["code"]
    assert "numpy" in calls[0][1]["code"]


def test_server_sent_events_response_is_decoded() -> None:
    class _Response:
        headers = {"content-type": "text/event-stream"}
        text = (
            "data: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"status\":\"pending\"}}\n\n"
            "data: {\"jsonrpc\":\"2.0\",\"id\":1,\"result\":{\"status\":\"ok\"}}\n\n"
            "data: [DONE]\n\n"
        )

    assert _decode_mcp_response(_Response())["result"] == {"status": "ok"}  # type: ignore[arg-type]


async def test_builtin_tools_are_synced_without_losing_custom_tools() -> None:
    async with AsyncSessionLocal() as db:
        await ensure_builtin_integrations(db)
        record = await get_integration(db, "colab_gpu")
        assert record is not None
        tools = json.loads(record.permissions_json or "{}")["tools"]
        names = {tool["name"] for tool in tools}
        assert "colab_get_subscription" in names
        assert "colab_upload_file" in names

        await update_integration_config(db, "colab_gpu", {"note": "keep-me"})
        await ensure_builtin_integrations(db)

    async with AsyncSessionLocal() as db:
        record = await get_integration(db, "colab_gpu")
        assert record is not None
        assert load_config(record).get("note") == "keep-me"


async def test_native_colab_names_take_same_permission_gate(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async with AsyncSessionLocal() as db:
        await set_integration_enabled(db, "colab_gpu", True)
        await update_integration_config(db, "colab_gpu", {"access_token": "fake-token"})
        await set_tool_permission(db, "colab_gpu", "colab_execute_code", False)

    async def fake_call(_integration: Any, name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"tool": name}

    monkeypatch.setattr("app.routers.mcp_public.call_colab_tool", fake_call)

    blocked = client.post("/Collab/MCP", json=_rpc("execute_code", {"code": "print(1)"}))
    assert blocked.json()["error"]["code"] == -32003

    async with AsyncSessionLocal() as db:
        await set_tool_permission(db, "colab_gpu", "colab_execute_code", True)

    allowed = client.post("/Collab/MCP", json=_rpc("execute_code", {"code": "print(1)"}))
    assert allowed.json()["result"]["structuredContent"] == {"tool": "execute_code"}

    legacy = client.post("/Collab/MCP", json=_rpc("colab_execute_code", {"code": "print(1)"}))
    assert legacy.json()["result"]["structuredContent"] == {"tool": "colab_execute_code"}
