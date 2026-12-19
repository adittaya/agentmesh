"""Tests for the two MCP types, provider isolation and the unified model layer."""

from __future__ import annotations

import re
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.ai import catalog
from app.ai.adapters import ProviderCallError, ProviderResponse
from app.ai.capabilities import CAPABILITIES, classify_capabilities
from app.ai.discovery import discover_models, extract_variants, suggest_alias_groups
from app.ai.models import AIProviderCredential
from app.ai.registry import PROVIDERS
from app.ai.routing import RoutingError, execute, select_credential
from app.database import AsyncSessionLocal
from app.security import decrypt_secret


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
    async with AsyncSessionLocal() as db:
        row = await catalog.add_credential(db, provider, label, secret, priority)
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

    async def get(self, url: str, headers: dict[str, str] | None = None) -> _FakeResponse:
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
    assert "No MCP instances yet" in client.get("/ai").text
    assert "Catalog is empty" in client.get("/ai/catalog").text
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
            "priority": "10",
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
    assert len(client.get("/api/v1/ai/providers", headers=headers).json()["providers"]) == 7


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
    }
    assert expected.issubset(set(Base.metadata.tables))


def test_provider_registry_is_explicit_and_isolated() -> None:
    assert set(PROVIDERS) == {
        "openrouter",
        "openai",
        "gemini",
        "groq",
        "anthropic",
        "deepseek",
        "xai",
    }
    assert PROVIDERS["gemini"].auth_header == "x-goog-api-key"
    assert PROVIDERS["anthropic"].extra_headers["anthropic-version"] == "2023-06-01"
    assert "transcribe" in PROVIDERS["groq"].operations
    assert "image" in PROVIDERS["openai"].operations
    assert all(spec.models_path == "/models" for spec in PROVIDERS.values())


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
                "rate limited", code="rate_limited", status_code=429, retryable=True, retry_after=0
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

    assert client.portal.call(lambda: _status(key_one)) in {"cooldown", "open"}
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


def test_key_rotation_priority_and_health(client: TestClient) -> None:
    low = client.portal.call(lambda: _add_key("openai", "low-priority", "low", 5))
    high = client.portal.call(lambda: _add_key("openai", "high-priority", "high", 200))

    async def _pick(rotation: str) -> str:
        async with AsyncSessionLocal() as db:
            row = await select_credential(db, "openai", rotation)
            return row.id

    assert client.portal.call(lambda: _pick("priority")) == high
    first = client.portal.call(lambda: _pick("round_robin"))
    second = client.portal.call(lambda: _pick("round_robin"))
    assert {first, second} == {low, high}

    async def _mark_degraded(credential_id: str) -> None:
        async with AsyncSessionLocal() as db:
            row = await db.get(AIProviderCredential, credential_id)
            assert row is not None
            row.status = "degraded"
            await db.commit()

    client.portal.call(lambda: _mark_degraded(high))
    assert client.portal.call(lambda: _pick("health_based")) == low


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
            "operations": "chat, complete, embed",
            "streaming": "on",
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
            "priority": "50",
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
            "operations": "chat",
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
            "operations": "chat",
        },
        follow_redirects=False,
    )
    token = _csrf(client, "/ai/credentials")
    client.post(
        "/ai/providers/scanme/credentials",
        data={"csrf_token": token, "label": "k", "api_key": "scan-key", "priority": "100"},
        follow_redirects=False,
    )

    class _ScanClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_ScanClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, headers: dict[str, str] | None = None) -> _FakeResponse:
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
        {"id": "thinking", "label": "thinking", "params": {}},
        {"id": "fast", "label": "fast", "params": {}},
        {"id": "precise", "label": "precise", "params": {}},
    ]
    # Object variants keep their own params patch.
    assert extract_variants(
        {"variants": [{"id": "high", "label": "High", "params": {"reasoning_effort": "high"}}]}
    ) == [{"id": "high", "label": "High", "params": {"reasoning_effort": "high"}}]
    # Reasoning-effort lists map to the neutral effort parameter.
    assert extract_variants({"reasoning_efforts": ["low", "high"]}) == [
        {"id": "low", "label": "low", "params": {"reasoning_effort": "low"}},
        {"id": "high", "label": "high", "params": {"reasoning_effort": "high"}},
    ]
    # A thinking flag becomes a named variety.
    assert extract_variants({"thinking": True}) == [
        {"id": "thinking", "label": "Thinking", "params": {"thinking": True}}
    ]
    # Nothing in the metadata means nothing is invented.
    assert extract_variants({"id": "some-model"}) == []
    # Model names never create variants.
    assert extract_variants({"name": "thinking-machine-v2"}) == []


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
