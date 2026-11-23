"""Regression tests for the GitHub MCP upstream request contract."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.models import Integration
from app.security import encrypt_secret
from app.services.github_mcp import GITHUB_MCP_ENDPOINT, call_github_mcp


def _integration(config: dict[str, Any]) -> Integration:
    return Integration(
        key="github_mcp",
        name="GitHub MCP",
        type="mcp",
        enabled=1,
        status="active",
        config_encrypted=encrypt_secret(json.dumps(config)),
    )


def test_github_mcp_sends_json_and_sse_accept_header(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/json"}
        text = "{}"

        def json(self) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": "agentmesh-github_mcp",
                "result": {"content": [{"type": "text", "text": "ok"}]},
            }

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured["client_kwargs"] = kwargs

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def post(self, url: str, **kwargs: object) -> FakeResponse:
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            captured["payload"] = kwargs.get("json")
            return FakeResponse()

    async def _safe_url(url: str) -> str:
        return url

    monkeypatch.setattr("app.services.mcp_gateway.assert_safe_upstream_url", _safe_url)
    monkeypatch.setattr("app.services.mcp_gateway.httpx.AsyncClient", FakeClient)

    integration = _integration({"access_token": "server-side-token"})
    result = client.portal.call(lambda: call_github_mcp(integration, "get_me"))

    assert result["ok"] is True
    assert result["endpoint"] == GITHUB_MCP_ENDPOINT
    assert captured["url"] == GITHUB_MCP_ENDPOINT
    headers = captured["headers"]
    assert "application/json" in headers["Accept"]
    assert "text/event-stream" in headers["Accept"]
    assert headers["X-MCP-Toolsets"] == "all"
    assert headers["Authorization"] == "Bearer server-side-token"
    assert captured["payload"]["params"]["name"] == "get_me"


def test_github_mcp_decodes_sse_responses(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/event-stream"}
        text = (
            'data: {"jsonrpc":"2.0","id":"agentmesh-github_mcp",'
            '"result":{"content":[{"type":"text","text":"octocat"}]}}\n\n'
        )

        def json(self) -> dict[str, Any]:
            raise AssertionError("SSE responses must not be parsed as JSON")

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def post(self, url: str, **kwargs: object) -> FakeResponse:
            return FakeResponse()

    async def _safe_url(url: str) -> str:
        return url

    monkeypatch.setattr("app.services.mcp_gateway.assert_safe_upstream_url", _safe_url)
    monkeypatch.setattr("app.services.mcp_gateway.httpx.AsyncClient", FakeClient)

    integration = _integration({"access_token": "server-side-token"})
    result = client.portal.call(lambda: call_github_mcp(integration, "get_me"))
    assert result["ok"] is True
    assert "octocat" in result["result"]["content"][0]["text"]
