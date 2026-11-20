"""Regression tests for scope fail-closed behavior and gateway SSRF hardening."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.database import AsyncSessionLocal
from app.models import Integration
from app.security import encrypt_secret, normalize_scopes, principal_has_scope
from app.services.api_keys import create_api_key
from app.services.integrations import mask_config, redact_url
from app.services.mcp_gateway import IntegrationNotReady, call_configured_api


def test_agent_guide_never_embeds_static_control_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "app.config.settings.control_api_token", "super-secret-static-token"
    )
    response = client.get("/agent-guide")
    assert response.status_code == 200
    assert "super-secret-static-token" not in response.text


def test_scope_normalization_fails_closed() -> None:
    assert normalize_scopes(["bogus"]) == []
    assert normalize_scopes(["sandbox", "bogus"]) == ["sandbox"]
    assert principal_has_scope({"scopes": "sandbox"}, "sandbox") is False
    assert principal_has_scope({"scopes": ["sandbox"]}, "sandbox") is True


def test_scoped_key_returns_stable_insufficient_scope_error(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")

    async def make_key() -> str:
        async with AsyncSessionLocal() as db:
            _, raw = await create_api_key(
                db, name="files-only", expires_in="7d", scopes=["files"]
            )
            return raw

    raw = client.portal.call(make_key)
    response = client.get(
        "/api/v1/sandboxes", headers={"Authorization": f"Bearer {raw}"}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "insufficient_scope"
    assert response.json()["error"]["details"] == {"required_scope": "sandbox"}


def _integration(config: dict) -> Integration:
    return Integration(
        key="universal_api",
        name="Universal API Bridge",
        type="http",
        enabled=1,
        status="active",
        config_encrypted=encrypt_secret(json.dumps(config)),
    )


def test_custom_absolute_path_is_rejected(client: TestClient) -> None:
    blocked = _integration(
        {"base_url": "https://api.example.com", "endpoints": {"list": {"path": "/items"}}}
    )
    with pytest.raises(IntegrationNotReady) as exc:
        client.portal.call(
            lambda: call_configured_api(
                blocked,
                path="http://169.254.169.254/latest/meta-data/",
                allow_server_path=True,
            )
        )
    assert exc.value.code == "invalid_upstream_path"

    private = _integration({"base_url": "http://169.254.169.254"})
    with pytest.raises(IntegrationNotReady) as exc:
        client.portal.call(
            lambda: call_configured_api(private, path="/", allow_server_path=True)
        )
    assert exc.value.code == "unsafe_upstream_url"


def test_private_dns_answer_is_rejected(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.services.mcp_gateway.socket.getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("169.254.169.254", 80))],
    )
    integration = _integration({"base_url": "https://api.example.com"})
    with pytest.raises(IntegrationNotReady) as exc:
        client.portal.call(
            lambda: call_configured_api(integration, path="/", allow_server_path=True)
        )
    assert exc.value.code == "unsafe_upstream_url"


def test_loopback_is_blocked_in_production(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.config.settings.environment", "production")
    integration = _integration({"base_url": "http://127.0.0.1:8000"})
    with pytest.raises(IntegrationNotReady) as exc:
        client.portal.call(
            lambda: call_configured_api(integration, path="/", allow_server_path=True)
        )
    assert exc.value.code == "unsafe_upstream_url"


def test_named_endpoint_ignores_caller_url_and_header_overrides(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200
        url = "https://api.example.com/items"
        headers = {"content-type": "application/json"}
        text = "{}"

        def json(self) -> dict:
            return {"ok": True}

    class FakeClient:
        def __init__(self, **kwargs: object) -> None:
            captured["client_kwargs"] = kwargs

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

        async def request(self, method: str, url: str, **kwargs: object) -> FakeResponse:
            captured["method"] = method
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            return FakeResponse()

    monkeypatch.setattr("app.services.mcp_gateway.httpx.AsyncClient", FakeClient)

    integration = _integration(
        {
            "base_url": "https://api.example.com",
            "access_token": "server-secret",
            "endpoints": {"list": {"method": "GET", "path": "/items"}},
        }
    )
    result = client.portal.call(
        lambda: call_configured_api(
            integration,
            endpoint_name="list",
            method="POST",
            path="http://169.254.169.254/latest/meta-data/",
            headers={"Authorization": "Bearer attacker"},
        )
    )
    assert result["ok"] is True
    assert captured["url"] == "https://api.example.com/items"
    assert captured["method"] == "GET"
    assert captured["headers"]["Authorization"] == "Bearer server-secret"
    assert captured["client_kwargs"]["follow_redirects"] is False


def test_config_masking_covers_common_secret_headers() -> None:
    masked = mask_config(
        {
            "headers": {"Authorization": "Bearer secret", "X-Request-Id": "ok"},
            "proxies": [{"api_key": "secret"}],
            "note": "plain value",
        }
    )
    assert masked["headers"]["Authorization"] == "***configured***"
    assert masked["headers"]["X-Request-Id"] == "ok"
    assert masked["proxies"][0]["api_key"] == "***configured***"
    assert masked["note"] == "plain value"
    assert "token=secret" not in mask_config(
        {"base_url": "https://api.example.com/v1?token=secret&page=2"}
    )["base_url"]


def test_url_redaction_preserves_non_secret_query_values() -> None:
    redacted = redact_url("https://api.example.com/v1?api_key=secret&page=2")
    assert "secret" not in redacted
    assert "page=2" in redacted
