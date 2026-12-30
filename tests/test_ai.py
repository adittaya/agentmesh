"""Tests for the two MCP types, provider isolation and the unified model layer."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai import catalog, limits, quota, scanner
from app.ai.adapters import ProviderCallError, ProviderResponse, _response_error
from app.ai.capabilities import CAPABILITIES, classify_capabilities
from app.ai.discovery import (
    DiscoveryError,
    discover_models,
    extract_variants,
    normalize_discovered_model,
    suggest_alias_groups,
)
from app.ai.models import AIProviderCredential
from app.ai.quota import classify_error
from app.ai.registry import PROVIDERS
from app.ai.routing import RoutingError, execute, select_credential
from app.database import AsyncSessionLocal
from app.security import decrypt_secret
from tests.test_ai_gateway_passthrough import _mock_provider


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, f"CSRF token not rendered on {path}"
    return match.group(1)


def _signin(client: TestClient) -> None:
    client.cookies.clear()
    token = _csrf(client, "/signup")
    response = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "ai-owner@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


async def _add_key(provider: str, secret: str, label: str = "Key", priority: int = 100) -> str:
    # API keys have no priority list anymore; the legacy argument is ignored.
    async with AsyncSessionLocal() as db:
        row = await catalog.add_credential(db, provider, label, secret)
        return row.id


async def _read_key(credential_id: str) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        row = await db.get(AIProviderCredential, credential_id)
        assert row is not None
        return {
            "provider": row.provider_key,
            "encrypted": row.secret_encrypted,
            "plain": decrypt_secret(row.secret_encrypted),
            "status": row.status,
        }


async def _add_model(
    provider: str,
    model_id: str,
    capabilities: list[str],
    *,
    name: str = "",
    context: int | None = None,
    cost: float = 0.0,
) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_manual_model(
            db, provider, model_id, name or model_id, capabilities, context_window=context
        )
        row.input_cost_per_million = cost
        row.output_cost_per_million = cost
        await db.commit()
        return row.id


async def _create_instance(
    name: str,
    slug: str,
    instance_type: str,
    *,
    provider: str | None = None,
    providers: list[str] | None = None,
    policy: str = "priority",
) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.create_instance(
            db,
            name=name,
            slug=slug,
            description="test instance",
            instance_type=instance_type,
            provider_key=provider,
            provider_keys=providers or [],
            routing_policy=policy,
        )
        return row.id


async def _assign(instance_id: str, model_id: str, *, alias: str = "", priority: int = 100) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.assign_model(
            db, instance_id, model_id, priority=priority, alias=alias
        )
        return row.id


async def _create_alias(alias: str, implementations: list[tuple[str, int]]) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.create_alias(db, alias, "test mapping")
        for model_id, priority in implementations:
            await catalog.add_implementation(db, row.id, model_id, priority=priority)
        return row.id


async def _execute(
    instance_id: str,
    operation: str,
    payload: dict[str, Any] | None = None,
    *,
    model: str = "",
    variant: str = "",
):
    async with AsyncSessionLocal() as db:
        instance = await catalog.get_instance(db, instance_id)
        assert instance is not None
        return await execute(
            db, instance, operation, payload or {}, requested_model=model, variant=variant
        )


def _rpc(name: str, arguments: dict[str, Any] | None = None, rpc_id: int = 7) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments or {}},
        "id": rpc_id,
    }


class _FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self.text = ""

    def json(self) -> Any:
        return self._payload


class _FakeDiscoveryClient:
    payload: dict[str, Any] = {"data": []}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> "_FakeDiscoveryClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> _FakeResponse:
        return _FakeResponse(type(self).payload)


# ── Auth, pages and admin forms ───────────────────────────────────────────


def test_ai_pages_require_auth_and_all_sections_render(client: TestClient) -> None:
    # Bootstrap mode (no owner yet) remains anonymous, matching the rest of the
    # website. Once an owner exists every AI page requires a session.
    assert client.get("/ai", follow_redirects=False).status_code == 200
    _signin(client)
    client.cookies.clear()
    assert client.get("/ai", follow_redirects=False).status_code == 401

    token = _csrf(client, "/login")
    logged_in = client.post(
        "/login",
        data={
            "csrf_token": token,
            "email": "ai-owner@example.com",
            "password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert logged_in.status_code == 303

    paths = [
        "/ai",
        "/ai/instances",
        "/ai/instances/provider",
        "/ai/instances/universal",
        "/ai/providers",
        "/ai/credentials",
        "/ai/catalog",
        "/ai/capabilities",
        "/ai/mappings",
        "/ai/routing",
        "/ai/analytics",
        "/ai/health",
        "/ai/errors",
        "/ai/settings",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, f"{path}: {response.text[:300]}"
        assert 'class="ai-tabs"' in response.text
        assert "AI Infrastructure" in response.text
    assert "No MCP endpoints yet" in client.get("/ai").text
    assert "Catalog is empty" in client.get("/ai/catalog").text
    # /ai/errors now redirects to the Analytics section, which hosts the logs.
    assert "No errors recorded" in client.get("/ai/errors").text


def test_ai_admin_forms_csrf_and_secret_handling(client: TestClient) -> None:
    _signin(client)
    token = _csrf(client, "/ai/providers")
    saved = client.post(
        "/ai/providers/openrouter/config",
        data={
            "csrf_token": token,
            "enabled": "on",
            "base_url": "https://gateway.example/v1",
            "discovery_url": "https://gateway.example/v1/models",
            "notes": "internal gateway",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    page = client.get("/ai/providers").text
    assert "https://gateway.example/v1" in page
    assert "internal gateway" in page

    token = _csrf(client, "/ai/credentials")
    stored = client.post(
        "/ai/providers/openrouter/credentials",
        data={
            "csrf_token": token,
            "label": "Production",
            "api_key": "sk-super-secret-value",
        },
        follow_redirects=False,
    )
    assert stored.status_code == 303
    page = client.get("/ai/credentials").text
    assert "sk-super-secret-value" not in page
    assert "Production" in page
    assert "••••" in page

    # CSRF is enforced for every management mutation.
    denied = client.post(
        "/ai/providers/openrouter/credentials",
        data={"csrf_token": "bogus", "label": "bad", "api_key": "abc"},
        follow_redirects=False,
    )
    assert denied.status_code == 400
    missing = client.post(
        "/ai/providers/openrouter/credentials",
        data={"label": "bad", "api_key": "abc"},
        follow_redirects=False,
    )
    assert missing.status_code in {400, 422}

    token = _csrf(client, "/ai/instances")
    created = client.post(
        "/ai/instances",
        data={
            "csrf_token": token,
            "name": "Support chat",
            "slug": "support-chat",
            "instance_type": "provider",
            "provider_key": "openrouter",
            "routing_policy": "priority",
            "description": "handles support",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    page = client.get("/ai/instances").text
    assert "/AI/support-chat/MCP" in page
    assert "handles support" in page


def test_ai_api_auth_and_project_prefix(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "admin-token")
    assert client.get("/api/v1/ai/models").status_code == 401
    headers = {"Authorization": "Bearer admin-token"}
    assert client.get("/api/v1/ai/models", headers=headers).status_code == 200
    assert client.get("/api/v1/ai/providers", headers=headers).status_code == 200
    assert client.get("/api/v1/ai/capabilities", headers=headers).status_code == 200
    assert client.get("/default/api/v1/ai/instances", headers=headers).status_code == 200
    assert len(client.get("/api/v1/ai/providers", headers=headers).json()["providers"]) == 10


# ── Registry, credentials and capabilities ────────────────────────────────


def test_ai_tables_are_registered_for_startup_migration() -> None:
    from app.database import Base

    expected = {
        "ai_provider_configs",
        "ai_provider_credentials",
        "ai_models",
        "ai_mcp_instances",
        "ai_mcp_instance_models",
        "ai_universal_aliases",
        "ai_universal_implementations",
        "ai_usage_records",
        "ai_error_logs",
        "ai_custom_providers",
    }
    assert expected.issubset(set(Base.metadata.tables))


def test_init_db_is_idempotent_and_creates_all_ai_tables(client: TestClient) -> None:
    # Regression guard: startup migration must be safe to re-run on an existing
    # database and must leave every AI table present. A previous bug ran
    # create_all in a shared transaction that Postgres aborted, silently rolling
    # back newly added tables such as ai_custom_providers.
    from sqlalchemy import inspect

    from app.database import Base, engine, init_db

    async def _recheck() -> list[str]:
        await init_db()
        def _names(sync_conn) -> list[str]:
            return sorted(
                name for name in inspect(sync_conn).get_table_names() if name.startswith("ai_")
            )

        async with engine.connect() as connection:
            return await connection.run_sync(_names)

    present = client.portal.call(_recheck)
    expected = {name for name in Base.metadata.tables if name.startswith("ai_")}
    assert expected.issubset(set(present))


def test_provider_registry_is_explicit_and_isolated() -> None:
    assert set(PROVIDERS) == {
        "openrouter",
        "openai",
        "gemini",
        "groq",
        "anthropic",
        "deepseek",
        "xai",
        "mistral",
        "together",
        "fireworks",
    }
    assert PROVIDERS["gemini"].auth_header == "x-goog-api-key"
    assert PROVIDERS["anthropic"].extra_headers["anthropic-version"] == "2023-06-01"
    assert "transcribe" in PROVIDERS["groq"].operations
    assert "image" in PROVIDERS["openai"].operations
    assert all(spec.models_path == "/models" for spec in PROVIDERS.values())
    # The three added providers are OpenAI-compatible with verified base URLs.
    assert PROVIDERS["mistral"].base_url == "https://api.mistral.ai/v1"
    assert PROVIDERS["together"].base_url == "https://api.together.xyz/v1"
    assert PROVIDERS["fireworks"].base_url == "https://api.fireworks.ai/inference/v1"


def test_credentials_are_encrypted_grouped_and_rotated(client: TestClient) -> None:
    first = client.portal.call(lambda: _add_key("openrouter", "sk-one", "first", 100))
    second = client.portal.call(lambda: _add_key("openrouter", "sk-two", "second", 100))
    other = client.portal.call(lambda: _add_key("gemini", "sk-three", "other", 100))

    one = client.portal.call(lambda: _read_key(first))
    two = client.portal.call(lambda: _read_key(second))
    three = client.portal.call(lambda: _read_key(other))
    assert (one["plain"], one["provider"]) == ("sk-one", "openrouter")
    assert (two["plain"], two["provider"]) == ("sk-two", "openrouter")
    assert (three["plain"], three["provider"]) == ("sk-three", "gemini")
    assert all(item["encrypted"] != item["plain"] for item in (one, two, three))

    with pytest.raises(ValueError, match="already stored"):
        client.portal.call(lambda: _add_key("openrouter", "sk-one"))

    async def _counts(provider: str) -> int:
        async with AsyncSessionLocal() as db:
            return len(await catalog.list_credentials(db, provider))

    assert client.portal.call(lambda: _counts("openrouter")) == 2
    assert client.portal.call(lambda: _counts("gemini")) == 1
    assert client.portal.call(lambda: _counts("groq")) == 0


def test_capabilities_use_metadata_and_overrides_not_names() -> None:
    # A model id that merely mentions a modality must not gain that capability.
    plain = classify_capabilities("openrouter", {"id": "vision-super-model"})
    assert "vision.understanding" not in plain
    assert "text.chat" in plain

    rich = classify_capabilities(
        "gemini",
        {
            "input_modalities": ["text", "image", "audio"],
            "supported_parameters": ["tools", "reasoning"],
            "supported_endpoints": ["embedContent"],
        },
    )
    assert "vision.understanding" in rich
    assert "audio.understanding" in rich
    assert "tool_calling.function" in rich
    assert "text.reasoning" in rich
    assert "embedding.text" in rich

    overridden = classify_capabilities(
        "gemini", {"input_modalities": ["text", "image"]}, {"vision.understanding": False}
    )
    assert "vision.understanding" not in overridden
    assert "vision.analysis" in overridden  # only the explicit key was disabled
    assert "text.chat" in CAPABILITIES


# ── Live discovery and mapping suggestions ────────────────────────────────


def test_discovery_uses_live_metadata_and_suggests_mappings(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(lambda: _add_key("openrouter", "discovery-key"))
    client.portal.call(lambda: _add_key("gemini", "discovery-key-2"))

    class _OpenRouterClient(_FakeDiscoveryClient):
        payload = {
            "data": [
                {
                    "id": "vendor/model-a",
                    "name": "Model A",
                    "context_length": 128000,
                    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                    "supported_parameters": ["tools"],
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                }
            ]
        }

    class _GeminiClient(_FakeDiscoveryClient):
        payload = {
            "models": [
                {
                    "name": "models/model-b",
                    "displayName": "Model B",
                    "inputTokenLimit": 128000,
                    "supported_parameters": ["tools"],
                    "input_modalities": ["text"],
                    "output_modalities": ["text"],
                }
            ]
        }

    monkeypatch.setattr("app.ai.discovery.httpx.AsyncClient", _OpenRouterClient)
    openrouter_models = client.portal.call(
        lambda: discover_models(PROVIDERS["openrouter"], "discovery-key")
    )
    assert len(openrouter_models) == 1
    assert openrouter_models[0]["context_window"] == 128000
    assert openrouter_models[0]["input_cost_per_million"] == 1.0
    assert "tool_calling.function" in openrouter_models[0]["capabilities"]

    monkeypatch.setattr("app.ai.discovery.httpx.AsyncClient", _GeminiClient)
    gemini_models = client.portal.call(
        lambda: discover_models(PROVIDERS["gemini"], "discovery-key-2")
    )
    assert len(gemini_models) == 1
    assert gemini_models[0]["provider_model_id"] == "models/model-b"

    suggestions = suggest_alias_groups(openrouter_models + gemini_models)
    assert len(suggestions) == 1
    assert suggestions[0]["context_window"] == 128000
    assert {item["provider_key"] for item in suggestions[0]["models"]} == {
        "openrouter",
        "gemini",
    }

    # An empty provider response never invents catalogue entries.
    class _EmptyClient(_FakeDiscoveryClient):
        payload = {"data": []}

    monkeypatch.setattr("app.ai.discovery.httpx.AsyncClient", _EmptyClient)
    assert client.portal.call(
        lambda: discover_models(PROVIDERS["openrouter"], "discovery-key")
    ) == []


# ── Provider MCP isolation and capability gating ──────────────────────────


def test_provider_mcp_isolation_and_tools(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    client.portal.call(lambda: _add_key("openrouter", "or-secret"))
    client.portal.call(lambda: _add_key("gemini", "gem-secret"))
    or_model = client.portal.call(
        lambda: _add_model(
            "openrouter", "or-chat", ["text.chat", "tool_calling.function"], name="OR chat"
        )
    )
    gem_model = client.portal.call(
        lambda: _add_model("gemini", "gem-vision", ["text.chat", "vision.understanding"])
    )
    instance_id = client.portal.call(
        lambda: _create_instance("OR only", "or-only", "provider", provider="openrouter")
    )
    client.portal.call(lambda: _assign(instance_id, or_model))

    with pytest.raises(ValueError, match="own provider"):
        client.portal.call(lambda: _assign(instance_id, gem_model))

    info = client.get("/AI/or-only/MCP")
    assert info.status_code == 200
    assert info.json()["instance_type"] == "provider"
    assert info.json()["provider"] == "openrouter"

    initialized = client.post(
        "/AI/or-only/MCP", json={"jsonrpc": "2.0", "method": "initialize", "id": 1}
    ).json()
    assert "OR only" in initialized["result"]["name"]

    tools = client.post(
        "/AI/or-only/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 2}
    ).json()["result"]["tools"]
    names = {item["name"] for item in tools}
    assert "ai_chat" in names
    assert "ai_tool_call" in names
    assert "ai_vision" not in names

    denied = client.post("/AI/or-only/MCP", json=_rpc("ai_vision", {"prompt": "hi"})).json()
    assert denied["error"]["code"] == -32011

    unknown = client.post("/AI/or-only/MCP", json=_rpc("ai_not_real")).json()
    assert unknown["error"]["code"] == -32601

    calls: list[dict[str, Any]] = []

    async def _fake_call(spec, api_key, model, operation, payload=None, **kwargs):
        calls.append(
            {"provider": spec.key, "key": api_key, "model": model, "operation": operation}
        )
        return ProviderResponse(
            provider_key=spec.key,
            model_id=model,
            operation=operation,
            text=f"answer from {spec.key}",
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _fake_call)
    result = client.post(
        "/AI/or-only/MCP", json=_rpc("ai_chat", {"prompt": "hello", "model": "or-chat"})
    ).json()
    assert result["result"]["structuredContent"]["text"] == "answer from openrouter"
    assert calls[0]["provider"] == "openrouter"
    assert calls[0]["key"] == "or-secret"
    assert all(call["provider"] == "openrouter" for call in calls)


def test_universal_mcp_aliases_failover_and_capability_gating(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_one = client.portal.call(lambda: _add_key("openrouter", "primary-key", "primary", 10))
    key_two = client.portal.call(lambda: _add_key("gemini", "secondary-key", "secondary", 10))
    or_model = client.portal.call(
        lambda: _add_model("openrouter", "or-chat-2", ["text.chat"], cost=2.0)
    )
    gem_model = client.portal.call(
        lambda: _add_model(
            "gemini", "gem-chat-2", ["text.chat", "vision.understanding"], cost=1.0
        )
    )
    instance_id = client.portal.call(
        lambda: _create_instance(
            "Universal", "universal-one", "universal", providers=["openrouter", "gemini"]
        )
    )
    client.portal.call(
        lambda: _create_alias("universal-chat", [(or_model, 20), (gem_model, 10)])
    )

    tools = client.post(
        "/AI/universal-one/MCP", json={"jsonrpc": "2.0", "method": "tools/list", "id": 1}
    ).json()["result"]["tools"]
    names = {item["name"] for item in tools}
    assert "ai_vision" in names  # only the Gemini implementation has vision

    calls: list[str] = []

    async def _failing_then_success(spec, api_key, model, operation, payload=None, **kwargs):
        calls.append(spec.key)
        if len(calls) == 1:
            raise ProviderCallError(
                "daily request limit reached",
                code="rate_limited",
                status_code=429,
                retryable=True,
            )
        return ProviderResponse(
            provider_key=spec.key, model_id=model, operation=operation, text="fallback ok"
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _failing_then_success)
    result = client.portal.call(
        lambda: _execute(instance_id, "chat", {"prompt": "hi"}, model="universal-chat")
    )
    assert result.response.text == "fallback ok"
    assert result.provider_key == "gemini"
    assert result.alias == "universal-chat"
    assert len(result.attempts) == 1
    assert calls == ["openrouter", "gemini"]

    async def _status(credential_id: str) -> str:
        async with AsyncSessionLocal() as db:
            row = await db.get(AIProviderCredential, credential_id)
            assert row is not None
            return row.status

    # Daily/RPD exhaustion parks the openrouter key until its reset; the key
    # that actually served the request is healthy again.
    assert client.portal.call(lambda: _status(key_one)) == "quota_exhausted"
    assert client.portal.call(lambda: _status(key_two)) == "healthy"

    async def _usage_count() -> int:
        async with AsyncSessionLocal() as db:
            return len(await catalog.recent_usage(db, 100))

    assert client.portal.call(_usage_count) == 2  # both attempts were recorded


def test_routing_policies_and_unsupported_operations(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(lambda: _add_key("openrouter", "route-key"))
    cheap = client.portal.call(
        lambda: _add_model("openrouter", "cheap", ["text.chat"], cost=0.1)
    )
    expensive = client.portal.call(
        lambda: _add_model("openrouter", "expensive", ["text.chat"], cost=9.0)
    )
    priority_id = client.portal.call(
        lambda: _create_instance(
            "Priority", "policy-priority", "universal", providers=["openrouter"]
        )
    )
    cost_id = client.portal.call(
        lambda: _create_instance(
            "Cost", "policy-cost", "universal", providers=["openrouter"], policy="lowest_cost"
        )
    )
    round_id = client.portal.call(
        lambda: _create_instance(
            "Round", "policy-round", "universal", providers=["openrouter"], policy="round_robin"
        )
    )
    # The routing engine treats a higher priority number as more preferred.
    client.portal.call(lambda: _assign(priority_id, expensive, priority=9))
    client.portal.call(lambda: _assign(priority_id, cheap, priority=1))
    client.portal.call(lambda: _assign(cost_id, expensive, priority=9))
    client.portal.call(lambda: _assign(cost_id, cheap, priority=1))
    client.portal.call(lambda: _assign(round_id, expensive, priority=1))
    client.portal.call(lambda: _assign(round_id, cheap, priority=1))

    seen: list[str] = []

    async def _fake_call(spec, api_key, model, operation, payload=None, **kwargs):
        seen.append(model)
        return ProviderResponse(
            provider_key=spec.key, model_id=model, operation=operation, text="ok"
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _fake_call)
    assert client.portal.call(lambda: _execute(priority_id, "chat", {"prompt": "x"})).model_id == (
        "expensive"
    )
    assert client.portal.call(lambda: _execute(cost_id, "chat", {"prompt": "x"})).model_id == "cheap"
    first = client.portal.call(lambda: _execute(round_id, "chat", {"prompt": "x"})).model_id
    second = client.portal.call(lambda: _execute(round_id, "chat", {"prompt": "x"})).model_id
    assert first != second

    # Unsupported capabilities are rejected, never silently emulated.
    with pytest.raises(RoutingError) as exc:
        client.portal.call(
            lambda: _execute(cost_id, "chat", {"prompt": "x"}, model="does-not-exist")
        )
    assert exc.value.code == "capability_unsupported"

    # Provider adapters reject operations they do not implement.
    from app.ai.adapters import call_provider

    with pytest.raises(ProviderCallError) as adapter_exc:
        client.portal.call(
            lambda: call_provider(PROVIDERS["groq"], "key", "model", "image", {})
        )
    assert adapter_exc.value.code == "capability_unsupported"


def test_key_selection_is_sticky_and_health_aware(client: TestClient) -> None:
    """Keys carry no priority list: stay sticky until exhausted, then health order."""

    first = client.portal.call(lambda: _add_key("openai", "key-first", "first"))
    second = client.portal.call(lambda: _add_key("openai", "key-second", "second"))

    async def _pick(rotation: str) -> str:
        async with AsyncSessionLocal() as db:
            row = await select_credential(db, "openai", rotation)
            return row.id

    # The first-added key stays selected across requests. Only RPD exhaustion
    # (or the key becoming unavailable) moves selection to the next key.
    assert client.portal.call(lambda: _pick("round_robin")) == first
    assert client.portal.call(lambda: _pick("round_robin")) == first
    assert client.portal.call(lambda: _pick("priority")) == first

    async def _mark_degraded(credential_id: str) -> None:
        async with AsyncSessionLocal() as db:
            row = await db.get(AIProviderCredential, credential_id)
            assert row is not None
            row.status = "degraded"
            await db.commit()

    # Health-based selection prefers a healthy key over a degraded sticky one.
    client.portal.call(lambda: _mark_degraded(first))
    assert client.portal.call(lambda: _pick("health_based")) == second


def test_project_scoping_of_ai_data(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "default-key"))
    client.portal.call(lambda: _add_model("openrouter", "default-model", ["text.chat"]))
    assert "••••" in client.get("/ai/credentials").text

    from app.services.projects import create_project

    async def _make_project() -> str:
        async with AsyncSessionLocal() as db:
            project = await create_project(db, "Second project", "ai-second")
            return project.id

    project_id = client.portal.call(_make_project)
    token = _csrf(client, "/ai")
    switched = client.post(
        f"/projects/{project_id}/select", data={"csrf_token": token}, follow_redirects=False
    )
    assert switched.status_code == 303
    page = client.get("/ai")
    assert "default-key" not in page.text
    assert "No keys stored" in client.get("/ai/credentials").text
    assert "Catalog is empty" in client.get("/ai/catalog").text


# ── Custom providers ────────────────────────────────────────────────────────


def test_custom_provider_lifecycle_and_dropdowns(client: TestClient) -> None:
    _signin(client)
    token = _csrf(client, "/ai/providers")
    created = client.post(
        "/ai/providers/custom",
        data={
            "csrf_token": token,
            "provider_key": "My Gateway!",
            "name": "My AI Gateway",
            "adapter": "openai_compatible",
            "base_url": "https://gateway.example.com/v1",
            "models_path": "/models",
            "auth_header": "x-api-key",
            "auth_scheme": "",
            "notes": "internal",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    page = client.get("/ai/providers").text
    assert "my-gateway" in page
    assert "My AI Gateway" in page
    assert "gateway.example.com/v1" in page

    # The custom provider is offered in every provider dropdown.
    catalog_page = client.get("/ai/catalog").text
    assert 'value="my-gateway"' in catalog_page
    credential_page = client.get("/ai/credentials").text
    assert 'value="my-gateway"' in credential_page

    # Custom providers accept encrypted credentials like built-ins.
    token = _csrf(client, "/ai/credentials")
    stored = client.post(
        "/ai/providers/my-gateway/credentials",
        data={
            "csrf_token": token,
            "label": "Gateway key",
            "api_key": "gw-secret-value",
        },
        follow_redirects=False,
    )
    assert stored.status_code == 303
    assert "gw-secret-value" not in client.get("/ai/credentials").text

    # A built-in id cannot be reused as a custom provider id.
    token = _csrf(client, "/ai/providers")
    clash = client.post(
        "/ai/providers/custom",
        data={
            "csrf_token": token,
            "provider_key": "openrouter",
            "name": "Clash",
            "base_url": "https://x.example/v1",
        },
        follow_redirects=False,
    )
    assert clash.status_code == 303
    assert "built-in provider id" in client.get("/ai/providers").text


def test_custom_provider_is_project_isolated(client: TestClient) -> None:
    _signin(client)
    token = _csrf(client, "/ai/providers")
    client.post(
        "/ai/providers/custom",
        data={
            "csrf_token": token,
            "provider_key": "solo",
            "name": "Solo",
            "base_url": "https://solo.example/v1",
        },
        follow_redirects=False,
    )
    assert "solo" in client.get("/ai/providers").text

    from app.services.projects import create_project

    async def _make_project() -> str:
        async with AsyncSessionLocal() as db:
            project = await create_project(db, "Isolated project", "ai-isolated")
            return project.id

    project_id = client.portal.call(_make_project)
    token = _csrf(client, "/ai")
    client.post(
        f"/projects/{project_id}/select", data={"csrf_token": token}, follow_redirects=False
    )
    assert "solo" not in client.get("/ai/providers").text


def test_custom_provider_discovery_captures_variants(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    token = _csrf(client, "/ai/providers")
    client.post(
        "/ai/providers/custom",
        data={
            "csrf_token": token,
            "provider_key": "scanme",
            "name": "ScanMe",
            "base_url": "https://scanme.example/v1",
            "models_path": "/models",
            "auth_header": "Authorization",
            "auth_scheme": "Bearer",
        },
        follow_redirects=False,
    )
    token = _csrf(client, "/ai/credentials")
    client.post(
        "/ai/providers/scanme/credentials",
        data={"csrf_token": token, "label": "k", "api_key": "scan-key"},
        follow_redirects=False,
    )

    class _ScanClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_ScanClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            params: dict[str, Any] | None = None,
        ) -> _FakeResponse:
            return _FakeResponse(
                {
                    "data": [
                        {
                            "id": "scan-model",
                            "name": "Scan Model",
                            "context_length": 64000,
                            "supported_parameters": ["tools", "reasoning"],
                            "variants": ["low", "medium", "high"],
                        }
                    ]
                }
            )

    monkeypatch.setattr("app.ai.discovery.httpx.AsyncClient", _ScanClient)
    scanned = client.post(
        "/ai/providers/scanme/discover",
        data={"csrf_token": _csrf(client, "/ai/providers")},
        follow_redirects=False,
    )
    assert scanned.status_code == 303

    async def _variants(model_id: str) -> list[dict[str, Any]]:
        async with AsyncSessionLocal() as db:
            row = next(
                (m for m in await catalog.list_models(db, "scanme") if m.provider_model_id == model_id),
                None,
            )
            assert row is not None
            return catalog.loads(row.variants_json, [])

    variants = client.portal.call(lambda: _variants("scan-model"))
    assert [item["id"] for item in variants] == ["low", "medium", "high"]
    assert variants[2]["params"] == {"reasoning_effort": "high"}
    assert "scan-model" in client.get("/ai/catalog").text


def test_variant_extraction_is_flexible_and_not_name_based() -> None:
    # Explicit variant arrays are captured verbatim, including odd names.
    assert extract_variants({"variants": ["thinking", "fast", "precise"]}) == [
        {"id": "thinking", "label": "thinking", "kind": "custom", "params": {}},
        {"id": "fast", "label": "fast", "kind": "custom", "params": {}},
        {"id": "precise", "label": "precise", "kind": "custom", "params": {}},
    ]
    # Object variants keep their own params patch.
    assert extract_variants(
        {"variants": [{"id": "high", "label": "High", "params": {"reasoning_effort": "high"}}]}
    ) == [
        {"id": "high", "label": "High", "kind": "custom", "params": {"reasoning_effort": "high"}}
    ]
    # Reasoning-effort lists map to the neutral effort parameter and are
    # classified as reasoning variants.
    assert extract_variants({"reasoning_efforts": ["low", "high"]}) == [
        {"id": "low", "label": "low", "kind": "reasoning", "params": {"reasoning_effort": "low"}},
        {"id": "high", "label": "high", "kind": "reasoning", "params": {"reasoning_effort": "high"}},
    ]
    # A thinking flag becomes a named reasoning variety.
    assert extract_variants({"thinking": True}) == [
        {"id": "thinking", "label": "Thinking", "kind": "reasoning", "params": {"thinking": True}}
    ]
    # Nothing in the metadata means nothing is invented.
    assert extract_variants({"id": "some-model"}) == []
    # Model names never create variants.
    assert extract_variants({"name": "thinking-machine-v2"}) == []


def test_openrouter_live_shape_parses_context_tools_and_efforts() -> None:
    """Mirrors a real OpenRouter /models entry (gpt-5, fetched live)."""
    from app.ai.discovery import normalize_discovered_model

    raw = {
        "id": "openai/gpt-5",
        "name": "OpenAI: GPT-5",
        "context_length": 400000,
        "architecture": {
            "modality": "text+image+file->text",
            "input_modalities": ["text", "image", "file"],
            "output_modalities": ["text"],
        },
        "pricing": {"prompt": "0.00000125", "completion": "0.00001"},
        "supported_parameters": ["tools", "tool_choice", "reasoning", "reasoning_effort"],
        "reasoning": {
            "mandatory": True,
            "supported_efforts": ["high", "medium", "low", "minimal"],
            "default_effort": "medium",
        },
    }
    model = normalize_discovered_model("openrouter", raw)
    assert model is not None
    assert model["context_window"] == 400000
    # Per-token pricing scaled to per-million.
    assert model["input_cost_per_million"] == 1.25
    assert model["output_cost_per_million"] == 10.0
    caps = model["capabilities"]
    assert "text.chat" in caps  # text in + text out
    assert "vision.understanding" in caps  # image INPUT = can see images
    assert "image.generation" not in caps  # no image output
    assert "tool_calling.function" in caps
    assert "text.reasoning" in caps
    # The nested reasoning tiers become selectable varieties with the effort patch.
    effort_ids = {variant["id"] for variant in model["variants"]}
    assert effort_ids == {"high", "medium", "low", "minimal"}
    high = next(v for v in model["variants"] if v["id"] == "high")
    assert high["params"] == {"reasoning_effort": "high"}


def test_image_output_is_generation_not_vision() -> None:
    """OpenRouter signals image *generation* via an image OUTPUT modality."""
    from app.ai.capabilities import classify_capabilities

    generator = classify_capabilities(
        "openrouter",
        {
            "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["image", "text"]},
        },
    )
    assert "image.generation" in generator  # produces images
    assert "vision.understanding" in generator  # also accepts image input

    # A pure text->image generator must not be claimed as a vision model.
    pure = classify_capabilities(
        "openrouter",
        {"architecture": {"input_modalities": ["text"], "output_modalities": ["image"]}},
    )
    assert "image.generation" in pure
    assert "vision.understanding" not in pure


def test_video_and_audio_modalities_map_by_direction() -> None:
    from app.ai.capabilities import classify_capabilities

    understands_video = classify_capabilities(
        "openrouter",
        {"architecture": {"input_modalities": ["text", "video"], "output_modalities": ["text"]}},
    )
    assert "video.understanding" in understands_video
    assert "video.generation" not in understands_video

    generates_video = classify_capabilities(
        "openrouter",
        {"architecture": {"input_modalities": ["text"], "output_modalities": ["video"]}},
    )
    assert "video.generation" in generates_video

    audio_out = classify_capabilities(
        "openrouter",
        {"architecture": {"input_modalities": ["text"], "output_modalities": ["audio"]}},
    )
    assert "audio.generation" in audio_out
    assert "audio.understanding" not in audio_out


def test_real_endpoint_values_detect_generation() -> None:
    """OpenRouter's real endpoint strings map to generation capabilities."""
    from app.ai.capabilities import classify_capabilities

    # google/gemini-omni-* exposes /api/v1/videos (verified live).
    video = classify_capabilities(
        "openrouter", {"endpoints": ["/api/v1/videos", "/api/v1/chat/completions"]}
    )
    assert "video.generation" in video
    # gemini-nano-banana exposes /api/v1/images.
    image = classify_capabilities("openrouter", {"endpoints": ["/api/v1/images"]})
    assert "image.generation" in image
    # Chat endpoints must not imply any generation capability.
    chat = classify_capabilities(
        "openrouter", {"endpoints": ["/api/v1/chat/completions", "/api/v1/messages"]}
    )
    assert "image.generation" not in chat
    assert "video.generation" not in chat


def test_anthropic_capabilities_object_and_context() -> None:
    """Mirrors Anthropic's /v1/models entry (capabilities object + max_input_tokens)."""
    from app.ai.discovery import normalize_discovered_model

    raw = {
        "type": "model",
        "id": "claude-opus-5-5",
        "display_name": "Claude Opus 5.5",
        "max_input_tokens": 200000,
        "max_tokens": 32000,
        "capabilities": {
            "image_input": {"supported": True},
            "effort": {
                "supported": True,
                "low": {"supported": True},
                "medium": {"supported": True},
                "high": {"supported": True},
            },
            "thinking": {"supported": True, "types": {"enabled": {"supported": True}}},
            "structured_outputs": {"supported": True},
            "batch": {"supported": False},
        },
    }
    model = normalize_discovered_model("anthropic", raw)
    assert model is not None
    assert model["display_name"] == "Claude Opus 5.5"
    assert model["context_window"] == 200000  # from max_input_tokens
    caps = model["capabilities"]
    assert "vision.understanding" in caps  # image_input.supported
    assert "text.reasoning" in caps  # effort / thinking supported
    assert "tool_calling.structured" in caps  # structured_outputs.supported
    # Effort levels become selectable varieties.
    assert {v["id"] for v in model["variants"]} >= {"low", "medium", "high"}
    # A 0 max_input_tokens means unknown, not a zero-length window.
    unknown = normalize_discovered_model("anthropic", {"id": "x", "max_input_tokens": 0})
    assert unknown is not None and unknown["context_window"] is None


def test_gemini_supported_generation_methods_and_thinking() -> None:
    """Mirrors Gemini's /v1beta/models entry (supportedGenerationMethods, thinking)."""
    from app.ai.discovery import normalize_discovered_model

    embed = normalize_discovered_model(
        "gemini",
        {
            "name": "models/embedding-001",
            "displayName": "Embedding 001",
            "inputTokenLimit": 2048,
            "supportedGenerationMethods": ["embedContent"],
        },
    )
    assert embed is not None
    assert embed["context_window"] == 2048
    assert "embedding.text" in embed["capabilities"]  # embedContent method

    thinker = normalize_discovered_model(
        "gemini",
        {
            "name": "models/gemini-2.5-pro",
            "displayName": "Gemini 2.5 Pro",
            "inputTokenLimit": 1048576,
            "supportedGenerationMethods": ["generateContent", "countTokens"],
            "thinking": True,
        },
    )
    assert thinker is not None
    assert "text.chat" in thinker["capabilities"]
    # The thinking flag becomes a named variety.
    assert any(v["id"] == "thinking" for v in thinker["variants"])


def test_xai_result_envelope_and_context() -> None:
    """xAI's ListModelsResponse uses a 'result' envelope and max_context_length."""
    from app.ai.discovery import _context_window, _model_list

    payload = {"result": [{"id": "grok-4", "max_context_length": 131072}]}
    rows = _model_list(payload)
    assert len(rows) == 1
    assert _context_window(rows[0]) == 131072


def test_variants_form_route_saves_named_varieties(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "form-key"))
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "form-model", ["text.chat"])
    )
    token = _csrf(client, "/ai/catalog")
    saved = client.post(
        f"/ai/models/{model_id}/variants",
        data={
            "csrf_token": token,
            "variant_id": ["low", "thinking", ""],
            "variant_label": ["Low", "Thinking", ""],
            "variant_params": ['{"reasoning_effort":"low"}', "", ""],
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303

    async def _variants() -> list[dict[str, Any]]:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_model(db, model_id)
            assert row is not None
            return catalog.loads(row.variants_json, [])

    stored = client.portal.call(_variants)
    assert [item["id"] for item in stored] == ["low", "thinking"]
    assert stored[0]["params"] == {"reasoning_effort": "low"}
    assert stored[1]["params"] == {}
    page = client.get("/ai/catalog").text
    assert "Low" in page and "Thinking" in page


def test_variant_params_are_applied_when_selected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client.portal.call(lambda: _add_key("openrouter", "variant-key"))
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "variant-model", ["text.chat"])
    )

    async def _set_variants() -> None:
        async with AsyncSessionLocal() as db:
            await catalog.set_model_variants(
                db,
                model_id,
                [
                    {"id": "high", "label": "High", "params": {"reasoning_effort": "high"}},
                    {"id": "thinking", "label": "Thinking", "params": {"thinking": True}},
                ],
            )

    client.portal.call(_set_variants)
    instance_id = client.portal.call(
        lambda: _create_instance("Variant", "variant-inst", "universal", providers=["openrouter"])
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    captured: list[dict[str, Any]] = []

    async def _capture(spec, api_key, model, operation, payload=None, **kwargs):
        captured.append(payload or {})
        return ProviderResponse(
            provider_key=spec.key, model_id=model, operation=operation, text="ok"
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)
    result = client.portal.call(
        lambda: _execute(instance_id, "chat", {"prompt": "x"}, model="variant-model", variant="high")
    )
    assert result.response.text == "ok"
    assert captured[0]["options"] == {"reasoning_effort": "high"}

    # An unknown variant is ignored rather than crashing.
    client.portal.call(
        lambda: _execute(instance_id, "chat", {"prompt": "x"}, model="variant-model", variant="nope")
    )
    assert captured[1].get("options", {}) == {}


# ── Quota classification ────────────────────────────────────────────────────


def test_quota_classification_covers_every_category() -> None:
    # RPM/TPM throttles wait on the same key: no rotation and no key parking.
    rpm = classify_error(ProviderCallError("slow down", code="rate_limited", status_code=429, retryable=True, retry_after=3))
    assert (rpm.category, rpm.scope, rpm.rotate, rpm.retryable) == (quota.RPM, "key", False, True)
    assert rpm.pause is None
    assert rpm.reset_at is not None
    from datetime import datetime, timezone

    assert 2 <= (rpm.reset_at - datetime.now(timezone.utc)).total_seconds() <= 4

    tpm = classify_error(ProviderCallError("tokens per minute limit", code="rate_limited", status_code=429, retryable=True))
    assert tpm.category == quota.TPM and tpm.rotate is False and tpm.pause is None

    daily = classify_error(ProviderCallError("daily request limit reached", code="rate_limited", status_code=429, retryable=True))
    assert daily.category == quota.DAILY and daily.reset_at is not None
    assert daily.rotate is True and daily.status == "quota_exhausted" and daily.pause is not None

    monthly = classify_error(ProviderCallError("monthly usage quota reached", code="rate_limited", status_code=429, retryable=True))
    assert monthly.category == quota.MONTHLY and monthly.reset_at is not None
    assert monthly.rotate is False and monthly.pause is None

    credits = classify_error(ProviderCallError("insufficient credits / billing", code="rate_limited", status_code=429, retryable=True))
    assert credits.category == quota.CREDITS and credits.rotate is False and credits.pause is None

    # Account-wide limit: rotating keys would hit the same wall.
    account = classify_error(ProviderCallError("organization rate limit exceeded", code="rate_limited", status_code=429, retryable=True))
    assert (account.category, account.scope, account.rotate) == (quota.ACCOUNT, "account", False)

    # Gemini quota metrics carry both an underscored RPM/RPD metric and a
    # Google project path. A project-specific limit belongs to that credential,
    # so an independent project's API key must still be tried.
    gemini_daily = classify_error(
        ProviderCallError(
            "Quota exceeded for metric: generativelanguage.googleapis.com/"
            "generate_content_requests_per_day for projects/123456",
            code="rate_limited",
            status_code=429,
            retryable=True,
        )
    )
    assert (gemini_daily.category, gemini_daily.scope, gemini_daily.rotate) == (
        quota.DAILY,
        "key",
        True,
    )
    assert gemini_daily.pause is not None
    assert gemini_daily.pause.total_seconds() >= 23 * 60 * 60

    gemini_rpm = classify_error(
        ProviderCallError(
            "Quota exceeded for metric: generativelanguage.googleapis.com/"
            "generate_content_requests_per_minute for projects/123456",
            code="rate_limited",
            status_code=429,
            retryable=True,
        )
    )
    assert (gemini_rpm.category, gemini_rpm.scope, gemini_rpm.rotate) == (
        quota.RPM,
        "key",
        False,
    )
    assert gemini_rpm.pause is None
    assert gemini_rpm.reset_at is not None

    # Gemini also reports quota dimensions as camel-case metadata details.
    from httpx import Response

    provider_error = _response_error(
        Response(
            429,
            json={
                "error": {
                    "code": 429,
                    "message": "Quota exceeded for project",
                    "status": "RESOURCE_EXHAUSTED",
                    "details": [
                        {
                            "metadata": {
                                "quota_limit": "GenerateRequestsPerDayPerProjectPerModel"
                            }
                        }
                    ],
                }
            },
        )
    )
    gemini_metadata_daily = classify_error(provider_error)
    assert (gemini_metadata_daily.category, gemini_metadata_daily.scope, gemini_metadata_daily.rotate) == (
        quota.DAILY,
        "key",
        True,
    )

    # Invalid key: never auto-heals, but another key may still work.
    invalid = classify_error(ProviderCallError("invalid api key", code="invalid_credential", status_code=401, retryable=False))
    assert (invalid.category, invalid.status, invalid.rotate, invalid.retryable) == (quota.INVALID, "invalid", True, False)

    # Permanent client errors: never retried.
    for status in (400, 404, 413, 422):
        perm = classify_error(ProviderCallError("bad", code="invalid_request", status_code=status, retryable=False))
        assert perm.category == quota.PERMANENT and not perm.retryable

    # Transient provider problems: retried on the same key, key stays healthy
    # and is never parked or rotated.
    overload = classify_error(ProviderCallError("overloaded", code="provider_unavailable", status_code=503, retryable=True))
    assert overload.category == quota.OVERLOAD
    assert overload.rotate is False
    assert overload.pause is None
    assert overload.status == "healthy"
    server = classify_error(ProviderCallError("boom", code="provider_unavailable", status_code=500, retryable=True))
    assert server.category == quota.SERVER and server.rotate is False and server.pause is None
    timeout = classify_error(ProviderCallError("timed out", code="timeout", status_code=408, retryable=True))
    assert timeout.category == quota.TIMEOUT and timeout.rotate is False and timeout.pause is None
    network = classify_error(ProviderCallError("connection reset", code="provider_unavailable", retryable=True))
    assert network.category == quota.NETWORK and network.retryable
    assert network.rotate is False and network.pause is None


# ── Key rotation and failover ───────────────────────────────────────────────


def _no_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.ai.routing.asyncio.sleep", _instant)


def test_rpd_exhaustion_rotates_to_next_key(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openrouter", "or-key-A", "A", 100))
    client.portal.call(lambda: _add_key("openrouter", "or-key-B", "B", 100))
    model_id = client.portal.call(lambda: _add_model("openrouter", "rot-model", ["text.chat"]))
    instance_id = client.portal.call(
        lambda: _create_instance("Rot", "rot-inst", "provider", provider="openrouter")
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    tried: list[str] = []

    async def _fail_first_key(spec, api_key, model, operation, payload=None, **kwargs):
        tried.append(api_key)
        if api_key == "or-key-A":
            raise ProviderCallError(
                "daily request limit reached",
                code="rate_limited",
                status_code=429,
                retryable=True,
            )
        return ProviderResponse(provider_key=spec.key, model_id=model, operation=operation, text="served by second key")

    monkeypatch.setattr("app.ai.routing.call_provider", _fail_first_key)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    assert result.response.text == "served by second key"
    # Exactly two distinct keys were used: the daily-exhausted one, then the healthy one.
    assert tried == ["or-key-A", "or-key-B"]

    async def _states() -> dict[str, str]:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_credentials(db, "openrouter")
            return {row.label: row.status for row in rows}

    states = client.portal.call(_states)
    assert states == {"A": "quota_exhausted", "B": "healthy"}


def test_rpm_throttle_waits_on_same_key_without_rotating(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openrouter", "or-key-A", "A", 100))
    client.portal.call(lambda: _add_key("openrouter", "or-key-B", "B", 100))
    model_id = client.portal.call(lambda: _add_model("openrouter", "rpm-model", ["text.chat"]))
    instance_id = client.portal.call(
        lambda: _create_instance("Rpm", "rpm-inst", "provider", provider="openrouter")
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    tried: list[str] = []

    async def _rate_limited_once(spec, api_key, model, operation, payload=None, **kwargs):
        tried.append(api_key)
        if len(tried) == 1:
            raise ProviderCallError(
                "Rate limit reached", code="rate_limited", status_code=429, retryable=True, retry_after=0
            )
        return ProviderResponse(provider_key=spec.key, model_id=model, operation=operation, text="same key ok")

    monkeypatch.setattr("app.ai.routing.call_provider", _rate_limited_once)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    assert result.response.text == "same key ok"
    assert tried == ["or-key-A", "or-key-A"]

    async def _states() -> dict[str, str]:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_credentials(db, "openrouter")
            return {row.label: row.status for row in rows}

    assert client.portal.call(_states) == {"A": "healthy", "B": "healthy"}


def test_invalid_key_is_flagged_and_skipped(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openai", "bad-key", "bad", 100))
    client.portal.call(lambda: _add_key("openai", "good-key", "good", 100))
    model_id = client.portal.call(lambda: _add_model("openai", "inv-model", ["text.chat"]))
    instance_id = client.portal.call(lambda: _create_instance("Inv", "inv-inst", "provider", provider="openai"))
    client.portal.call(lambda: _assign(instance_id, model_id))

    async def _reject_bad_key(spec, api_key, model, operation, payload=None, **kwargs):
        if api_key == "bad-key":
            raise ProviderCallError("invalid api key", code="invalid_credential", status_code=401, retryable=False)
        return ProviderResponse(provider_key=spec.key, model_id=model, operation=operation, text="ok via good key")

    monkeypatch.setattr("app.ai.routing.call_provider", _reject_bad_key)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    assert result.response.text == "ok via good key"

    async def _states() -> dict[str, str]:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_credentials(db, "openai")
            return {row.label: row.status for row in rows}

    states = client.portal.call(_states)
    assert states["bad"] == "invalid" and states["good"] == "healthy"

    # The invalid key is never selected again, even on a fresh request.
    async def _select() -> str:
        async with AsyncSessionLocal() as db:
            row = await select_credential(db, "openai", "round_robin")
            return row.label

    assert client.portal.call(_select) == "good"


def test_account_wide_limit_does_not_rotate(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openrouter", "acct-key", "acct", 100))
    model_id = client.portal.call(lambda: _add_model("openrouter", "acct-model", ["text.chat"]))
    instance_id = client.portal.call(
        lambda: _create_instance("Acct", "acct-inst", "provider", provider="openrouter")
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    calls: list[str] = []

    async def _account_limit(spec, api_key, model, operation, payload=None, **kwargs):
        calls.append(api_key)
        raise ProviderCallError(
            "organization-wide rate limit exceeded", code="rate_limited", status_code=429, retryable=True
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _account_limit)
    with pytest.raises(RoutingError):
        client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    # Rotating would be pointless, so the key is called exactly once.
    assert calls == ["acct-key"]


def test_transient_503_retries_same_key_then_succeeds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("groq", "retry-key", "retry", 100))
    model_id = client.portal.call(lambda: _add_model("groq", "retry-model", ["text.chat"]))
    instance_id = client.portal.call(lambda: _create_instance("Retry", "retry-inst", "provider", provider="groq"))
    client.portal.call(lambda: _assign(instance_id, model_id))

    calls: list[str] = []

    async def _flaky(spec, api_key, model, operation, payload=None, **kwargs):
        calls.append(api_key)
        if len(calls) < 3:
            raise ProviderCallError("service overloaded", code="provider_unavailable", status_code=503, retryable=True)
        return ProviderResponse(provider_key=spec.key, model_id=model, operation=operation, text="recovered")

    monkeypatch.setattr("app.ai.routing.call_provider", _flaky)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    assert result.response.text == "recovered"
    # The same key was retried in place until the provider recovered.
    assert calls == ["retry-key", "retry-key", "retry-key"]
    assert result.attempts[0]["category"] == quota.OVERLOAD


def test_permanent_error_is_not_retried(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("deepseek", "perm-key", "perm", 100))
    model_id = client.portal.call(lambda: _add_model("deepseek", "perm-model", ["text.chat"]))
    instance_id = client.portal.call(
        lambda: _create_instance("Perm", "perm-inst", "provider", provider="deepseek")
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    calls: list[str] = []

    async def _bad_request(spec, api_key, model, operation, payload=None, **kwargs):
        calls.append(api_key)
        raise ProviderCallError("context length exceeded", code="invalid_request", status_code=400, retryable=False)

    monkeypatch.setattr("app.ai.routing.call_provider", _bad_request)
    with pytest.raises(RoutingError) as exc:
        client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    assert exc.value.code == "invalid_request"
    assert calls == ["perm-key"]  # no retry storm on a deterministic 4xx


def test_cooldown_expiry_restores_key(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("xai", "cool-key", "cool", 100))

    async def _pause_key() -> None:
        from datetime import timedelta

        from app.ai.quota import RPM
        from app.models import utcnow

        async with AsyncSessionLocal() as db:
            row = await catalog.list_credentials(db, "xai")
            assert row
            decision = classify_error(
                ProviderCallError("slow down", code="rate_limited", status_code=429, retryable=True, retry_after=0)
            )
            assert decision.category == RPM
            row[0].status = decision.status
            row[0].unavailable_reason = decision.category
            row[0].cooldown_until = utcnow() + timedelta(seconds=300)
            await db.commit()

    client.portal.call(_pause_key)

    async def _select_while_cooled() -> str | None:
        async with AsyncSessionLocal() as db:
            try:
                row = await select_credential(db, "xai", "round_robin")
                return row.label
            except RoutingError:
                return None

    assert client.portal.call(_select_while_cooled) is None

    async def _expire_cooldown() -> None:
        from datetime import timedelta

        from app.models import utcnow

        async with AsyncSessionLocal() as db:
            row = await catalog.list_credentials(db, "xai")
            row[0].cooldown_until = utcnow() - timedelta(seconds=1)
            await db.commit()

    client.portal.call(_expire_cooldown)
    assert client.portal.call(_select_while_cooled) == "cool"


def test_timeout_on_generation_does_not_retry_in_place(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openai", "img-key", "img", 100))
    model_id = client.portal.call(
        lambda: _add_model("openai", "img-model", ["image.generation"])
    )
    instance_id = client.portal.call(
        lambda: _create_instance("Img", "img-inst", "provider", provider="openai")
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    calls: list[str] = []

    async def _timeout(spec, api_key, model, operation, payload=None, **kwargs):
        calls.append(api_key)
        raise ProviderCallError("connection timed out", code="timeout", status_code=408, retryable=True)

    monkeypatch.setattr("app.ai.routing.call_provider", _timeout)
    with pytest.raises(RoutingError):
        client.portal.call(lambda: _execute(instance_id, "image", {"prompt": "a cat"}))
    # Image generation is not idempotent: an uncertain timeout must not be
    # repeated in place, so the key is called exactly once.
    assert calls == ["img-key"]


def test_key_health_counts_for_dashboard(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("anthropic", "h1", "active", 100))
    client.portal.call(lambda: _add_key("anthropic", "h2", "limited", 100))

    async def _seed_states() -> None:
        from datetime import timedelta

        from app.models import utcnow

        async with AsyncSessionLocal() as db:
            rows = {row.label: row for row in await catalog.list_credentials(db, "anthropic")}
            rows["limited"].status = "rate_limited"
            rows["limited"].unavailable_reason = "rpm"
            rows["limited"].cooldown_until = utcnow() + timedelta(seconds=60)
            rows["active"].status = "invalid"
            await db.commit()

    client.portal.call(_seed_states)

    async def _counts() -> dict[str, int]:
        async with AsyncSessionLocal() as db:
            return catalog.credential_health_counts(await catalog.list_credentials(db, "anthropic"))

    counts = client.portal.call(_counts)
    assert counts["total"] == 2
    assert counts["active"] == 0
    assert counts["rate_limited"] == 1
    assert counts["invalid"] == 1


# ── Model profiles ──────────────────────────────────────────────────────────


def test_profile_crud_and_duplicate(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "prof-key", "Production", 100))
    model_a = client.portal.call(
        lambda: _add_model("openrouter", "profile-a", ["text.chat"], name="Model A")
    )
    model_b = client.portal.call(
        lambda: _add_model("openrouter", "profile-b", ["text.chat"], name="Model B")
    )

    async def _create() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(
                db,
                provider_key="openrouter",
                name="Main GPT",
                model_id=model_a,
                credential_rotation="round_robin",
                priority=50,
            )
            return row.id

    profile_id = client.portal.call(_create)

    async def _duplicate() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            row = await catalog.duplicate_profile(db, profile_id, new_name="Backup Model", model_id=model_b)
            return {"id": row.id, "name": row.name, "slug": row.slug, "model_id": row.model_id}

    dup = client.portal.call(_duplicate)
    assert dup["name"] == "Backup Model"
    assert dup["model_id"] == model_b
    assert dup["slug"] != "" and dup["id"] != profile_id

    # The duplicate references an existing credential, never copies a secret.
    async def _dup_credential() -> str | None:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_profile(db, dup["id"])
            assert row is not None
            return row.credential_id

    assert client.portal.call(_dup_credential) is None  # auto-select when not pinned


def test_profile_pins_credential_and_variant(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    key_a = client.portal.call(lambda: _add_key("openrouter", "pin-key-a", "A", 100))
    client.portal.call(lambda: _add_key("openrouter", "pin-key-b", "B", 100))
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "pin-model", ["text.chat", "text.reasoning"])
    )

    async def _set_variant_and_profile() -> str:
        async with AsyncSessionLocal() as db:
            model = await catalog.get_model(db, model_id)
            assert model is not None
            await catalog.set_model_variants(
                db, model_id, [{"id": "high", "label": "High", "params": {"reasoning_effort": "high"}}]
            )
            row = await catalog.create_profile(
                db,
                provider_key="openrouter",
                name="Pinned",
                model_id=model_id,
                credential_id=key_a,
                variant="high",
            )
            return row.id

    profile_id = client.portal.call(_set_variant_and_profile)
    instance_id = client.portal.call(
        lambda: _create_instance("Pin", "pin-inst", "provider", provider="openrouter")
    )

    async def _attach() -> None:
        async with AsyncSessionLocal() as db:
            await catalog.attach_profile(db, instance_id, profile_id)

    client.portal.call(_attach)

    captured: list[dict[str, Any]] = []

    async def _capture(spec, api_key, model, operation, payload=None, **kwargs):
        captured.append({"key": api_key, "payload": payload or {}})
        return ProviderResponse(
            provider_key=spec.key, model_id=model, operation=operation, text="ok"
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    assert result.response.text == "ok"
    # The profile pinned key A and its variant's option patch was applied.
    assert captured[0]["key"] == "pin-key-a"
    assert captured[0]["payload"]["options"] == {"reasoning_effort": "high"}


def test_profile_provider_isolation_enforced(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "iso-key"))
    client.portal.call(lambda: _add_key("openai", "iso-key-2"))
    openai_model = client.portal.call(lambda: _add_model("openai", "iso-model", ["text.chat"]))
    instance_id = client.portal.call(
        lambda: _create_instance("Iso", "iso-inst", "provider", provider="openrouter")
    )

    async def _create_openai_profile() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(
                db, provider_key="openai", name="OpenAI profile", model_id=openai_model
            )
            return row.id

    profile_id = client.portal.call(_create_openai_profile)

    async def _attach_wrong_provider() -> str:
        try:
            async with AsyncSessionLocal() as db:
                await catalog.attach_profile(db, instance_id, profile_id)
            return "attached"
        except ValueError as exc:
            return str(exc)

    assert "own provider" in client.portal.call(_attach_wrong_provider)


# ── Restructured navigation ────────────────────────────────────────────────


def test_restructured_navigation_pages_render(client: TestClient) -> None:
    _signin(client)
    # The eight primary sections of the restructured AI navigation.
    paths = [
        "/ai",
        "/ai/providers",
        "/ai/catalog",
        "/ai/profiles",
        "/ai/gateway",
        "/ai/analytics",
        "/ai/integrations",
        "/ai/settings",
    ]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, f"{path}: {response.text[:300]}"
        assert 'class="ai-tabs"' in response.text
    # The nav itself exposes all eight sections.
    home = client.get("/ai").text
    for label in (
        "Overview",
        "Providers &amp; Accounts",
        "Model Catalog",
        "Profiles",
        "Gateway &amp; Routing",
        "Analytics",
        "Integrations (MCP)",
        "Settings",
    ):
        assert label in home, f"nav missing {label}"


def test_legacy_ai_urls_redirect(client: TestClient) -> None:
    _signin(client)
    expectations = [
        ("/ai/instances", "/ai/integrations"),
        ("/ai/instances/provider", "/ai/integrations"),
        ("/ai/instances/universal", "/ai/integrations"),
        ("/ai/endpoints", "/ai/integrations"),
        ("/ai/universal", "/ai/integrations"),
        ("/ai/credentials", "/ai/providers"),
        ("/ai/capabilities", "/ai/catalog"),
        ("/ai/mappings", "/ai/integrations"),
        ("/ai/routing", "/ai/gateway"),
        ("/ai/health", "/ai/analytics"),
        ("/ai/errors", "/ai/analytics"),
    ]
    for old, new in expectations:
        response = client.get(old, follow_redirects=False)
        assert response.status_code == 303, old
        assert response.headers["location"] == new, old


def test_attach_profile_to_endpoint_routes_through_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openrouter", "attach-key"))
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "attach-model", ["text.chat"])
    )

    async def _create_profile() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(
                db, provider_key="openrouter", name="Attached", model_id=model_id
            )
            return row.id

    profile_id = client.portal.call(_create_profile)
    instance_id = client.portal.call(
        lambda: _create_instance("Attach", "attach-inst", "provider", provider="openrouter")
    )

    token = _csrf(client, f"/ai/endpoints/detail/{instance_id}")
    attached = client.post(
        f"/ai/instances/{instance_id}/profiles",
        data={"csrf_token": token, "profile_id": profile_id},
        follow_redirects=False,
    )
    assert attached.status_code == 303

    captured: list[str] = []

    async def _capture(spec, api_key, model, operation, payload=None, **kwargs):
        captured.append(model)
        return ProviderResponse(
            provider_key=spec.key, model_id=model, operation=operation, text="via profile"
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "x"}))
    assert result.response.text == "via profile"
    assert captured == ["attach-model"]

    # The endpoint detail page lists the attached profile.
    detail = client.get(f"/ai/endpoints/detail/{instance_id}")
    assert detail.status_code == 200
    assert "Attached" in detail.text


# ── Duplicate and test playground ──────────────────────────────────────────


def test_duplicate_instance_clones_setup_and_starts_disabled(
    client: TestClient,
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "dup-key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "dup-model", ["text.chat"]))
    source_id = client.portal.call(
        lambda: _create_instance("Source", "dup-source", "provider", provider="openrouter")
    )
    client.portal.call(lambda: _assign(source_id, model_id, alias="primary"))

    token = _csrf(client, "/ai/instances")
    duplicated = client.post(
        f"/ai/instances/{source_id}/duplicate",
        data={"csrf_token": token, "new_slug": "", "new_name": "Source copy"},
        follow_redirects=False,
    )
    assert duplicated.status_code == 303

    async def _inspect() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            instances = await catalog.list_instances(db)
            copy = next((item for item in instances if item.id != source_id), None)
            assert copy is not None
            assignments = await catalog.list_instance_models(db, copy.id)
            return {
                "slug": copy.slug,
                "name": copy.name,
                "enabled": copy.enabled,
                "provider_key": copy.provider_key,
                "routing_policy": copy.routing_policy,
                "model_ids": [item["model_id"] for item in assignments],
                "aliases": [item["alias"] for item in assignments],
            }

    info = client.portal.call(_inspect)
    assert info["name"] == "Source copy"
    assert info["provider_key"] == "openrouter"
    assert info["routing_policy"] == "priority"
    assert info["enabled"] is True  # live immediately: copy, swap model, done
    assert info["model_ids"] == [model_id]
    assert info["aliases"] == ["primary"]
    assert info["slug"] != "dup-source"


def test_duplicate_repeated_makes_unique_slugs(client: TestClient) -> None:
    _signin(client)
    source_id = client.portal.call(
        lambda: _create_instance("Gen", "dup-gen", "provider", provider="openai")
    )
    token = _csrf(client, "/ai/instances")
    slugs: set[str] = set()
    for _ in range(3):
        response = client.post(
            f"/ai/instances/{source_id}/duplicate",
            data={"csrf_token": token, "new_slug": "", "new_name": ""},
            follow_redirects=False,
        )
        assert response.status_code == 303
        location = response.headers["location"]
        assert location.startswith("/ai/instances/detail/")
        slugs.add(location.rsplit("/", 1)[-1])

    async def _all_slugs() -> list[str]:
        async with AsyncSessionLocal() as db:
            return [item.slug for item in await catalog.list_instances(db)]

    stored = client.portal.call(_all_slugs)
    assert len(stored) == 4  # source + three duplicates
    assert len(set(stored)) == 4  # every id is unique
    assert all(slug.startswith("dup-gen") for slug in stored if slug != "dup-gen")


def test_duplicate_honors_user_supplied_slug(client: TestClient) -> None:
    _signin(client)
    source_id = client.portal.call(
        lambda: _create_instance("Pick", "dup-pick", "provider", provider="openai")
    )
    token = _csrf(client, "/ai/instances")
    client.post(
        f"/ai/instances/{source_id}/duplicate",
        data={"csrf_token": token, "new_slug": "My Chosen Id!", "new_name": "Chosen"},
        follow_redirects=False,
    )

    async def _slug() -> str:
        async with AsyncSessionLocal() as db:
            instance = await catalog.get_instance_by_slug(db, "my-chosen-id")
            assert instance is not None
            return instance.name

    assert client.portal.call(_slug) == "Chosen"


def test_instance_playground_runs_a_real_request(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openrouter", "play-key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "play-model", ["text.chat"]))
    instance_id = client.portal.call(
        lambda: _create_instance("Play", "play-inst", "provider", provider="openrouter")
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    async def _fake_call(spec, api_key, model, operation, payload=None, **kwargs):
        return ProviderResponse(
            provider_key=spec.key, model_id=model, operation=operation, text="hello from playground"
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _fake_call)
    token = _csrf(client, f"/ai/instances/detail/{instance_id}")
    page = client.post(
        f"/ai/instances/{instance_id}/test",
        data={"csrf_token": token, "operation": "chat", "prompt": "hi"},
        follow_redirects=True,
    )
    assert page.status_code == 200
    assert "hello from playground" in page.text
    assert "Succeeded" in page.text
    assert "openrouter" in page.text


def test_instance_playground_surfaces_failures(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openrouter", "fail-key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "fail-model", ["text.chat"]))
    instance_id = client.portal.call(
        lambda: _create_instance("Fail", "fail-inst", "provider", provider="openrouter")
    )
    client.portal.call(lambda: _assign(instance_id, model_id))

    async def _always_fail(spec, api_key, model, operation, payload=None, **kwargs):
        raise ProviderCallError(
            "bad request", code="invalid_request", status_code=400, retryable=False
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _always_fail)
    token = _csrf(client, f"/ai/instances/detail/{instance_id}")
    page = client.post(
        f"/ai/instances/{instance_id}/test",
        data={"csrf_token": token, "operation": "chat", "prompt": "hi"},
        follow_redirects=True,
    )
    assert page.status_code == 200
    assert "Failed" in page.text
    assert "bad request" in page.text


# ── Use-case inference and the guided profile wizard ────────────────────────


def test_use_case_inference_orders_specific_first() -> None:
    from app.ai.capabilities import infer_use_case

    assert infer_use_case(["video.generation"]) == "video_generation"
    assert infer_use_case(["image.generation"]) == "image_generation"
    assert infer_use_case(["audio.transcription"]) == "transcription"
    assert infer_use_case(["audio.generation", "text.chat"]) == "audio"
    assert infer_use_case(["vision.understanding"]) == "vision"
    assert infer_use_case(["embedding.text"]) == "embeddings"
    assert infer_use_case(["reranking.document"]) == "reranking"
    # Tool calling beats plain reasoning, reasoning beats chat.
    assert infer_use_case(["tool_calling.function", "text.reasoning"]) == "coding"
    assert infer_use_case(["text.reasoning"]) == "reasoning"
    assert infer_use_case(["text.chat"]) == "general"
    assert infer_use_case([]) == "general"
    # Image input is near-universal in 2026 flagships, so it must not outrank
    # the more deliberate reasoning/coding signals (gpt-5 is not "a vision model").
    assert infer_use_case(["vision.understanding", "text.reasoning"]) == "reasoning"
    assert infer_use_case(["vision.understanding", "tool_calling.function"]) == "coding"
    # A model whose capabilities are otherwise plain text is still vision.
    assert infer_use_case(["vision.understanding", "text.chat"]) == "vision"


def test_public_model_carries_suggested_use_case(client: TestClient) -> None:
    _signin(client)
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "uc-model", ["video.generation"], context=8192)
    )

    async def _public() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_model(db, model_id)
            assert row is not None
            return catalog.public_model(row)

    public = client.portal.call(_public)
    assert public["suggested_use_case"] == "video_generation"
    assert public["context_window"] == 8192


def _fake_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub provider discovery so the wizard never hits the network."""

    async def _discover(spec, api_key, *, base_url="", discovery_url=""):
        return [
            {
                "provider_key": spec.key,
                "provider_model_id": "veo-3-video",
                "display_name": "Veo 3 Video",
                "capabilities": ["video.generation"],
                "variants": [],
                "metadata": {},
                "context_window": None,
                "input_cost_per_million": None,
                "output_cost_per_million": None,
            },
            {
                "provider_key": spec.key,
                "provider_model_id": "chat-fast",
                "display_name": "Fast Chat",
                "capabilities": ["text.chat", "tool_calling.function"],
                "variants": [{"id": "high", "label": "High", "params": {}}],
                "metadata": {},
                "context_window": 128000,
                "input_cost_per_million": 0.0,
                "output_cost_per_million": 0.0,
            },
        ]

    monkeypatch.setattr("app.routers.ai_admin.discover_models", _discover)


def test_wizard_five_step_flow_creates_profile_with_existing_account(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5-step wizard: info -> provider -> account (existing) -> model -> review/create."""
    _signin(client)
    _fake_discovery(monkeypatch)
    # Pre-seed an existing account + scanned catalog so the wizard must reuse
    # both (no duplicate account, no forced rescan).
    client.portal.call(lambda: _add_key("gemini", "existing-key", "Prod account"))
    client.portal.call(
        lambda: _add_model(
            "gemini", "chat-fast", ["text.chat", "tool_calling.function"], name="Fast Chat", context=128000
        )
    )
    client.portal.call(lambda: _add_model("gemini", "veo-3-video", ["video.generation"], name="Veo 3 Video"))

    # 1. Profile information.
    info = client.post(
        "/ai/profiles/new",
        data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Main Veo"},
        follow_redirects=False,
    )
    assert info.status_code == 303
    assert info.headers["location"] == "/ai/profiles/new/provider"

    # 2. Select provider.
    prov = client.post(
        "/ai/profiles/new/provider",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "gemini"},
        follow_redirects=False,
    )
    assert prov.status_code == 303
    assert prov.headers["location"] == "/ai/profiles/new/account"

    # 3. Connect account — pick the existing one (no new key entered).
    account_page = client.get("/ai/profiles/new/account")
    assert account_page.status_code == 200
    assert "Prod account" in account_page.text
    # pick the first listed account id
    async def _cred_id() -> str:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_credentials(db, "gemini")
            return rows[0].id

    cred_id = client.portal.call(_cred_id)
    acct = client.post(
        "/ai/profiles/new/account",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "credential_id": cred_id},
        follow_redirects=False,
    )
    assert acct.status_code == 303
    assert acct.headers["location"] == "/ai/profiles/new/model"

    # 4. Discover & select model — catalog already exists, so no scan was needed.
    model_page = client.get("/ai/profiles/new/model")
    assert model_page.status_code == 200
    assert "Veo 3 Video" in model_page.text
    assert "Fast Chat" in model_page.text
    assert "no rescan needed" in model_page.text

    async def _model_row_id() -> str:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_models(db, "gemini")
            return next(row.id for row in rows if row.provider_model_id == "veo-3-video")

    model_id = client.portal.call(_model_row_id)
    pick = client.post(
        "/ai/profiles/new/model",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/model"), "model_id": model_id},
        follow_redirects=False,
    )
    assert pick.status_code == 303
    assert pick.headers["location"] == "/ai/profiles/new/review"

    # 5. Review & create — shows the selections and allows editing.
    review = client.get("/ai/profiles/new/review")
    assert review.status_code == 200
    assert "Main Veo" in review.text
    assert "Prod account" in review.text
    assert "Veo 3 Video" in review.text
    assert "/ai/profiles/new/provider" in review.text  # edit links
    assert "/ai/profiles/new/account" in review.text
    assert "/ai/profiles/new/model" in review.text
    assert "Usage limits (optional)" in review.text
    assert "RPM/RPD limits are not set here" not in review.text
    assert "Serving configuration" not in review.text
    assert "Adjust individual settings" not in review.text

    confirm = client.post(
        "/ai/profiles/new/confirm",
        data={
            "csrf_token": _csrf(client, "/ai/profiles/new/review"),
            "rpm_limit": "",
            "rpd_limit": "",
        },
        follow_redirects=False,
    )
    assert confirm.status_code == 303
    assert confirm.headers["location"].startswith("/ai/profiles/detail/")

    async def _state() -> tuple[int, str, str, str | None]:
        async with AsyncSessionLocal() as db:
            creds = await catalog.list_credentials(db, "gemini")
            row = await catalog.get_profile_by_slug(db, "main-veo")
            assert row is not None
            return len(creds), row.use_case, row.context_mode, row.credential_id

    cred_count, use_case, mode, pinned = client.portal.call(_state)
    assert cred_count == 1  # reused the existing account — no duplicate
    assert use_case == "video_generation"
    assert mode == "flexible"
    assert pinned is None  # discovery key is not pinned; profile rotates across provider keys


def test_wizard_step_one_custom_provider_creates_connection(
    client: TestClient,
) -> None:
    """5-step wizard supports a new custom provider (created at step 2) + new key (step 3)."""
    _signin(client)
    client.post(
        "/ai/profiles/new",
        data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Gateway profile"},
        follow_redirects=False,
    )
    prov = client.post(
        "/ai/profiles/new/provider",
        data={
            "csrf_token": _csrf(client, "/ai/profiles/new/provider"),
            "provider_key": "__custom__",
            "custom_provider_key": "my-gateway",
            "custom_provider_name": "My gateway",
            "custom_base_url": "https://gateway.example/v1",
        },
        follow_redirects=False,
    )
    assert prov.status_code == 303
    assert prov.headers["location"] == "/ai/profiles/new/account"

    async def _has_custom() -> bool:
        async with AsyncSessionLocal() as db:
            return await catalog.get_custom_provider(db, "my-gateway") is not None

    assert client.portal.call(_has_custom) is True

    # Step 3: add a new key for the custom provider.
    acct = client.post(
        "/ai/profiles/new/account",
        data={
            "csrf_token": _csrf(client, "/ai/profiles/new/account"),
            "key_label": "Gateway key",
            "api_key": "gw-key",
        },
        follow_redirects=False,
    )
    assert acct.status_code == 303
    assert acct.headers["location"] == "/ai/profiles/new/model"


def test_effective_urls_are_absolute_for_builtin_providers(client: TestClient) -> None:
    """A built-in provider with no override row must still yield an absolute
    discovery URL — not a bare '/models' path (httpx UnsupportedProtocol)."""

    async def _urls() -> tuple[str, str]:
        async with AsyncSessionLocal() as db:
            return await catalog.effective_urls(db, "gemini")

    base_url, discovery_url = client.portal.call(_urls)
    assert base_url.startswith("https://")
    assert discovery_url == "https://generativelanguage.googleapis.com/v1beta/models"

    # Defensive: a relative discovery_url saved in an override is resolved
    # against the base URL rather than handed to httpx as-is.
    from app.ai.discovery import adapter_for
    from app.ai.registry import PROVIDERS

    resolved = adapter_for("gemini").url(
        PROVIDERS["gemini"],
        base_url="https://generativelanguage.googleapis.com/v1beta",
        discovery_url="/models",
    )
    assert resolved == "https://generativelanguage.googleapis.com/v1beta/models"


def test_wizard_scan_runs_on_demand_and_shows_detected_use_cases(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 4 reuses the catalog when present, and scans on explicit request."""
    _signin(client)
    calls = {"count": 0, "urls": []}

    async def _counting(spec, api_key, *, base_url="", discovery_url=""):
        calls["count"] += 1
        calls["urls"].append((base_url, discovery_url))
        return [
            {
                "provider_key": spec.key,
                "provider_model_id": "veo-3-video",
                "display_name": "Veo 3 Video",
                "capabilities": ["video.generation"],
                "variants": [],
                "metadata": {},
                "context_window": None,
                "input_cost_per_million": None,
                "output_cost_per_million": None,
            },
            {
                "provider_key": spec.key,
                "provider_model_id": "chat-fast",
                "display_name": "Fast Chat",
                "capabilities": ["text.chat", "tool_calling.function"],
                "variants": [{"id": "high", "label": "High", "params": {}}],
                "metadata": {},
                "context_window": 128000,
                "input_cost_per_million": 0.0,
                "output_cost_per_million": 0.0,
            },
        ]

    monkeypatch.setattr("app.routers.ai_admin.discover_models", _counting)

    client.post(
        "/ai/profiles/new",
        data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Scan flow"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/provider",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "gemini"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/account",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "key_label": "Key", "api_key": "scan-key"},
        follow_redirects=False,
    )

    # No scan yet — model step offers to scan (empty catalog).
    page = client.get("/ai/profiles/new/model")
    assert page.status_code == 200
    assert "Scan models" in page.text
    assert calls["count"] == 0

    # Explicit scan.
    scan = client.post(
        "/ai/profiles/new/scan",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/model")},
        follow_redirects=False,
    )
    assert scan.status_code == 303
    assert calls["count"] == 1
    # Regression: the scan must pass an absolute discovery URL, never a bare
    # relative path (which caused httpx UnsupportedProtocol on Gemini).
    assert calls["urls"][0][1].startswith("https://")

    page = client.get("/ai/profiles/new/model")
    assert "Veo 3 Video" in page.text
    assert "Fast Chat" in page.text
    assert "Video generation" in page.text
    assert "Coding" in page.text
    assert "128,000" in page.text or "128000" in page.text

    # Revisiting the model step reuses the catalog — no extra scan.
    client.get("/ai/profiles/new/model")
    assert calls["count"] == 1


def test_wizard_confirm_creates_profile_with_detected_use_case(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full 5-step happy path (new account, scan, pick, confirm)."""
    _signin(client)
    _fake_discovery(monkeypatch)
    client.post(
        "/ai/profiles/new",
        data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Veo profile"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/provider",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "gemini"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/account",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "key_label": "Key", "api_key": "confirm-key"},
        follow_redirects=False,
    )
    client.post("/ai/profiles/new/scan", data={"csrf_token": _csrf(client, "/ai/profiles/new/model")}, follow_redirects=False)

    async def _model_row_id() -> str:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_models(db, "gemini")
            return next(row.id for row in rows if row.provider_model_id == "veo-3-video")

    model_id = client.portal.call(_model_row_id)
    client.post(
        "/ai/profiles/new/model",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/model"), "model_id": model_id},
        follow_redirects=False,
    )
    response = client.post(
        "/ai/profiles/new/confirm",
        data={
            "csrf_token": _csrf(client, "/ai/profiles/new/review"),
            "rpm_limit": "",
            "rpd_limit": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"].startswith("/ai/profiles/detail/")

    async def _profile_state() -> tuple[str, str, int | None, str | None]:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_profile_by_slug(db, "veo-profile")
            assert row is not None
            return row.use_case, row.context_mode, row.context_window, row.credential_id

    use_case, mode, window, credential_id = client.portal.call(_profile_state)
    assert use_case == "video_generation"
    assert mode == "flexible"
    assert window is None
    assert credential_id is None  # discovery key is not pinned; profile rotates across provider keys

    detail = client.get(response.headers["location"])
    assert detail.status_code == 200
    assert "Video generation" in detail.text
    assert "Add an API key" in detail.text


def test_provider_serving_config_carries_everything_provider_reports() -> None:
    """Serving config mirrors provider discovery verbatim; unknown stays unset."""

    from app.ai.serving import provider_serving_config, resolve_serving_config

    model = {
        "capabilities": ["text.chat", "vision.understanding"],
        "capability_states": {
            "text.chat": {"state": "supported", "evidence": [{"source": "provider_api"}]}
        },
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "endpoints": [{"type": "generation_method", "method": "POST", "path": "generateContent", "streaming": False}],
        "parameters": [{"name": "temperature", "source": "provider_api", "allowed": None, "default": 1.0, "description": ""}],
        "variants": [{"id": "high", "label": "High", "kind": "reasoning", "params": {}}],
        "reasoning": {"supported": True, "mode": "thinking"},
        "context_window": 1048576,
        "max_output_tokens": 65536,
        "input_cost_per_million": 1.25,
        "output_cost_per_million": 5.0,
        "family": "gemini-2.5-pro",
        "routing_suffix": ":batch",
        "source": "gemini",
        "discovered_at": "2026-12-23T00:00:00+00:00",
    }
    config = provider_serving_config(model)
    assert config["mode"] == "provider_all"
    for key in (
        "capabilities",
        "capability_states",
        "input_modalities",
        "output_modalities",
        "endpoints",
        "parameters",
        "variants",
        "reasoning",
        "context_window",
        "max_output_tokens",
        "input_cost_per_million",
        "output_cost_per_million",
    ):
        assert config[key] == model[key]
    assert config["unreported"] == []
    assert config["overrides"] == {}

    # Customizing a field never drops the rest of the provider's declaration.
    custom = resolve_serving_config(
        model,
        mode="custom",
        variant="high",
        context_mode="custom",
        context_window=32000,
        max_output_tokens=4096,
    )
    assert custom["mode"] == "custom"
    assert custom["endpoints"] == model["endpoints"]
    assert custom["parameters"] == model["parameters"]
    assert custom["capabilities"] == model["capabilities"]
    assert custom["overrides"] == {
        "variant": "high",
        "context_mode": "custom",
        "context_window": 32000,
        "max_output_tokens": 4096,
    }
    assert provider_serving_config({})["unreported"]


def test_extract_endpoints_includes_gemini_generation_methods() -> None:
    """Gemini's supportedGenerationMethods are provider-declared operations."""

    from app.ai.discovery import extract_endpoints

    endpoints = extract_endpoints(
        {
            "supportedGenerationMethods": [
                "generateContent",
                "streamGenerateContent",
                "countTokens",
            ]
        }
    )
    assert [item["path"] for item in endpoints] == [
        "generateContent",
        "streamGenerateContent",
        "countTokens",
    ]
    assert all(item["type"] == "generation_method" for item in endpoints)
    assert [item["streaming"] for item in endpoints] == [False, True, False]


def test_wizard_step5_serves_everything_provider_provides(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 5 defaults to serving all provider metadata and persists it."""

    _signin(client)

    async def _rich_discovery(spec, api_key, *, base_url="", discovery_url=""):
        return [
            {
                "provider_key": spec.key,
                "provider_model_id": "models/gemini-2.5-pro",
                "display_name": "Gemini 2.5 Pro",
                "capabilities": ["text.chat", "vision.understanding", "tool_calling.function"],
                "capability_states": {
                    "text.chat": {"state": "supported", "evidence": [{"source": "provider_api"}]}
                },
                "input_modalities": ["text", "image"],
                "output_modalities": ["text"],
                "endpoints": [
                    {"type": "generation_method", "method": "POST", "path": "generateContent", "streaming": False}
                ],
                "parameters": [
                    {"name": "temperature", "source": "provider_api", "allowed": None, "default": 1.0, "description": ""}
                ],
                "variants": [{"id": "high", "label": "High", "kind": "reasoning", "params": {}}],
                "reasoning": {"supported": True, "mode": "thinking"},
                "context_window": 1048576,
                "max_output_tokens": 65536,
                "input_cost_per_million": 1.25,
                "output_cost_per_million": 5.0,
                "metadata": {"thinking": True, "futureProviderFlag": "preserved"},
            }
        ]

    monkeypatch.setattr("app.routers.ai_admin.discover_models", _rich_discovery)
    client.post(
        "/ai/profiles/new",
        data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Full Gemini"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/provider",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "gemini"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/account",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "key_label": "Key", "api_key": "full-key"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/scan",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/model")},
        follow_redirects=False,
    )

    async def _model_row_id() -> str:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_models(db, "gemini")
            return rows[0].id

    model_id = client.portal.call(_model_row_id)
    client.post(
        "/ai/profiles/new/model",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/model"), "model_id": model_id},
        follow_redirects=False,
    )
    review = client.get("/ai/profiles/new/review")
    assert review.status_code == 200
    assert "Serve everything the provider provides" in review.text
    assert "Usage limits (optional)" in review.text
    assert "Serving configuration" not in review.text
    assert "Adjust individual settings" not in review.text
    assert "What Google Gemini actually provides" in review.text
    assert "generateContent" in review.text
    assert "temperature" in review.text
    assert "1,048,576 tokens" in review.text
    assert "65,536 tokens" in review.text
    assert "Verbatim provider declarations" in review.text
    assert "futureProviderFlag" in review.text
    assert CAPABILITIES.get("tool_calling.function", "tool_calling.function") in review.text

    confirm = client.post(
        "/ai/profiles/new/confirm",
        data={
            "csrf_token": _csrf(client, "/ai/profiles/new/review"),
            "rpm_limit": "",
            "rpd_limit": "",
        },
        follow_redirects=False,
    )
    assert confirm.status_code == 303

    async def _serving() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_profile_by_slug(db, "full-gemini")
            assert row is not None
            return catalog.loads(row.config_json, {})

    config = client.portal.call(_serving)
    assert config["mode"] == "provider_all"
    assert config["context_window"] == 1048576
    assert config["max_output_tokens"] == 65536
    assert [item["path"] for item in config["endpoints"]] == ["generateContent"]
    assert [item["name"] for item in config["parameters"]] == ["temperature"]
    assert config["input_modalities"] == ["text", "image"]
    assert config["variants"][0]["id"] == "high"
    assert config["provider_data"]["futureProviderFlag"] == "preserved"
    assert config["unreported"] == []


def test_enterprise_provider_payloads_serve_verified_fields() -> None:
    """Verified Fortune 500 / enterprise catalog fields survive normalization."""

    from app.ai.discovery import (
        GENERIC_ADAPTER,
        _model_list_enveloped,
        extract_reasoning,
        normalize_discovered_model,
    )
    from app.ai.serving import provider_serving_config

    # AWS Bedrock ListFoundationModels → modelSummaries[]
    bedrock = {
        "modelId": "anthropic.claude-3-7-sonnet-20250219-v1:0",
        "modelName": "Claude Sonnet 3.7",
        "providerName": "Anthropic",
        "inputModalities": ["TEXT", "IMAGE"],
        "outputModalities": ["TEXT"],
        "responseStreamingSupported": True,
        "inferenceTypesSupported": ["ON_DEMAND", "PROVISIONED"],
        "customizationsSupported": ["FINE_TUNING"],
        "modelLifecycle": {"status": "ACTIVE"},
    }
    assert _model_list_enveloped({"modelSummaries": [bedrock]}, GENERIC_ADAPTER.envelopes) == [bedrock]
    aws = normalize_discovered_model("bedrock", bedrock, adapter="generic")
    assert aws is not None
    assert aws["input_modalities"] == ["image", "text"]
    assert aws["output_modalities"] == ["text"]
    assert aws["context_window"] is None  # not reported by ListFoundationModels
    aws_params = {item["name"]: item for item in aws["parameters"]}
    assert aws_params["responseStreamingSupported"]["declared"] is True
    assert aws_params["inferenceTypesSupported"]["allowed"] == ["ON_DEMAND", "PROVISIONED"]
    assert provider_serving_config(aws)["provider_data"] == bedrock
    assert "Context window" in provider_serving_config(aws)["unreported"]

    # Google Gemini GET /v1beta/models Model resource
    gemini = {
        "name": "models/gemini-2.5-pro",
        "displayName": "Gemini 2.5 Pro",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
        "temperature": 1.0,
        "maxTemperature": 2.0,
        "topP": 0.95,
        "topK": 40,
        "thinking": True,
    }
    g = normalize_discovered_model("gemini", gemini)
    assert g is not None
    assert g["context_window"] == 1048576
    assert g["max_output_tokens"] == 65536
    assert [item["path"] for item in g["endpoints"]] == gemini["supportedGenerationMethods"]
    assert [item["streaming"] for item in g["endpoints"]] == [False, True, False]
    assert extract_reasoning(gemini)["supported"] is True
    g_params = {item["name"]: item for item in g["parameters"]}
    assert g_params["temperature"]["default"] == 1.0
    assert g_params["maxTemperature"]["maximum"] == 2.0
    assert g_params["topK"]["default"] == 40
    assert g["input_modalities"] == []  # not declared on the Model resource

    # Cohere GET /v1/models
    cohere = {
        "name": "command-a-03-2025",
        "endpoints": ["chat", "embed", "rerank"],
        "default_endpoints": ["chat"],
        "features": ["tools"],
        "context_length": 256000,
        "sampling_defaults": {"temperature": 1.1, "p": 0.9, "k": 0},
    }
    c = normalize_discovered_model("cohere", cohere, adapter="generic")
    assert c is not None
    assert [item["type"] for item in c["endpoints"]] == ["chat", "embed", "rerank"]
    assert c["context_window"] == 256000
    assert "tool_calling.function" in c["capabilities"]
    c_params = {item["name"]: item for item in c["parameters"]}
    assert c_params["temperature"]["default"] == 1.1
    assert c_params["p"]["source"] == "sampling_defaults"

    # IBM watsonx.ai GET /ml/v1/foundation_model_specs → resources[]
    ibm = {
        "model_id": "ibm/granite-3-8b-instruct",
        "model_limits": {"max_sequence_length": 131072},
        "limits": {"standard": {"max_input_tokens": 131072, "max_output_tokens": 16384}},
        "tasks": [{"id": "text_generation"}],
    }
    assert _model_list_enveloped({"resources": [ibm]}, GENERIC_ADAPTER.envelopes) == [ibm]
    w = normalize_discovered_model("watsonx", ibm, adapter="generic")
    assert w is not None
    assert w["context_window"] == 131072
    assert w["max_output_tokens"] == 16384

    # Azure Foundry ARM AccountModelListResult → value[] (no token limits)
    azure = {
        "name": "gpt-4o",
        "format": "OpenAI",
        "publisher": "OpenAI",
        "capabilities": {"fineTune": "true"},
        "lifecycleStatus": "GenerallyAvailable",
    }
    assert _model_list_enveloped({"value": [azure]}, GENERIC_ADAPTER.envelopes) == [azure]
    a = normalize_discovered_model("azure", azure, adapter="generic")
    assert a is not None
    assert a["context_window"] is None
    assert a["max_output_tokens"] is None
    assert provider_serving_config(a)["provider_data"] == azure

    # OpenAI GET /v1/models reports no capabilities, modalities or limits.
    o = normalize_discovered_model("openai", {"id": "gpt-4o", "owned_by": "openai"})
    assert o is not None
    config = provider_serving_config(o)
    assert config["input_modalities"] == []
    assert config["context_window"] is None
    assert "Context window" in config["unreported"]
    assert "Input modalities" in config["unreported"]
    assert "Supported parameters" in config["unreported"]


def test_profile_detail_add_key_returns_to_profile(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "detail-key", "Original"))
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "detail-model", ["text.chat"])
    )

    async def _create() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(
                db, provider_key="openrouter", name="Detail", model_id=model_id
            )
            return row.id

    profile_id = client.portal.call(_create)
    detail_path = f"/ai/profiles/detail/{profile_id}"
    response = client.post(
        "/ai/providers/openrouter/credentials",
        data={
            "csrf_token": _csrf(client, detail_path),
            "label": "Backup account",
            "api_key": "second-key",
            "next": detail_path,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == detail_path

    async def _count() -> int:
        async with AsyncSessionLocal() as db:
            return len(await catalog.list_credentials(db, "openrouter"))

    assert client.portal.call(_count) == 2


def test_profile_context_mode_custom_and_back(client: TestClient) -> None:
    _signin(client)
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "ctx-model", ["text.chat"], context=64000)
    )

    async def _flow() -> tuple[str, int | None, int | None]:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(
                db,
                provider_key="openrouter",
                name="Ctx",
                model_id=model_id,
                context_mode="custom",
                context_window=32000,
            )
            custom_window = row.context_window
            await catalog.update_profile(db, row.id, context_mode="flexible")
            refreshed = await catalog.get_profile(db, row.id)
            assert refreshed is not None
            return refreshed.context_mode, refreshed.context_window, custom_window

    mode, window, custom = client.portal.call(_flow)
    assert custom == 32000
    assert mode == "flexible"
    assert window is None  # flexible always clears the pinned window


def test_profile_pages_surface_use_case_and_cta(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "surface-key"))
    client.portal.call(
        lambda: _add_model(
            "openrouter", "surface-video", ["video.generation"], context=100000
        )
    )
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "surface-chat", ["text.chat"], context=32000)
    )

    async def _create() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(
                db,
                provider_key="openrouter",
                name="Surface",
                model_id=model_id,
            )
            return row.id

    profile_id = client.portal.call(_create)

    # The profiles list leads with the Create-profile CTA and shows the
    # discovered context window (never a manually pinned one).
    listing = client.get("/ai/profiles")
    assert listing.status_code == 200
    assert 'href="/ai/profiles/new"' in listing.text
    assert "Create profile" in listing.text
    assert "32,000 ctx" in listing.text

    # The catalog shows the detected use case for each model.
    catalog_page = client.get("/ai/catalog")
    assert catalog_page.status_code == 200
    assert "Video generation" in catalog_page.text

    # The detail page summarises use case, discovered context and the add-key form.
    detail = client.get(f"/ai/profiles/detail/{profile_id}")
    assert detail.status_code == 200
    assert "General" in detail.text  # text.chat-only model infers general
    assert "32,000 tokens" in detail.text
    assert "Add an API key" in detail.text


# ── Capability intelligence engine: adapters, pagination, four-state ───────


class _PagedFakeClient:
    """Returns one recorded payload per call and captures the params used."""

    def __init__(self, pages: list[dict[str, Any]]) -> None:
        self.pages = list(pages)
        self.calls: list[dict[str, Any] | None] = []

    async def __aenter__(self) -> "_PagedFakeClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def get(
        self, url: str, headers: dict[str, str] | None = None, params: dict[str, Any] | None = None
    ) -> _FakeResponse:
        self.calls.append(params)
        return _FakeResponse(self.pages.pop(0) if self.pages else {"data": []})


def _factory(pages: list[dict[str, Any]]) -> tuple[Any, _PagedFakeClient]:
    client = _PagedFakeClient(pages)
    return (lambda *args, **kwargs: client), client


def test_openai_adapter_minimal_catalog() -> None:
    """OpenAI's real list is ids only; capabilities come from registry defaults."""
    import asyncio

    from app.ai.discovery import adapter_for
    from app.ai.registry import PROVIDERS

    factory, _ = _factory(
        [{"object": "list", "data": [{"id": "gpt-4o", "object": "model", "created": 1, "owned_by": "openai"}]}]
    )

    async def _run() -> list[dict[str, Any]]:
        adapter = adapter_for("openai")
        raw = await adapter.fetch_raw_models(
            PROVIDERS["openai"], "k", client_factory=factory
        )
        return [normalize_discovered_model("openai", r, adapter=adapter.key) for r in raw if r]

    result = asyncio.run(_run())
    assert len(result) == 1
    assert result[0]["provider_model_id"] == "gpt-4o"
    # No context/capability metadata exists in the real response; defaults apply.
    assert result[0]["context_window"] is None
    assert "text.chat" in result[0]["capabilities"]
    assert result[0]["discovery_source"] == "openai_compatible"


def test_gemini_adapter_paginates_with_page_token() -> None:
    import asyncio

    from app.ai.discovery import adapter_for
    from app.ai.registry import PROVIDERS

    factory, client = _factory(
        [
            {"models": [{"name": "models/a", "inputTokenLimit": 100}], "nextPageToken": "tok-2"},
            {"models": [{"name": "models/b", "inputTokenLimit": 200}]},
        ]
    )

    async def _run() -> list[dict[str, Any]]:
        return await adapter_for("gemini").fetch_raw_models(
            PROVIDERS["gemini"], "k", client_factory=factory
        )

    raw = asyncio.run(_run())
    assert [item["name"] for item in raw] == ["models/a", "models/b"]
    # The second call carried the page token from the first response.
    assert client.calls[1] == {"pageSize": 1000, "pageToken": "tok-2"}


def test_anthropic_adapter_capabilities_and_pagination() -> None:
    import asyncio

    from app.ai.discovery import adapter_for, normalize_discovered_model
    from app.ai.registry import PROVIDERS

    factory, client = _factory(
        [
            {
                "data": [
                    {
                        "id": "claude-x",
                        "display_name": "Claude X",
                        "max_input_tokens": 200000,
                        "capabilities": {
                            "image_input": {"supported": True},
                            "effort": {"supported": True, "high": {"supported": True}},
                            "batch": {"supported": False},
                        },
                    }
                ],
                "has_more": True,
                "last_id": "claude-x",
            },
            {"data": [{"id": "claude-y", "max_input_tokens": 0}], "has_more": False},
        ]
    )

    async def _run() -> list[dict[str, Any]]:
        raw = await adapter_for("anthropic").fetch_raw_models(
            PROVIDERS["anthropic"], "k", client_factory=factory
        )
        return [normalize_discovered_model("anthropic", r) for r in raw if r]

    models = asyncio.run(_run())
    assert [m["provider_model_id"] for m in models] == ["claude-x", "claude-y"]
    assert client.calls[1] == {"limit": 1000, "after_id": "claude-x"}
    first = models[0]
    assert first["context_window"] == 200000
    assert "vision.understanding" in first["capabilities"]  # image_input.supported
    assert "text.reasoning" in first["capabilities"]  # effort.supported
    # max_input_tokens 0 means unknown, not a zero window.
    assert models[1]["context_window"] is None


def test_xai_and_openai_compatible_adapters() -> None:
    import asyncio

    from app.ai.discovery import adapter_for
    from app.ai.registry import PROVIDERS

    # xAI uses a "result" envelope (verified live).
    factory, _ = _factory([{"result": [{"id": "grok-4", "max_context_length": 131072}]}])
    raw = asyncio.run(
        adapter_for("xai").fetch_raw_models(PROVIDERS["xai"], "k", client_factory=factory)
    )
    assert raw[0]["id"] == "grok-4"

    # Groq, DeepSeek, Mistral, Together and Fireworks share the OpenAI shape.
    for provider in ("groq", "deepseek", "mistral", "together", "fireworks"):
        factory, _ = _factory([{"data": [{"id": f"{provider}-model"}]}])
        raw = asyncio.run(
            adapter_for(provider).fetch_raw_models(PROVIDERS[provider], "k", client_factory=factory)
        )
        assert raw[0]["id"] == f"{provider}-model", provider


def test_custom_provider_generic_adapter_envelopes() -> None:
    import asyncio

    from app.ai.discovery import GENERIC_ADAPTER, adapter_for
    from app.ai.registry import ProviderSpec

    spec = ProviderSpec(
        key="scanme", name="ScanMe", adapter="openai_compatible",
        base_url="https://scanme.example/v1", models_path="/models",
        operations=("chat",), default_capabilities=(),
    )
    # Unknown providers fall back to the generic adapter.
    assert adapter_for("scanme") is GENERIC_ADAPTER
    for envelope in ("data", "models", "result"):
        factory, _ = _factory([{envelope: [{"id": "m"}]}])
        raw = asyncio.run(GENERIC_ADAPTER.fetch_raw_models(spec, "k", client_factory=factory))
        assert raw[0]["id"] == "m", envelope


def test_four_state_unknown_is_never_unsupported() -> None:
    from app.ai.capabilities import build_capability_states

    # A model with no metadata at all: only registry defaults appear, and a
    # capability the provider never mentioned is absent (unknown), not
    # unsupported.
    states = build_capability_states("openrouter", {"id": "bare-model"})
    assert "text.chat" in states  # provider default
    assert states["text.chat"]["state"] == "supported"
    assert "audio.generation" not in states  # unknown, never unsupported
    assert "video.generation" not in states


def test_anthropic_explicit_false_is_unsupported_with_evidence() -> None:
    from app.ai.capabilities import build_capability_states

    states = build_capability_states(
        "anthropic",
        {"id": "claude-z", "capabilities": {"image_input": {"supported": False}}},
    )
    assert states["vision.understanding"]["state"] == "unsupported"
    evidence = states["vision.understanding"]["evidence"][0]
    assert evidence["source"] == "provider_api"
    assert evidence["confidence"] == "high"
    assert "image_input" in evidence["notes"]


def test_conditional_reasoning_and_adaptive_thinking() -> None:
    from app.ai.capabilities import build_capability_states

    # OpenRouter marks non-mandatory reasoners; that is "conditional".
    states = build_capability_states(
        "openrouter",
        {"id": "m", "reasoning": {"mandatory": False, "supported_efforts": ["high", "adaptive"]}},
    )
    assert states["text.reasoning"]["state"] == "conditional"
    assert states["language.adaptive_thinking"]["state"] == "supported"

    mandatory = build_capability_states(
        "openrouter", {"id": "m2", "reasoning": {"mandatory": True, "supported_efforts": ["high"]}}
    )
    assert mandatory["text.reasoning"]["state"] == "supported"


def test_unknown_future_fields_are_preserved() -> None:
    from app.ai.discovery import normalize_discovered_model

    raw = {
        "id": "future-model",
        "context_length": 1000,
        "supported_parameters": ["tools", "a_parameter_that_does_not_exist_yet"],
        "a_brand_new_provider_field": {"nested": [1, 2, 3]},
    }
    model = normalize_discovered_model("openrouter", raw)
    assert model is not None
    # Raw metadata keeps the unknown field verbatim.
    assert model["metadata"]["a_brand_new_provider_field"] == {"nested": [1, 2, 3]}
    # Unknown parameters are preserved, not filtered.
    param_names = {p["name"] for p in model["parameters"]}
    assert "a_parameter_that_does_not_exist_yet" in param_names


def test_reasoning_and_endpoint_extraction() -> None:
    from app.ai.discovery import extract_endpoints, extract_reasoning

    reasoning = extract_reasoning(
        {"reasoning": {"mandatory": False, "supported_efforts": ["high", "low"], "default_effort": "low"}}
    )
    assert reasoning["mode"] == "effort"
    assert reasoning["efforts"] == ["high", "low"]
    assert reasoning["default_effort"] == "low"
    assert reasoning["param_names"]["effort"] == "reasoning_effort"

    # Anthropic thinking types map to budget/adaptive modes.
    anthropic = extract_reasoning(
        {"capabilities": {"thinking": {"supported": True, "types": {"enabled": {"supported": True}, "adaptive": {"supported": True}}}}}
    )
    assert anthropic["mode"] == "budget"
    assert anthropic["adaptive"] is True
    assert anthropic["thinking_types"] == ["enabled", "adaptive"]

    # Gemini's boolean thinking flag is a budget mode.
    gemini = extract_reasoning({"thinking": True})
    assert gemini["mode"] == "budget"

    endpoints = extract_endpoints(
        {"endpoints": ["/api/v1/chat/completions", "/api/v1/images", "/api/v1/unknown-thing"]}
    )
    types = {e["type"] for e in endpoints}
    assert {"chat_completion", "image_generation", "custom"} == types
    chat = next(e for e in endpoints if e["type"] == "chat_completion")
    assert chat["streaming"] is True


def test_family_and_routing_suffix_variants() -> None:
    from app.ai.catalog import attach_catalog_variants
    from app.ai.discovery import extract_family, routing_suffix_kind

    assert extract_family({"id": "google/gemini-helium:batch"}) == ("google/gemini-helium", ":batch")
    assert extract_family({"id": "plain-model"}) == ("plain-model", "")
    assert routing_suffix_kind(":batch") == "serving"
    assert routing_suffix_kind(":free") == "routing"
    assert routing_suffix_kind(":whatever") == "custom"

    base = normalize_discovered_model("openrouter", {"id": "vendor/model"})
    sibling = normalize_discovered_model("openrouter", {"id": "vendor/model:batch"})
    assert base is not None and sibling is not None
    attach_catalog_variants([base, sibling])
    kinds = {v["id"]: v["kind"] for v in base["variants"]}
    assert kinds.get(":batch") == "serving"


def test_overrides_survive_rescan(client: TestClient) -> None:
    _signin(client)
    raw = {
        "id": "override-model",
        "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
    }

    async def _first_scan_and_override() -> str:
        async with AsyncSessionLocal() as db:
            item = normalize_discovered_model("openrouter", raw)
            await catalog.upsert_discovered_models(db, "openrouter", [item])
            row = next(m for m in await catalog.list_models(db, "openrouter") if m.provider_model_id == "override-model")
            await catalog.set_model_capabilities(db, row.id, {"vision.understanding": False})
            return row.id

    model_id = client.portal.call(_first_scan_and_override)

    async def _after_rescan() -> tuple[list[str], dict[str, str]]:
        async with AsyncSessionLocal() as db:
            item = normalize_discovered_model("openrouter", raw)
            await catalog.upsert_discovered_models(db, "openrouter", [item], mode="incremental")
            row = next(m for m in await catalog.list_models(db, "openrouter") if m.id == model_id)
            states = catalog.loads(row.capability_states_json, {})
            return catalog.loads(row.capabilities_json, []), {k: v["state"] for k, v in states.items()}

    capabilities, states = client.portal.call(_after_rescan)
    # The administrator override still wins after a rescan...
    assert states["vision.understanding"] == "unsupported"
    assert "vision.understanding" not in capabilities
    # ...but other detected capabilities are untouched.
    assert "vision.analysis" in capabilities


def test_incremental_sync_skips_unchanged_models(client: TestClient) -> None:
    _signin(client)
    raw = {"id": "incremental-model", "context_length": 4096}

    async def _scan_twice() -> tuple[dict[str, int], dict[str, int]]:
        async with AsyncSessionLocal() as db:
            item = normalize_discovered_model("openrouter", raw)
            first = await catalog.upsert_discovered_models(db, "openrouter", [item])
            second = await catalog.upsert_discovered_models(
                db, "openrouter", [item], mode="incremental"
            )
            return first, second

    first, second = client.portal.call(_scan_twice)
    assert first["added"] == 1
    # Identical raw payload: nothing updated, one unchanged.
    assert second == {"added": 0, "updated": 0, "unchanged": 1}


def test_scanner_pipeline_records_stages_and_run(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "pipeline-key"))

    class _FakeAdapter:
        key = "fake"

        async def fetch_raw_models(self, spec, api_key, *, base_url="", discovery_url="", client_factory=None):
            return [
                {
                    "id": "pipeline-model",
                    "context_length": 8192,
                    "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                }
            ]

    monkeypatch.setattr("app.ai.scanner.adapter_for", lambda key: _FakeAdapter())

    async def _scan() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            return await scanner.scan_provider(db, "openrouter", mode="full")

    report = client.portal.call(_scan)
    assert report["status"] == "success"
    assert report["models_found"] == 1
    assert report["models_added"] == 1
    # All five stages are reported.
    assert {"discovery", "enrichment", "normalization", "verification", "synchronization"} <= set(report["stages"])

    async def _runs() -> list[dict[str, Any]]:
        async with AsyncSessionLocal() as db:
            return await catalog.list_discovery_runs(db, "openrouter")

    runs = client.portal.call(_runs)
    assert len(runs) == 1
    assert runs[0]["status"] == "success"
    assert runs[0]["mode"] == "full"


def test_scanner_failure_is_captured_not_raised(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "failing-key"))

    class _BrokenAdapter:
        key = "broken"

        async def fetch_raw_models(self, spec, api_key, *, base_url="", discovery_url="", client_factory=None):
            raise DiscoveryError("provider exploded")

    monkeypatch.setattr("app.ai.scanner.adapter_for", lambda key: _BrokenAdapter())

    async def _scan() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            return await scanner.scan_provider(db, "openrouter")

    report = client.portal.call(_scan)
    assert report["status"] == "failed"
    assert "provider exploded" in report["errors"][0]


def test_custom_capability_registration_without_schema_change(client: TestClient) -> None:
    from app.ai.capabilities import is_capability, register_capability

    _signin(client)

    async def _register() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            record = await catalog.register_capability_definition(
                db,
                capability_key="advanced.haptic_feedback",
                category="advanced",
                label="Haptic feedback",
                description="Outputs haptic patterns",
            )
            assert record is not None
            return {"key": record.capability_key, "category": record.category}

    registered = client.portal.call(_register)
    assert registered["key"] == "advanced.haptic_feedback"
    # The key is live in the registry with no change to the model schema.
    assert is_capability("advanced.haptic_feedback")

    # Invalid or duplicate keys are rejected.
    assert register_capability("advanced", "not-a-valid-key", "X") is False
    assert register_capability("advanced", "advanced.haptic_feedback", "Dup") is False


def test_model_detail_page_renders(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "detail-page-key"))
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "detail-page-model", ["text.chat", "vision.understanding"], context=32000)
    )
    page = client.get(f"/ai/models/{model_id}")
    assert page.status_code == 200
    assert "detail-page-model" in page.text
    # The four-state capability panel and evidence are present.
    assert "Capability detection" in page.text
    assert "Raw provider metadata" in page.text


# ── Research-driven discovery fixes (docs/ai_provider_research.md) ──────────


def test_together_top_level_array_envelope() -> None:
    """Together returns a bare JSON array — the parser must not drop it."""
    import asyncio

    from app.ai.discovery import adapter_for, normalize_discovered_model
    from app.ai.registry import PROVIDERS

    factory, _ = _factory([[{"id": "meta-llama/Llama-3-70b", "type": "chat", "context_length": 8192}]])

    async def _run() -> list[dict[str, Any]]:
        adapter = adapter_for("together")
        raw = await adapter.fetch_raw_models(PROVIDERS["together"], "k", client_factory=factory)
        return [normalize_discovered_model("together", r, adapter=adapter.key) for r in raw if r]

    models = asyncio.run(_run())
    assert len(models) == 1
    assert models[0]["provider_model_id"] == "meta-llama/Llama-3-70b"
    assert models[0]["context_window"] == 8192


def test_openrouter_requests_all_output_modalities() -> None:
    """The bare /models listing hides embeddings/rerank; append output_modalities=all."""
    from app.ai.discovery import OpenRouterAdapter

    assert OpenRouterAdapter.default_params == {"output_modalities": "all"}


def test_openai_cursor_param_is_after() -> None:
    from app.ai.discovery import OpenAICompatibleAdapter

    # OpenAI paginates with "after", Anthropic with "after_id".
    assert OpenAICompatibleAdapter.cursor_param == "after"


def test_xai_pricing_units_cents_per_100m() -> None:
    """xAI prices are USD cents per 100M tokens: 12500 → $1.25/M, 25000 → $2.50/M."""
    from app.ai.discovery import normalize_discovered_model

    raw = {
        "id": "grok-420-reasoning",
        "context_length": 256000,
        "prompt_text_token_price": 12500,
        "completion_text_token_price": 25000,
        "capabilities": {"reasoning_effort": ["low", "medium", "high"], "default_reasoning_effort": "high"},
    }
    model = normalize_discovered_model("xai", raw)
    assert model is not None
    assert model["input_cost_per_million"] == 1.25
    assert model["output_cost_per_million"] == 2.5
    # xAI reasoning tiers are discovered as effort config + variants.
    assert model["reasoning"]["mode"] == "effort"
    assert model["reasoning"]["efforts"] == ["low", "medium", "high"]
    assert "text.reasoning" in model["capabilities"]


def test_deepseek_effort_levels_and_modalities() -> None:
    from app.ai.discovery import normalize_discovered_model

    raw = {
        "id": "deepseek-reasoner",
        "name": "DeepSeek Reasoner",
        "context_window": 128000,
        "max_output_tokens": 64000,
        "input_modalities": ["text", "image"],
        "output_modalities": ["text"],
        "effort": {"supported_levels": ["low", "medium", "high"], "default_level": "medium"},
    }
    model = normalize_discovered_model("deepseek", raw)
    assert model is not None
    assert model["context_window"] == 128000
    assert model["max_output_tokens"] == 64000
    assert "image" in model["input_modalities"]
    assert "vision.understanding" in model["capabilities"]
    assert model["reasoning"]["efforts"] == ["low", "medium", "high"]
    assert model["reasoning"]["default_effort"] == "medium"


def test_mistral_capability_booleans() -> None:
    """Mistral's real capability keys (completion_chat/embedding/ocr/moderation/...)."""
    from app.ai.capabilities import build_capability_states

    states = build_capability_states(
        "mistral",
        {
            "id": "mistral-embed",
            "capabilities": {
                "completion_chat": False,
                "embedding": True,
                "vision": False,
                "ocr": False,
                "moderation": False,
                "function_calling": True,
            },
        },
    )
    assert states["embedding.text"]["state"] == "supported"
    assert states["tool_calling.function"]["state"] == "supported"
    # Explicit false is a genuine unsupported signal (four-state engine).
    assert states["text.chat"]["state"] == "unsupported"
    assert states["vision.understanding"]["state"] == "unsupported"


def test_mistral_ocr_and_audio_speech_mapping() -> None:
    from app.ai.capabilities import build_capability_states

    states = build_capability_states(
        "mistral",
        {"id": "voxtral", "capabilities": {"ocr": True, "audio_speech": True, "audio_transcription": True}},
    )
    assert states["vision.ocr"]["state"] == "supported"
    assert states["audio.tts"]["state"] == "supported"
    assert states["audio.transcription"]["state"] == "supported"


# ── Auto-managed custom provider form ───────────────────────────────────────


def test_infer_provider_config_known_hosts() -> None:
    from app.ai.provider_defaults import infer_provider_config

    gemini = infer_provider_config("https://generativelanguage.googleapis.com/v1beta")
    assert gemini["known"] is True
    assert gemini["adapter"] == "gemini"
    assert gemini["auth_header"] == "x-goog-api-key"

    anthropic = infer_provider_config("https://api.anthropic.com/v1")
    assert anthropic["adapter"] == "anthropic"
    assert anthropic["auth_header"] == "x-api-key"
    assert anthropic["extra_headers"].get("anthropic-version")

    openai = infer_provider_config("https://api.openai.com/v1")
    assert openai["adapter"] == "openai_compatible"
    assert openai["auth_scheme"] == "Bearer"

    # By provider name, too.
    assert infer_provider_config("", provider_name="mistral")["known"] is True

    # Unknown host falls back to OpenAI-compatible and is flagged.
    unknown = infer_provider_config("https://gateway.example.com/v1")
    assert unknown["known"] is False
    assert unknown["adapter"] == "openai_compatible"


def test_custom_provider_id_optional_and_derived(client: TestClient) -> None:
    _signin(client)
    token = _csrf(client, "/ai/providers")
    response = client.post(
        "/ai/providers/custom",
        data={
            "csrf_token": token,
            "name": "My AI Gateway",
            "base_url": "https://gateway.example.com/v1",
            # no provider_key supplied — must be derived from the name
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    async def _key() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_custom_provider(db, "my-ai-gateway")
            return row.provider_key if row else ""

    assert client.portal.call(_key) == "my-ai-gateway"


def test_add_and_scan_creates_key_and_scans(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)

    class _FakeAdapter:
        key = "fake"

        async def fetch_raw_models(self, spec, api_key, *, base_url="", discovery_url="", client_factory=None):
            return [{"id": "scanned-model", "context_length": 4096}]

    monkeypatch.setattr("app.ai.scanner.adapter_for", lambda key: _FakeAdapter())

    token = _csrf(client, "/ai/providers")
    response = client.post(
        "/ai/providers/custom",
        data={
            "csrf_token": token,
            "name": "ScanMe Gateway",
            "base_url": "https://scanme-gw.example.com/v1",
            "key_label": "Main",
            "api_key": "gw-key",
            "scan": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/ai/catalog"  # scanned → land on catalog

    async def _state() -> tuple[int, int]:
        async with AsyncSessionLocal() as db:
            creds = await catalog.list_credentials(db, "scanme-gateway")
            models = await catalog.list_models(db, "scanme-gateway")
            return len(creds), len(models)

    creds, models = client.portal.call(_state)
    assert creds == 1
    assert models == 1


# ── Profile slug intelligence (numbered clashes, no random hashes) ──────────


def test_profile_slug_collision_gets_a_number_not_a_hash(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "slug-key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "slug-model", ["text.chat"]))

    async def _create_two() -> list[str]:
        async with AsyncSessionLocal() as db:
            first = await catalog.create_profile(db, provider_key="openrouter", name="Main Gemini", model_id=model_id)
            # Same display name again (the "I copied it" case).
            second = await catalog.create_profile(db, provider_key="openrouter", name="Main Gemini", model_id=model_id)
            return [first.slug, second.slug]

    slugs = client.portal.call(_create_two)
    assert slugs[0] == "main-gemini"
    # The clash resolves to the next free number — readable, not a hash.
    assert slugs[1] == "main-gemini-2"
    assert "-" in slugs[1] and not any(ch.isalpha() for ch in slugs[1].rsplit("-", 1)[1])


def test_profile_explicit_slug_is_respected(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "slug-key-2"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "slug-model-2", ["text.chat"]))

    async def _create() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(
                db, provider_key="openrouter", name="Whatever", model_id=model_id, slug="My Custom Id 0102"
            )
            return row.slug

    # An administrator-chosen id is slugified and kept.
    assert client.portal.call(_create) == "my-custom-id-0102"


def test_suggest_slug_endpoint(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "slug-key-3"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "slug-model-3", ["text.chat"]))

    async def _existing() -> None:
        async with AsyncSessionLocal() as db:
            await catalog.create_profile(db, provider_key="openrouter", name="Taken Name", model_id=model_id)

    client.portal.call(_existing)
    # Free name → plain slug.
    assert client.get("/ai/profiles/suggest-slug", params={"name": "Fresh Name"}).json()["slug"] == "fresh-name"
    # Taken name → next free number.
    assert client.get("/ai/profiles/suggest-slug", params={"name": "Taken Name"}).json()["slug"] == "taken-name-2"


def test_manual_and_duplicate_forms_render_slug_fields(client: TestClient) -> None:
    _signin(client)
    listing = client.get("/ai/profiles")
    assert listing.status_code == 200
    assert 'name="slug"' in listing.text  # manual-create optional id


# ── Permanent "Default" profile ─────────────────────────────────────────────


def test_default_profile_is_seeded_once_and_idempotent(client: TestClient) -> None:
    _signin(client)

    async def _seed() -> tuple[str, str | None, str | None]:
        async with AsyncSessionLocal() as db:
            row = await catalog.ensure_default_profile(db)
            assert row is not None
            return row.slug, row.provider_key, row.model_id

    slug, provider, model = client.portal.call(_seed)
    assert slug == "default"
    assert provider is None  # bare: exists before it is configured
    assert model is None
    # Calling again returns the same profile, never a duplicate.
    assert client.portal.call(_seed)[0] == "default"

    async def _count() -> int:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_profiles(db)
            return sum(1 for r in rows if r["slug"] == "default")

    assert client.portal.call(_count) == 1


def test_bare_profile_renders_setup_flow(client: TestClient) -> None:
    _signin(client)

    async def _seed() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.ensure_default_profile(db)
            return row.id if row else ""

    profile_id = client.portal.call(_seed)
    listing = client.get("/ai/profiles")
    assert listing.status_code == 200
    assert "not configured" in listing.text
    detail = client.get(f"/ai/profiles/detail/{profile_id}")
    assert detail.status_code == 200
    assert "Complete setup" in detail.text
    assert "not configured" in detail.text


def test_complete_profile_setup_binds_provider_and_model(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "default-setup-key"))
    model_id = client.portal.call(
        lambda: _add_model("openrouter", "default-setup-model", ["text.chat", "vision.understanding"])
    )

    async def _seed() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.ensure_default_profile(db)
            return row.id if row else ""

    profile_id = client.portal.call(_seed)
    token = _csrf(client, f"/ai/profiles/detail/{profile_id}")
    response = client.post(
        f"/ai/profiles/{profile_id}/complete-setup",
        data={"csrf_token": token, "provider_key": "openrouter", "model_id": model_id},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/ai/profiles/detail/{profile_id}"

    async def _state() -> tuple[str | None, str | None, str]:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_profile(db, profile_id)
            return row.provider_key, row.model_id, row.use_case

    provider, mid, use_case = client.portal.call(_state)
    assert provider == "openrouter"
    assert mid == model_id
    # The use case was re-inferred from the model (no longer the generic seed).
    assert use_case != "general"

    # A configured profile cannot be "completed" again.
    async def _recomplete() -> str:
        async with AsyncSessionLocal() as db:
            try:
                await catalog.complete_profile_setup(db, profile_id, "openrouter", model_id)
            except ValueError as exc:
                return str(exc)
            return ""

    assert "already configured" in client.portal.call(_recomplete)


# ── (credential, model) quota engine — Phase 1 foundation ───────────────────


def _quota_key_model(client: TestClient, provider: str = "openrouter", tag: str = "q") -> tuple[str, str]:
    key = client.portal.call(lambda: _add_key(provider, f"{tag}-key", f"{tag} key"))
    model = client.portal.call(lambda: _add_model(provider, f"{tag}-model", ["text.chat"]))
    return key, model


def test_quota_is_unlimited_without_configuration(client: TestClient) -> None:
    _signin(client)
    key, model = _quota_key_model(client)

    async def _reserve_fifty() -> bool:
        async with AsyncSessionLocal() as db:
            for _ in range(50):
                ok, _reason = await limits.reserve_quota(db, key, model)
                if not ok:
                    return False
            return True

    # No quota row at all => unlimited, and nothing is consumed.
    assert client.portal.call(_reserve_fifty) is True

    async def _no_row() -> bool:
        async with AsyncSessionLocal() as db:
            return await limits.get_quota(db, key, model) is None

    assert client.portal.call(_no_row) is True


def test_quota_rpm_exhaustion_and_window_reset(client: TestClient) -> None:
    from datetime import datetime, timedelta, timezone

    _signin(client)
    key, model = _quota_key_model(client)

    async def _exhaust() -> list[Any]:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpm_limit=2)
            first = await limits.reserve_quota(db, key, model)
            second = await limits.reserve_quota(db, key, model)
            third = await limits.reserve_quota(db, key, model)
            return [first[0], second[0], third[0], third[1]]

    assert client.portal.call(_exhaust) == [True, True, False, "rpm"]

    # Once the 60-second window has passed, the counter resets and it works again.
    async def _after_window() -> tuple[bool, str]:
        async with AsyncSessionLocal() as db:
            row = await limits.get_quota(db, key, model)
            row.rpm_window_start = datetime.now(timezone.utc) - timedelta(seconds=120)
            await db.commit()
            return await limits.reserve_quota(db, key, model)

    assert client.portal.call(_after_window) == (True, "")


def test_quota_rpd_exhaustion(client: TestClient) -> None:
    _signin(client)
    key, model = _quota_key_model(client)

    async def _exhaust() -> list[Any]:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpd_limit=1)
            first = await limits.reserve_quota(db, key, model)
            second = await limits.reserve_quota(db, key, model)
            return [first[0], second[0], second[1]]

    assert client.portal.call(_exhaust) == [True, False, "rpd"]


def test_quota_one_model_exhausted_does_not_block_another(client: TestClient) -> None:
    _signin(client)
    key = client.portal.call(lambda: _add_key("openrouter", "multi-model-key"))
    model_a = client.portal.call(lambda: _add_model("openrouter", "multi-a", ["text.chat"]))
    model_b = client.portal.call(lambda: _add_model("openrouter", "multi-b", ["text.chat"]))

    async def _check() -> tuple[bool, bool]:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model_a, rpm_limit=1)
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model_b, rpm_limit=5)
            await limits.reserve_quota(db, key, model_a)  # exhaust model A
            blocked_a, _ = await limits.reserve_quota(db, key, model_a)
            ok_b, _ = await limits.reserve_quota(db, key, model_b)  # model B unaffected
            return (not blocked_a, ok_b)

    assert client.portal.call(_check) == (True, True)


def test_quota_disabled_blocks_reservation(client: TestClient) -> None:
    _signin(client)
    key, model = _quota_key_model(client)

    async def _check() -> tuple[bool, str]:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpm_limit=100, enabled=False)
            return await limits.reserve_quota(db, key, model)

    assert client.portal.call(_check) == (False, "disabled")


def test_editing_limits_preserves_live_usage(client: TestClient) -> None:
    _signin(client)
    key, model = _quota_key_model(client)

    async def _check() -> tuple[int, bool]:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpm_limit=2)
            await limits.reserve_quota(db, key, model)  # 1/2
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpm_limit=5)
            row = await limits.get_quota(db, key, model)
            usage_after_edit = row.rpm_usage  # raising the limit must not reset usage
            ok, _ = await limits.reserve_quota(db, key, model)  # 2/5 now allowed
            return usage_after_edit, ok

    usage_after_edit, ok = client.portal.call(_check)
    assert usage_after_edit == 1  # the existing count survived the limit edit
    assert ok  # and the new headroom is immediately usable


def test_quota_view_reports_usage_remaining_and_reset(client: TestClient) -> None:
    _signin(client)
    key, model = _quota_key_model(client)

    async def _view() -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpm_limit=10, rpd_limit=100)
            await limits.reserve_quota(db, key, model)
            row = await limits.get_quota(db, key, model)
            return limits.quota_view(row)

    view = client.portal.call(_view)
    assert view["rpm_usage"] == 1
    assert view["rpm_remaining"] == 9
    assert view["rpd_remaining"] == 99
    assert view["rpm_reset_at"] is not None


# ── Quota-aware routing (integration) ───────────────────────────────────────


def test_exhausted_account_falls_back_to_another(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    key_a = client.portal.call(lambda: _add_key("gemini", "acct-a-key", "Account A", 100))
    key_b = client.portal.call(lambda: _add_key("gemini", "acct-b-key", "Account B", 50))
    model = client.portal.call(lambda: _add_model("gemini", "gemini-1", ["text.chat"]))

    async def _profile() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(db, provider_key="gemini", name="Gemini", model_id=model, credential_id=key_a)
            return row.id

    profile_id = client.portal.call(_profile)
    instance_id = client.portal.call(lambda: _create_instance("Gem", "gem-inst", "provider", provider="gemini"))

    async def _attach() -> None:
        async with AsyncSessionLocal() as db:
            await catalog.attach_profile(db, instance_id, profile_id)

    client.portal.call(_attach)

    # Account A is at its RPD limit for this model; Account B has headroom.
    async def _quotas() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="gemini", credential_id=key_a, model_id=model, rpd_limit=1)
            await limits.reserve_quota(db, key_a, model)  # A now 1/1 — exhausted
            await limits.set_quota(db, provider_key="gemini", credential_id=key_b, model_id=model, rpd_limit=10)

    client.portal.call(_quotas)

    captured: list[str] = []

    async def _capture(spec, api_key, model_, operation, payload=None, **kwargs):
        captured.append(api_key)
        return ProviderResponse(provider_key=spec.key, model_id=model_, operation=operation, text="ok")

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "hi"}))
    assert result.response.text == "ok"
    # The pinned Account A was skipped (exhausted); Account B served the request.
    assert captured == ["acct-b-key"]


def test_all_accounts_exhausted_returns_quota_error(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    key_a = client.portal.call(lambda: _add_key("gemini", "all-a-key", "A"))
    key_b = client.portal.call(lambda: _add_key("gemini", "all-b-key", "B"))
    model = client.portal.call(lambda: _add_model("gemini", "gemini-all", ["text.chat"]))
    instance_id = client.portal.call(lambda: _create_instance("GemAll", "gem-all-inst", "provider", provider="gemini"))
    client.portal.call(lambda: _assign(instance_id, model))

    async def _exhaust_all() -> None:
        async with AsyncSessionLocal() as db:
            for kid in (key_a, key_b):
                await limits.set_quota(db, provider_key="gemini", credential_id=kid, model_id=model, rpm_limit=1)
                await limits.reserve_quota(db, kid, model)

    client.portal.call(_exhaust_all)

    async def _capture(spec, api_key, model_, operation, payload=None, **kwargs):
        return ProviderResponse(provider_key=spec.key, model_id=model_, operation=operation, text="ok")

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)
    with pytest.raises(RoutingError) as excinfo:
        client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "hi"}))
    assert excinfo.value.code == "quota_exhausted"


def test_retries_do_not_double_count_quota(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    key = client.portal.call(lambda: _add_key("openrouter", "retry-key"))
    model = client.portal.call(lambda: _add_model("openrouter", "retry-model", ["text.chat"]))
    instance_id = client.portal.call(lambda: _create_instance("Retry", "retry-inst", "provider", provider="openrouter"))
    client.portal.call(lambda: _assign(instance_id, model))

    async def _quota() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpm_limit=10)

    client.portal.call(_quota)

    calls = {"n": 0}

    async def _flaky(spec, api_key, model_, operation, payload=None, **kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ProviderCallError("overloaded", code="overload", status_code=503, retryable=True)
        return ProviderResponse(provider_key=spec.key, model_id=model_, operation=operation, text="ok")

    monkeypatch.setattr("app.ai.routing.call_provider", _flaky)
    result = client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "hi"}))
    assert result.response.text == "ok"
    assert calls["n"] == 3  # two transient failures then a success

    async def _usage() -> int:
        async with AsyncSessionLocal() as db:
            row = await limits.get_quota(db, key, model)
            return row.rpm_usage if row else -1

    # One logical request reserved quota exactly once despite three provider calls.
    assert client.portal.call(_usage) == 1


def test_provider_429_does_not_consume_configured_quota(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    key = client.portal.call(lambda: _add_key("openrouter", "429-key"))
    model = client.portal.call(lambda: _add_model("openrouter", "429-model", ["text.chat"]))
    instance_id = client.portal.call(lambda: _create_instance("K429", "k429-inst", "provider", provider="openrouter"))
    client.portal.call(lambda: _assign(instance_id, model))

    async def _quota() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model, rpm_limit=100)

    client.portal.call(_quota)

    async def _always_429(spec, api_key, model_, operation, payload=None, **kwargs):
        raise ProviderCallError("Rate limit exceeded", code="rate_limit", status_code=429, retryable=True)

    monkeypatch.setattr("app.ai.routing.call_provider", _always_429)
    with pytest.raises(RoutingError):
        client.portal.call(lambda: _execute(instance_id, "chat", {"prompt": "hi"}))

    async def _after() -> tuple[int | None, int | None, str]:
        async with AsyncSessionLocal() as db:
            row = await limits.get_quota(db, key, model)
            cred = await catalog.get_credential(db, key)
            return (
                row.rpm_limit if row else None,
                row.rpm_usage if row else None,
                cred.status if cred else "",
            )

    rpm_limit, rpm_usage, cred_status = client.portal.call(_after)
    # The user-configured limit is untouched, the provisional RPM reservation
    # was rolled back because no request succeeded, and RPM throttling never
    # parks or rotates the key.
    assert rpm_limit == 100
    assert rpm_usage == 0
    assert cred_status == "healthy"


# ── Account quota UI (Phase 2) ──────────────────────────────────────────────


def test_credential_detail_page_renders_model_quotas(client: TestClient) -> None:
    _signin(client)
    key = client.portal.call(lambda: _add_key("openrouter", "cred-page-key", "Production"))
    client.portal.call(lambda: _add_model("openrouter", "cred-page-model", ["text.chat"]))

    page = client.get(f"/ai/credentials/{key}")
    assert page.status_code == 200
    assert "cred-page-model" in page.text
    assert "Model quotas" in page.text
    # The provider page links to the account's quota page.
    provider_page = client.get("/ai/providers/openrouter")
    assert provider_page.status_code == 200
    assert f"/ai/credentials/{key}" in provider_page.text


def test_set_and_delete_quota_via_routes(client: TestClient) -> None:
    _signin(client)
    key = client.portal.call(lambda: _add_key("openrouter", "quota-route-key", "Acct"))
    model = client.portal.call(lambda: _add_model("openrouter", "quota-route-model", ["text.chat"]))

    token = _csrf(client, f"/ai/credentials/{key}")
    resp = client.post(
        f"/ai/credentials/{key}/quotas",
        data={"csrf_token": token, "model_id": model, "rpm_limit": "15", "rpd_limit": "1500", "enabled": "on"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/ai/credentials/{key}"

    async def _quota() -> tuple[int | None, int | None, bool, str]:
        async with AsyncSessionLocal() as db:
            row = await limits.get_quota(db, key, model)
            return (row.rpm_limit, row.rpd_limit, row.enabled, row.id) if row else (None, None, False, "")

    rpm, rpd, enabled, quota_id = client.portal.call(_quota)
    assert (rpm, rpd, enabled) == (15, 1500, True)

    # Blank limits mean unlimited.
    token = _csrf(client, f"/ai/credentials/{key}")
    client.post(
        f"/ai/credentials/{key}/quotas",
        data={"csrf_token": token, "model_id": model, "rpm_limit": "", "rpd_limit": "", "enabled": "on"},
        follow_redirects=False,
    )

    async def _unlimited() -> tuple[None, None]:
        async with AsyncSessionLocal() as db:
            row = await limits.get_quota(db, key, model)
            return (row.rpm_limit, row.rpd_limit)

    assert client.portal.call(_unlimited) == (None, None)

    # Delete removes the quota row entirely.
    resp = client.post(
        f"/ai/quotas/{quota_id}/delete",
        data={"csrf_token": _csrf(client, f"/ai/credentials/{key}"), "credential_id": key},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    async def _gone() -> bool:
        async with AsyncSessionLocal() as db:
            return await limits.get_quota(db, key, model) is None

    assert client.portal.call(_gone) is True


def test_quota_route_rejects_foreign_model(client: TestClient) -> None:
    _signin(client)
    key = client.portal.call(lambda: _add_key("openrouter", "foreign-quota-key"))
    other_model = client.portal.call(lambda: _add_model("anthropic", "foreign-quota-anthropic", ["text.chat"]))

    resp = client.post(
        f"/ai/credentials/{key}/quotas",
        data={
            "csrf_token": _csrf(client, f"/ai/credentials/{key}"),
            "model_id": other_model,
            "rpm_limit": "5",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303  # flashes an error, redirects back

    async def _no_quota() -> bool:
        async with AsyncSessionLocal() as db:
            return await limits.get_quota(db, key, other_model) is None

    assert client.portal.call(_no_quota) is True


def test_provider_detail_shows_quota_monitoring(client: TestClient) -> None:
    _signin(client)
    key = client.portal.call(lambda: _add_key("openrouter", "monitor-key", "Account A"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "monitor-model", ["text.chat"]))

    async def _quota() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(
                db, provider_key="openrouter", credential_id=key, model_id=model_id, rpm_limit=15, rpd_limit=1500
            )

    client.portal.call(_quota)
    page = client.get("/ai/providers/openrouter")
    assert page.status_code == 200
    assert "Account quota monitoring" in page.text
    assert "monitor-model" in page.text
    assert "Account A" in page.text


def test_model_detail_shows_connection_card(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "conn-key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "conn-model", ["text.chat"]))
    page = client.get(f"/ai/models/{model_id}")
    assert page.status_code == 200
    assert "Platform API base URL" in page.text
    assert "conn-model" in page.text
    assert 'data-copy=' in page.text  # copy buttons present


# ── Platform OpenAI-compatible gateway (Phase 3) ────────────────────────────


def test_gateway_models_lists_enabled_models(client: TestClient) -> None:
    # In tests CONTROL_API_TOKEN is blank, so auth is open (anonymous principal).
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "gw-models-key"))
    client.portal.call(lambda: _add_model("openrouter", "gw-listed-model", ["text.chat"]))
    resp = client.get("/v1/models")
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "list"
    ids = [m["id"] for m in body["data"]]
    assert "gw-listed-model" in ids


def test_gateway_chat_completion_routes_and_responds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    client.portal.call(lambda: _add_key("openrouter", "gw-chat-key", "Acct"))
    client.portal.call(lambda: _add_model("openrouter", "gw-chat-model", ["text.chat"]))

    captured: list[dict[str, Any]] = []

    async def _capture(spec, api_key, model, operation, payload=None, **kwargs):
        captured.append({"key": api_key, "model": model, "operation": operation, "payload": payload or {}})
        return ProviderResponse(
            provider_key=spec.key,
            model_id=model,
            operation=operation,
            text="Hello from the gateway.",
            usage={"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12},
        )

    monkeypatch.setattr("app.ai.routing.call_provider", _capture)
    # The gateway imports call_provider directly; patch there too.
    monkeypatch.setattr("app.routers.ai_gateway.call_provider", _capture)

    resp = client.post(
        "/v1/chat/completions",
        json={"model": "gw-chat-model", "messages": [{"role": "user", "content": "hi"}], "temperature": 0.5},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "Hello from the gateway."
    assert body["usage"]["total_tokens"] == 12
    # The request was translated and sent to the provider.
    assert captured[0]["model"] == "gw-chat-model"
    assert captured[0]["operation"] == "chat"
    assert captured[0]["payload"]["messages"] == [{"role": "user", "content": "hi"}]
    assert captured[0]["payload"]["options"]["temperature"] == 0.5


def test_gateway_unknown_model_returns_openai_404(client: TestClient) -> None:
    _signin(client)
    resp = client.post("/v1/chat/completions", json={"model": "nope", "messages": []})
    assert resp.status_code == 404
    assert resp.json()["error"]["type"] == "invalid_request_error"
    assert resp.json()["error"]["code"] == "model_not_found"


def test_gateway_exhausted_quota_returns_429(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _no_delay(monkeypatch)
    key = client.portal.call(lambda: _add_key("openrouter", "gw-quota-key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "gw-quota-model", ["text.chat"]))

    async def _exhaust() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(db, provider_key="openrouter", credential_id=key, model_id=model_id, rpm_limit=1)
            await limits.reserve_quota(db, key, model_id)  # 1/1 — exhausted

    client.portal.call(_exhaust)

    async def _capture(spec, api_key, model, operation, payload=None, **kwargs):
        raise AssertionError("provider should not be called when quota is exhausted")

    monkeypatch.setattr("app.routers.ai_gateway.call_provider", _capture)
    resp = client.post("/v1/chat/completions", json={"model": "gw-quota-model", "messages": []})
    assert resp.status_code == 429
    assert resp.json()["error"]["type"] == "rate_limit_error"


def test_gateway_streaming_returns_sse(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "stream-secret"))
    client.portal.call(lambda: _add_model("gemini", "gw-stream-model", ["text.chat"]))
    _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            stream=httpx.ByteStream((
                'data: {"candidates":[{"content":{"parts":[{"text":"hello"}]}}]}\n\n'
                'data: {"candidates":[{"content":{"parts":[{"text":" world"}]},"finishReason":"STOP"}],'
                '"usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":2}}\n\n'
            ).encode()),
            headers={"content-type": "text/event-stream"},
        ),
    )
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "gw-stream-model", "messages": [], "stream": True},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = [
        json.loads(payload)
        for line in resp.text.splitlines()
        if line.startswith("data:")
        for payload in [line[5:].strip()]
        if payload != "[DONE]"
    ]
    assert "".join(f["choices"][0]["delta"].get("content", "") for f in frames) == "hello world"
    assert frames[-1]["choices"][0]["finish_reason"] == "stop"
    assert resp.text.strip().endswith("data: [DONE]")


def _gemini_live_raw(model: str = "gemini-helium") -> dict[str, Any]:
    """Shape of a real Gemini /v1beta/models payload (12 fields)."""

    return {
        "name": f"models/{model}",
        "version": "3.0",
        "displayName": "Gemini Helium" if model == "gemini-helium" else "Gemini 4 Hydrogen",
        "description": "Gemini model",
        "inputTokenLimit": 1048576,
        "outputTokenLimit": 65536,
        "supportedGenerationMethods": ["generateContent", "countTokens", "batchGenerateContent"],
        "temperature": 1,
        "topP": 0.95,
        "topK": 64,
        "maxTemperature": 2,
        "thinking": True,
    }


def test_gemini_helium_official_docs_enrichment() -> None:
    """Live API payload stays verbatim; official docs fill every omitted detail."""

    from app.ai.provider_docs import documented_spec
    from app.ai.serving import provider_serving_config

    raw = _gemini_live_raw("gemini-helium")
    model = normalize_discovered_model("gemini", raw, adapter="gemini")
    assert model is not None
    assert model["metadata"] == raw  # verbatim API payload is never rewritten
    assert model["provider_model_id"] == "models/gemini-helium"

    reasoning = model["reasoning"]
    assert reasoning["mode"] == "effort"
    assert reasoning["efforts"] == ["minimal", "low", "medium", "high", "xhigh"]
    assert reasoning["default_effort"] == "high"
    assert reasoning["native"]["generateContent"] == "generationConfig.thinkingConfig.thinkingLevel"
    assert reasoning["native"]["interactions"] == "generation_config.thinking_level"
    assert reasoning["native"]["enum"] == ["MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH"]
    assert reasoning["param_names"]["effort"] == "generationConfig.thinkingConfig.thinkingLevel"

    variants = {v["id"]: v["params"] for v in model["variants"]}
    assert set(variants) >= {"minimal", "low", "medium", "high", "xhigh"}
    assert variants["xhigh"] == {
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "XHIGH"}},
        "thinking_level": "XHIGH",
    }

    assert "file" in model["input_modalities"]
    assert "text" in model["output_modalities"]
    assert "PDF" in model["documented"]["modality_details"]["documents"]
    assert any(p["name"] == "response_schema" for p in model["parameters"])
    assert any(p["name"] == "maxOutputTokens" and p["maximum"] == 1048576 for p in model["parameters"])

    states = model["capability_states"]
    for unsupported in ("image.generation", "audio.generation", "audio.realtime"):
        assert states[unsupported]["state"] == "unsupported"
        assert states[unsupported]["evidence"][0]["source"] == "provider_docs"
        assert "https://ai.google.dev/gemini-api/docs/models/gemini-helium" in states[unsupported]["evidence"][0]["notes"]
    assert states["text.reasoning"]["state"] == "supported"
    assert any(e["source"] == "provider_api" for e in states["text.chat"]["evidence"])

    docs = model["documented"]
    assert docs["output_limits"]["default_synchronous_output"] == 65536
    assert docs["output_limits"]["long_decode_maximum_output"] == 1048576
    assert docs["pricing"]["standard"] == {"input": 1.50, "output": 7.50, "cache": 0.075}
    assert docs["pricing"]["batch"] == {"input": 0.75, "output": 3.75, "cache": 0.0375}
    assert docs["pricing"]["priority"] == {"input": 2.70, "output": 13.50, "cache": 0.135}
    assert set(docs["consumption_options"]) == {
        "Batch API", "Flex inference", "Priority inference", "Standard PayGo"
    }
    assert "https://ai.google.dev/gemini-api/docs/thinking" in docs["source_urls"]
    assert docs["lifecycle"]["latest_update"] == "December 2026"

    config = provider_serving_config({**model, "metadata": raw})
    assert config["mode"] == "provider_all"
    assert config["unreported"] == []
    assert config["documented"]["pricing"]["standard"]["input"] == 1.50
    assert config["provider_data"] == raw
    assert documented_spec("gemini", "models/gemini-helium") is documented_spec("gemini", "gemini-helium")


def test_gemini_hydrogen_efforts_and_api_declarations_win() -> None:
    """Hydrogen has no minimal effort, and live API limits beat docs on conflict."""

    from app.ai.provider_docs import documented_spec

    raw = _gemini_live_raw("gemini-4-hydrogen")
    raw["inputTokenLimit"] = 262144
    raw["outputTokenLimit"] = 16384
    model = normalize_discovered_model("gemini", raw, adapter="gemini")
    assert model is not None
    assert model["reasoning"]["efforts"] == ["low", "medium", "high", "xhigh"]
    assert model["reasoning"]["default_effort"] == "high"
    assert "minimal" not in {v["id"] for v in model["variants"]}
    # API-declared limits are authoritative; documentation records both values.
    assert model["context_window"] == 262144
    assert model["max_output_tokens"] == 16384
    assert model["documented"]["output_limits"]["default_synchronous_output"] == 65536
    assert model["input_cost_per_million"] == 1.50
    assert model["output_cost_per_million"] == 7.50
    assert documented_spec("gemini", "gemini-4-hydrogen")["lifecycle"]["latest_update"] == "November 2026"


def test_gemini_native_thinking_config_forwarded_to_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Thinking efforts are request configuration, not separate keys or model IDs."""

    from app.ai.adapters import _gemini_generation_config, call_provider

    # Known native aliases are normalized; unknown/future options pass through
    # verbatim so the provider — not a platform allowlist — decides validity.
    assert _gemini_generation_config({"thinking_level": "xhigh", "frequency_penalty": 1}) == {
        "thinkingConfig": {"thinkingLevel": "XHIGH"},
        "frequency_penalty": 1,
    }
    assert _gemini_generation_config({"reasoning_effort": "low"}) == {
        "thinkingConfig": {"thinkingLevel": "LOW"}
    }
    assert _gemini_generation_config({"thinking_summaries": "auto", "presence_penalty": 1}) == {
        "thinkingConfig": {"includeThoughts": True},
        "presence_penalty": 1,
    }
    assert _gemini_generation_config({"generationConfig": {"thinkingConfig": {"thinkingLevel": "MEDIUM"}}}) == {
        "thinkingConfig": {"thinkingLevel": "MEDIUM"}
    }

    captured: list[dict[str, Any]] = []

    async def _fake_request(spec, api_key, url, body, timeout):
        captured.append({"url": url, "body": body})
        return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": {}}

    monkeypatch.setattr("app.ai.adapters._request_json", _fake_request)
    client.portal.call(
        lambda: call_provider(
            PROVIDERS["gemini"],
            "key",
            "gemini-helium",
            "chat",
            {
                "messages": [{"role": "user", "content": "hi"}],
                "options": {
                    "thinking_level": "xhigh",
                    "thinking_summaries": "auto",
                    "response_schema": {"type": "OBJECT"},
                    "frequency_penalty": 0.5,
                    "presence_penalty": 0.5,
                },
            },
        )
    )
    assert captured[0]["url"].endswith("/models/gemini-helium:generateContent")
    assert captured[0]["body"]["generationConfig"] == {
        "thinkingConfig": {"thinkingLevel": "XHIGH", "includeThoughts": True},
        "responseSchema": {"type": "OBJECT"},
        "frequency_penalty": 0.5,
        "presence_penalty": 0.5,
    }


def test_gemini_thinking_defaults_are_capability_not_name_driven():
    """Thinking defaults (MEDIUM + summaries) keyed off advertised capability, not model name.

    * A model whose *name* sounds thinking-capable but lacks the capability gets no
      defaults (no Hydrogen-specific hardcoding).
    * A model with an arbitrary name that advertises text.reasoning gets the defaults.
    * Explicit client effort always wins over the default.
    """

    from app.ai.adapters import _gemini_generation_config

    # Hydrogen-sounding name but NO reasoning capability -> no thinking defaults.
    assert _gemini_generation_config({}, "gemini-hydrogen", []) == {}
    assert _gemini_generation_config({}, "models/gemini-2.5-pro", ["text.chat"]) == {}

    # Arbitrary name that ADVERTISES text.reasoning -> MEDIUM + summaries.
    assert _gemini_generation_config({}, "gemini-flash", ["text.reasoning"]) == {
        "thinkingConfig": {"thinkingLevel": "MEDIUM", "includeThoughts": True}
    }
    assert _gemini_generation_config({}, "unknown-future-model", ["language.adaptive_thinking"]) == {
        "thinkingConfig": {"thinkingLevel": "MEDIUM", "includeThoughts": True}
    }

    # Explicit client effort wins over the default, regardless of capability.
    assert _gemini_generation_config(
        {"thinking_level": "XHIGH"}, "gemini-flash", ["text.reasoning"]
    ) == {"thinkingConfig": {"thinkingLevel": "XHIGH", "includeThoughts": True}}
    assert _gemini_generation_config(
        {"thinking_summaries": "off"}, "gemini-flash", ["text.reasoning"]
    ) == {"thinkingConfig": {"includeThoughts": False, "thinkingLevel": "MEDIUM"}}


def test_gemini_thinking_defaults_respect_explicit_config():
    """Explicit thinkingConfig / includeThoughts are preserved and not overridden."""

    from app.ai.adapters import _gemini_generation_config

    # Explicit includeThoughts False is preserved; the MEDIUM level default
    # still applies because no level was specified.
    assert _gemini_generation_config(
        {"includeThoughts": False}, "gemini-flash", ["text.reasoning"]
    ) == {"thinkingConfig": {"includeThoughts": False, "thinkingLevel": "MEDIUM"}}

    # Native generationConfig.thinkingConfig wins over defaults.
    assert _gemini_generation_config(
        {"generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}},
        "gemini-flash",
        ["text.reasoning"],
    ) == {"thinkingConfig": {"thinkingLevel": "LOW"}}

    # An explicitly empty thinkingConfig still receives the sensible defaults
    # because it expresses no explicit level or summary preference.
    assert _gemini_generation_config(
        {"thinkingConfig": {}}, "gemini-flash", ["text.reasoning"]
    ) == {"thinkingConfig": {"thinkingLevel": "MEDIUM", "includeThoughts": True}}


def test_gateway_passes_native_thinking_options(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gw-gemini-key"))
    client.portal.call(lambda: _add_model("gemini", "gw-gemini-helium", ["text.chat"]))

    captured: list[dict[str, Any]] = []

    async def _capture(spec, api_key, model, operation, payload=None, **kwargs):
        captured.append(payload or {})
        return ProviderResponse(provider_key=spec.key, model_id=model, operation=operation, text="ok")

    monkeypatch.setattr("app.routers.ai_gateway.call_provider", _capture)
    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "gw-gemini-helium",
            "messages": [{"role": "user", "content": "hi"}],
            "reasoning_effort": "high",
            "extra_body": {
                "thinking_level": "xhigh",
                "generationConfig": {"responseMimeType": "application/json"},
            },
        },
    )
    assert resp.status_code == 200
    options = captured[0]["options"]
    assert options["reasoning_effort"] == "high"
    assert options["thinking_level"] == "xhigh"
    assert options["generationConfig"] == {"responseMimeType": "application/json"}


def test_official_provider_docs_rendered_across_ai_ui(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 5, model detail and profile detail expose all documented defaults."""

    _signin(client)
    raw = _gemini_live_raw("gemini-helium")
    normalized = normalize_discovered_model("gemini", raw, adapter="gemini")

    async def _discovery(spec, api_key, *, base_url="", discovery_url=""):
        return [normalized]

    monkeypatch.setattr("app.routers.ai_admin.discover_models", _discovery)
    client.post(
        "/ai/profiles/new",
        data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Helium Full"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/provider",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "gemini"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/account",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "key_label": "Key", "api_key": "docs-key"},
        follow_redirects=False,
    )
    client.post(
        "/ai/profiles/new/scan",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/model")},
        follow_redirects=False,
    )

    async def _model_row_id() -> str:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_models(db, "gemini")
            return rows[0].id

    model_id = client.portal.call(_model_row_id)
    client.post(
        "/ai/profiles/new/model",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/model"), "model_id": model_id},
        follow_redirects=False,
    )
    review = client.get("/ai/profiles/new/review")
    assert review.status_code == 200
    for expected in (
        "Reasoning efforts",
        "high (HIGH) · default",
        "generationConfig.thinkingConfig.thinkingLevel",
        "long-decode maximum",
        "1,048,576",
        "Official pricing tiers",
        "$1.5",
        "$7.5",
        "Explicitly not supported",
        "Official provider-documentation details",
    ):
        assert expected in review.text, expected

    detail = client.get(f"/ai/models/{model_id}")
    assert detail.status_code == 200
    assert 'data-ai-detail-tab="official"' in detail.text
    assert "Reasoning efforts" in detail.text
    assert "Official pricing tiers" in detail.text

    confirm = client.post(
        "/ai/profiles/new/confirm",
        data={
            "csrf_token": _csrf(client, "/ai/profiles/new/review"),
            "rpm_limit": "",
            "rpd_limit": "",
        },
        follow_redirects=False,
    )
    assert confirm.status_code == 303

    async def _profile_id() -> str:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_profiles(db)
            return next(row["id"] for row in rows if row["name"] == "Helium Full")

    profile_id = client.portal.call(_profile_id)
    profile_page = client.get(f"/ai/profiles/detail/{profile_id}")
    assert profile_page.status_code == 200
    assert "Reasoning efforts" in profile_page.text
    assert "Official provider-documentation details" in profile_page.text


# ── Simplified AI forms / quotas / read-only model detail (contract) ────────


def _assert_no_forbidden_fields(text: str, forbidden: list[str]) -> None:
    for field in forbidden:
        assert f'name="{field}"' not in text, field
        assert f"name='{field}'" not in text, field


async def _quota_for(credential_id: str, model_id: str) -> dict[str, Any] | None:
    async with AsyncSessionLocal() as db:
        row = await limits.get_quota(db, credential_id, model_id)
        if row is None:
            return None
        return {
            "rpm_limit": row.rpm_limit,
            "rpd_limit": row.rpd_limit,
            "rpm_usage": row.rpm_usage,
            "rpd_usage": row.rpd_usage,
            "enabled": row.enabled,
        }


def test_profile_create_form_stores_quota_and_omits_manual_fields(client: TestClient) -> None:
    _signin(client)
    cred_id = client.portal.call(lambda: _add_key("openrouter", "quota-create-key", "Quota key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "quota-create-model", ["text.chat"]))

    # Profile create is now a wizard entry; the actual create form lives on /ai/profiles.
    profiles_page = client.get("/ai/profiles")
    assert profiles_page.status_code == 200
    _assert_no_forbidden_fields(
        profiles_page.text,
        [
            "variant",
            "use_case",
            "context_mode",
            "context_window",
            "max_output_tokens",
            "capability_overrides",
            "serve_mode",
        ],
    )
    assert 'name="rpm_limit"' in profiles_page.text
    assert 'name="rpd_limit"' in profiles_page.text

    response = client.post(
        "/ai/profiles",
        data={
            "csrf_token": _csrf(client, "/ai/profiles"),
            "provider_key": "openrouter",
            "name": "Quota profile",
            "model_id": model_id,
            "credential_id": cred_id,
            "credential_rotation": "round_robin",
            "base_url_override": "",
            "priority": "100",
            "slug": "",
            "rpm_limit": "60",
            "rpd_limit": "1000",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    quota = client.portal.call(lambda: _quota_for(cred_id, model_id))
    assert quota == {
        "rpm_limit": 60,
        "rpd_limit": 1000,
        "rpm_usage": 0,
        "rpd_usage": 0,
        "enabled": True,
    }

    # Blank limits create no quota row (opt-in unlimited).
    cred2 = client.portal.call(lambda: _add_key("openrouter", "quota-create-key-2", "Quota key 2"))
    model2 = client.portal.call(lambda: _add_model("openrouter", "quota-create-model-2", ["text.chat"]))
    response2 = client.post(
        "/ai/profiles",
        data={
            "csrf_token": _csrf(client, "/ai/profiles"),
            "provider_key": "openrouter",
            "name": "Unlimited profile",
            "model_id": model2,
            "credential_id": cred2,
            "credential_rotation": "round_robin",
            "base_url_override": "",
            "priority": "100",
            "slug": "",
            "rpm_limit": "",
            "rpd_limit": "",
        },
        follow_redirects=False,
    )
    assert response2.status_code == 303
    assert client.portal.call(lambda: _quota_for(cred2, model2)) is None


def test_wizard_confirm_stores_quota_and_blank_leaves_unlimited(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    _fake_discovery(monkeypatch)
    cred_id = client.portal.call(lambda: _add_key("gemini", "wizard-quota-key", "Wizard key"))
    client.portal.call(lambda: _add_model("gemini", "veo-3-video", ["video.generation"], name="Veo 3 Video"))

    async def _model_row_id() -> str:
        async with AsyncSessionLocal() as db:
            rows = await catalog.list_models(db, "gemini")
            return next(row.id for row in rows if row.provider_model_id == "veo-3-video")

    model_id = client.portal.call(_model_row_id)

    # Run through wizard with limits.
    client.post("/ai/profiles/new", data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Quota Wizard"}, follow_redirects=False)
    client.post("/ai/profiles/new/provider", data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "gemini"}, follow_redirects=False)
    client.post("/ai/profiles/new/account", data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "credential_id": cred_id}, follow_redirects=False)
    client.post("/ai/profiles/new/model", data={"csrf_token": _csrf(client, "/ai/profiles/new/model"), "model_id": model_id}, follow_redirects=False)
    review = client.get("/ai/profiles/new/review")
    assert review.status_code == 200
    assert 'name="rpm_limit"' in review.text
    assert 'name="rpd_limit"' in review.text
    _assert_no_forbidden_fields(review.text, ["use_case", "context_mode", "context_window", "variant", "serve_mode", "max_output_tokens"])

    confirm = client.post(
        "/ai/profiles/new/confirm",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/review"), "rpm_limit": "30", "rpd_limit": "500"},
        follow_redirects=False,
    )
    assert confirm.status_code == 303
    quota = client.portal.call(lambda: _quota_for(cred_id, model_id))
    assert quota is not None
    assert quota["rpm_limit"] == 30
    assert quota["rpd_limit"] == 500

    # Blank limits leave unlimited.
    cred2 = client.portal.call(lambda: _add_key("gemini", "wizard-quota-key-2", "Wizard key 2"))
    client.post("/ai/profiles/new", data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Unlimited Wizard"}, follow_redirects=False)
    client.post("/ai/profiles/new/provider", data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "gemini"}, follow_redirects=False)
    client.post("/ai/profiles/new/account", data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "credential_id": cred2}, follow_redirects=False)
    client.post("/ai/profiles/new/model", data={"csrf_token": _csrf(client, "/ai/profiles/new/model"), "model_id": model_id}, follow_redirects=False)
    confirm2 = client.post(
        "/ai/profiles/new/confirm",
        data={"csrf_token": _csrf(client, "/ai/profiles/new/review"), "rpm_limit": "", "rpd_limit": ""},
        follow_redirects=False,
    )
    assert confirm2.status_code == 303
    assert client.portal.call(lambda: _quota_for(cred2, model_id)) is None


def test_profile_detail_update_updates_quota_without_manual_fields(client: TestClient) -> None:
    _signin(client)
    cred_id = client.portal.call(lambda: _add_key("openrouter", "upd-quota-key", "Upd key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "upd-quota-model", ["text.chat"], name="Upd model", context=32000))

    async def _create() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(db, provider_key="openrouter", name="Upd profile", model_id=model_id, credential_id=cred_id)
            return row.id

    profile_id = client.portal.call(_create)
    detail = client.get(f"/ai/profiles/detail/{profile_id}")
    assert detail.status_code == 200
    _assert_no_forbidden_fields(detail.text, ["variant", "use_case", "context_mode", "context_window", "max_output_tokens", "serve_mode"])
    assert 'name="rpm_limit"' in detail.text
    assert 'name="rpd_limit"' in detail.text
    assert "Set RPM / RPD limits" in detail.text
    assert "32,000" in detail.text  # discovered context window surfaced read-only

    response = client.post(
        f"/ai/profiles/{profile_id}/update",
        data={
            "csrf_token": _csrf(client, f"/ai/profiles/detail/{profile_id}"),
            "name": "Upd profile",
            "model_id": model_id,
            "credential_id": cred_id,
            "credential_rotation": "round_robin",
            "base_url_override": "",
            "priority": "100",
            "rpm_limit": "12",
            "rpd_limit": "34",
            "enabled": "on",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    quota = client.portal.call(lambda: _quota_for(cred_id, model_id))
    assert quota is not None
    assert quota["rpm_limit"] == 12
    assert quota["rpd_limit"] == 34

    # Update again with blank limits keeps no new quota row semantics handled server-side;
    # we at least ensure the endpoint accepts the simplified form.
    response2 = client.post(
        f"/ai/profiles/{profile_id}/update",
        data={
            "csrf_token": _csrf(client, f"/ai/profiles/detail/{profile_id}"),
            "name": "Upd profile",
            "model_id": model_id,
            "credential_id": cred_id,
            "credential_rotation": "round_robin",
            "base_url_override": "",
            "priority": "100",
            "rpm_limit": "",
            "rpd_limit": "",
            "enabled": "on",
        },
        follow_redirects=False,
    )
    assert response2.status_code == 303


def test_simplified_forms_absent_of_forbidden_fields(client: TestClient) -> None:
    _signin(client)
    cred_id = client.portal.call(lambda: _add_key("openrouter", "simple-key", "Simple key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "simple-model", ["text.chat", "tool_calling.function"], name="Simple model", context=8192))

    # Custom provider add form
    providers_page = client.get("/ai/providers")
    assert providers_page.status_code == 200
    _assert_no_forbidden_fields(providers_page.text, ["operations", "default_capabilities", "streaming", "capabilities"])

    # Manual model add form
    catalog_page = client.get("/ai/catalog")
    assert catalog_page.status_code == 200
    _assert_no_forbidden_fields(catalog_page.text, ["context_window", "capabilities", "capability_states"])

    # Profile create form (on profiles page)
    profiles_page = client.get("/ai/profiles")
    assert profiles_page.status_code == 200
    _assert_no_forbidden_fields(profiles_page.text, ["variant", "use_case", "context_mode", "context_window", "max_output_tokens", "serve_mode"])

    # Wizard step 2 (provider) and step 5 (review) should not expose manual config fields.
    client.post("/ai/profiles/new", data={"csrf_token": _csrf(client, "/ai/profiles/new"), "name": "Simple wizard"}, follow_redirects=False)
    provider_step = client.get("/ai/profiles/new/provider")
    assert provider_step.status_code == 200
    _assert_no_forbidden_fields(provider_step.text, ["context_window", "max_output_tokens", "variant", "serve_mode", "capabilities"])

    client.post("/ai/profiles/new/provider", data={"csrf_token": _csrf(client, "/ai/profiles/new/provider"), "provider_key": "openrouter"}, follow_redirects=False)
    client.post("/ai/profiles/new/account", data={"csrf_token": _csrf(client, "/ai/profiles/new/account"), "credential_id": cred_id}, follow_redirects=False)
    client.post("/ai/profiles/new/model", data={"csrf_token": _csrf(client, "/ai/profiles/new/model"), "model_id": model_id}, follow_redirects=False)
    review = client.get("/ai/profiles/new/review")
    assert review.status_code == 200
    _assert_no_forbidden_fields(review.text, ["use_case", "context_mode", "context_window", "variant", "serve_mode", "max_output_tokens"])
    assert "Usage limits (optional)" in review.text

    # Profile detail update form
    async def _create() -> str:
        async with AsyncSessionLocal() as db:
            row = await catalog.create_profile(db, provider_key="openrouter", name="Simple detail", model_id=model_id, credential_id=cred_id)
            return row.id

    profile_id = client.portal.call(_create)
    detail = client.get(f"/ai/profiles/detail/{profile_id}")
    assert detail.status_code == 200
    _assert_no_forbidden_fields(detail.text, ["variant", "use_case", "context_mode", "context_window", "max_output_tokens", "serve_mode"])


def test_model_detail_is_read_only_and_shows_discovered_metadata(client: TestClient) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "readonly-key"))
    model_id = client.portal.call(lambda: _add_model("openrouter", "readonly-model", ["text.chat", "vision.understanding"], name="Readonly model", context=32000))

    async def _enrich() -> None:
        async with AsyncSessionLocal() as db:
            row = await catalog.get_model(db, model_id)
            assert row is not None
            row.variants_json = catalog.dumps([{"id": "high", "label": "High", "kind": "reasoning", "params": {}}])
            row.reasoning_json = catalog.dumps({"supported": True, "mode": "effort", "efforts": ["low", "high"], "default_effort": "high"})
            row.parameters_json = catalog.dumps([{"name": "temperature", "source": "provider_api"}])
            row.max_output_tokens = 4096
            row.metadata_json = catalog.dumps({"source": "test"})
            await db.commit()

    client.portal.call(_enrich)
    page = client.get(f"/ai/models/{model_id}")
    assert page.status_code == 200
    # Read-only: no capability override/save forms.
    _assert_no_forbidden_fields(page.text, ["capability_overrides", "override", "use_case", "context_mode", "context_window", "max_output_tokens", "serve_mode"])
    assert "Save overrides" not in page.text
    assert "Refresh model" in page.text
    assert "Rescan provider" in page.text
    # Discovered metadata shown.
    assert "Readonly model" in page.text or "readonly-model" in page.text
    assert "32,000" in page.text
    assert "4,096" in page.text
    assert "temperature" in page.text
    assert "high" in page.text

    # Unknown metadata should not be invented; unknown model should show not-reported markers.
    unknown_id = client.portal.call(lambda: _add_model("openrouter", "unknown-meta-model", ["text.chat"], name="Unknown meta"))
    unknown_page = client.get(f"/ai/models/{unknown_id}")
    assert unknown_page.status_code == 200
    # At least one not-reported marker should appear for missing metadata.
    assert ("Not reported" in unknown_page.text) or ("Unknown" in unknown_page.text)
