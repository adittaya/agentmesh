"""Transparent universal API forwarding bridge tests."""

from __future__ import annotations

import inspect
import json
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.ai import catalog, limits
from app.ai.models import AIProviderConfig
from app.config import settings
from app.database import AsyncSessionLocal

_RealClient = httpx.AsyncClient


def _csrf(client: TestClient, path: str) -> str:
    page = client.get(path)
    assert page.status_code == 200, page.text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match
    return match.group(1)


def _signin(client: TestClient) -> None:
    client.cookies.clear()
    token = _csrf(client, "/signup")
    response = client.post(
        "/signup",
        data={
            "csrf_token": token,
            "email": "bridge-owner@example.com",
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


async def _set_provider_config(provider: str, **fields: Any) -> None:
    async with AsyncSessionLocal() as db:
        config = await catalog.get_provider_config(db, provider)
        if config is None:
            config = AIProviderConfig(provider_key=provider)
            db.add(config)
        for name, value in fields.items():
            setattr(config, name, value)
        await db.commit()


async def _config_json(provider: str) -> dict[str, Any]:
    async with AsyncSessionLocal() as db:
        config = await catalog.get_provider_config(db, provider)
        return catalog.loads(config.config_json, {}) if config else {}


async def _add_custom_provider() -> None:
    async with AsyncSessionLocal() as db:
        await catalog.save_custom_provider(
            db,
            provider_key="my-gateway",
            name="My Gateway",
            adapter="openai_compatible",
            base_url="https://bridge.example.com/custom/v2",
            auth_header="X-Custom-Auth",
            auth_scheme="Token",
            extra_headers={"X-Tenant": "alpha"},
        )


async def _credential_status(credential_id: str) -> str:
    from app.ai.models import AIProviderCredential

    async with AsyncSessionLocal() as db:
        row = await db.get(AIProviderCredential, credential_id)
        assert row is not None
        return row.status


def _as_stream(response: httpx.Response) -> httpx.Response:
    """Make a MockTransport response behave like a real transport stream."""

    if response.is_stream_consumed:
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            stream=httpx.ByteStream(response.content),
        )
    return response


def _mock_bridge(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    """Route bridge's httpx calls through an in-memory transport."""

    calls: list[httpx.Request] = []

    async def _wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        result = handler(request)
        if inspect.isawaitable(result):
            result = await result
        return _as_stream(result)

    monkeypatch.setattr(
        "app.ai.bridge.httpx.AsyncClient",
        lambda **kwargs: _RealClient(transport=httpx.MockTransport(_wrapped), **kwargs),
    )
    return calls


def test_bridge_forwards_arbitrary_methods_paths_query_and_unknown_models(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No catalog entry, capability or operation gate restricts forwarding."""

    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai-secret"))
    calls = _mock_bridge(
        monkeypatch,
        lambda req: httpx.Response(
            201,
            json={"future_field": "kept", "echo": req.url.path, "method": req.method},
            headers={"x-provider-tag": "verbatim", "cache-control": "no-store"},
        ),
    )

    body = {
        "model": "brand-new-unscanned-model",
        "future_unknown_parameter": {"nested": [1, True, None]},
        "messages": [{"role": "user", "content": "hello"}],
    }
    response = client.post(
        "/v1/bridge/openai/unknown/future:operation?a=1&a=2&flag=%2F%3A",
        json=body,
        headers={"X-Future-Feature": "enabled", "Authorization": "Bearer platform-key"},
    )
    assert response.status_code == 201
    assert response.headers["x-provider-tag"] == "verbatim"
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["future_field"] == "kept"
    assert response.json()["method"] == "POST"
    assert response.json()["echo"] == "/v1/unknown/future:operation"
    assert len(calls) == 1
    sent = calls[0]
    assert str(sent.url) == "https://api.openai.com/v1/unknown/future:operation?a=1&a=2&flag=%2F%3A"
    assert json.loads(sent.content) == body
    assert sent.headers["x-future-feature"] == "enabled"
    assert sent.headers["authorization"] == "Bearer sk-openai-secret"
    assert "x-agentmesh" not in " ".join(sent.headers.keys())

    for method in ("GET", "PUT", "PATCH", "DELETE"):
        resp = client.request(method, "/v1/bridge/openai/files/abc?version=9")
        assert resp.status_code == 201
        assert calls[-1].method == method
        assert str(calls[-1].url) == "https://api.openai.com/v1/files/abc?version=9"


def test_bridge_preserves_provider_auth_conventions_and_providers_are_isolated(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_key("openai", "openai-secret"))
    client.portal.call(_add_custom_provider)
    client.portal.call(lambda: _add_key("my-gateway", "custom-secret"))
    calls = _mock_bridge(monkeypatch, lambda req: httpx.Response(200, json={"ok": True}))

    gemini_resp = client.post(
        "/v1/bridge/gemini/models/gemini-helium:generateContent?key=stale-inline-key&alt=sse",
        json={"contents": [{"parts": [{"text": "hi"}]}]},
        headers={"Authorization": "Bearer platform-key", "X-Goog-Api-Client": "my-app"},
    )
    assert gemini_resp.status_code == 200
    gemini = calls[-1]
    assert str(gemini.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-helium:generateContent?alt=sse"
    assert gemini.headers["x-goog-api-key"] == "gemini-secret"
    assert "authorization" not in gemini.headers
    assert gemini.headers["x-goog-api-client"] == "my-app"

    openai_resp = client.post("/v1/bridge/openai/chat/completions", json={"model": "m", "messages": []})
    assert openai_resp.status_code == 200
    assert calls[-1].headers["authorization"] == "Bearer openai-secret"
    assert "x-goog-api-key" not in calls[-1].headers

    custom_resp = client.post("/v1/bridge/my-gateway/anything/here?x=1", json={"hello": "world"})
    assert custom_resp.status_code == 200
    assert str(calls[-1].url) == "https://bridge.example.com/custom/v2/anything/here?x=1"
    assert calls[-1].headers["x-custom-auth"] == "Token custom-secret"
    assert calls[-1].headers["x-tenant"] == "alpha"
    assert "x-goog-api-key" not in calls[-1].headers


def test_bridge_streams_sse_and_binary_without_buffering_or_rewriting(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai-secret"))

    async def _sse(request: httpx.Request) -> httpx.Response:
        async def _chunks():
            yield b'data: {"delta":"one"}\n\n'
            yield b'data: {"delta":"two"}\n\n'
            yield b"data: [DONE]\n\n"

        return httpx.Response(
            200,
            content=_chunks(),
            headers={"content-type": "text/event-stream", "x-provider-stream": "sse"},
        )

    calls = _mock_bridge(monkeypatch, _sse)
    with client.stream(
        "POST",
        "/v1/bridge/openai/chat/completions",
        json={"model": "unknown", "stream": True, "messages": []},
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/event-stream"
        assert response.headers["x-provider-stream"] == "sse"
        chunks = list(response.iter_raw())
    assert b"".join(chunks) == b'data: {"delta":"one"}\n\ndata: {"delta":"two"}\n\ndata: [DONE]\n\n'
    assert len(calls) == 1

    binary = b"--BOUNDARY\r\nContent-Disposition: form-data; name=\"f\"\r\n\r\n\x00\xff\x01\r\n--BOUNDARY--\r\n"
    monkeypatch.setattr(
        "app.ai.bridge.httpx.AsyncClient",
        lambda **kwargs: _RealClient(
            transport=httpx.MockTransport(
                lambda req: _as_stream(
                    httpx.Response(
                        200,
                        content=req.content,
                        headers={"content-type": "application/octet-stream", "x-binary": "exact"},
                    )
                )
            ),
            **kwargs,
        ),
    )
    upload = client.post(
        "/v1/bridge/openai/files",
        content=binary,
        headers={"content-type": "multipart/form-data; boundary=BOUNDARY"},
    )
    assert upload.status_code == 200
    assert upload.headers["x-binary"] == "exact"
    assert upload.content == binary


def test_bridge_rotates_credentials_and_never_retries_unsafe_requests(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    first = client.portal.call(lambda: _add_key("openai", "sk-first", "First", priority=20))
    client.portal.call(lambda: _add_key("openai", "sk-second", "Second", priority=10))
    keys: list[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("authorization", ""))
        if len(keys) == 1:
            return httpx.Response(429, json={"error": "rate limited"}, headers={"retry-after": "0.05"})
        return httpx.Response(200, json={"served_by": keys[-1]})

    _mock_bridge(monkeypatch, _handler)
    resp = client.post("/v1/bridge/openai/chat/completions", json={"model": "unknown"})
    assert resp.status_code == 200
    # RPM throttles retry the SAME key; no rotation to the second account.
    assert resp.json()["served_by"] == "Bearer sk-first"
    assert keys == ["Bearer sk-first", "Bearer sk-first"]
    assert client.portal.call(lambda: _credential_status(first)) == "healthy"

    # Non-idempotent POST on 5xx is never retried; provider error is verbatim.
    calls: list[httpx.Request] = []

    async def _server_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, content=b"upstream exploded", headers={"x-error-id": "E1"})

    _mock_bridge(monkeypatch, lambda req: (calls.append(req), _server_error(req))[1])
    post = client.post("/v1/bridge/openai/chat/completions", json={"model": "unknown"})
    assert post.status_code == 503
    assert post.content == b"upstream exploded"
    assert post.headers["x-error-id"] == "E1"
    assert len(calls) == 1

    # Idempotent GET retries temporary 5xx on the SAME key without rotating.
    client.portal.call(lambda: _add_key("openai", "sk-third", "Third", priority=30))
    get_calls: list[httpx.Request] = []

    async def _flaky(request: httpx.Request) -> httpx.Response:
        get_calls.append(request)
        if len(get_calls) == 1:
            return httpx.Response(500, json={"error": "temporary"})
        return httpx.Response(200, json={"ok": True})

    _mock_bridge(monkeypatch, _flaky)
    get = client.get("/v1/bridge/openai/models")
    assert get.status_code == 200
    assert len(get_calls) == 2
    assert get_calls[0].headers["authorization"] == get_calls[1].headers["authorization"]


def test_bridge_no_retry_after_partial_streaming_response(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-a", "A", priority=10))
    client.portal.call(lambda: _add_key("openai", "sk-b", "B", priority=20))
    calls: list[httpx.Request] = []

    async def _partial(request: httpx.Request) -> httpx.Response:
        calls.append(request)

        async def _chunks():
            yield b'data: {"delta":"first"}\n\n'
            raise httpx.ReadError("connection dropped mid-stream")

        return httpx.Response(200, content=_chunks(), headers={"content-type": "text/event-stream"})

    _mock_bridge(monkeypatch, _partial)
    chunks: list[bytes] = []
    with pytest.raises(Exception):
        with client.stream("GET", "/v1/bridge/openai/events") as response:
            assert response.status_code == 200
            for chunk in response.iter_raw():
                chunks.append(chunk)
    assert b"".join(chunks) == b'data: {"delta":"first"}\n\n'
    assert len(calls) == 1


def test_bridge_cross_provider_fallback_only_when_explicit_and_compatible(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    client.portal.call(lambda: _add_key("groq", "gsk-groq"))
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    calls: list[httpx.Request] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host == "api.openai.com":
            return httpx.Response(503, json={"error": "openai down"})
        return httpx.Response(200, json={"served": request.url.host, "auth": request.headers.get("authorization")})

    _mock_bridge(monkeypatch, _handler)
    first = client.get("/v1/bridge/openai/models")
    assert first.status_code == 503
    # Temporary 5xx retries the same OpenAI key before falling back/exiting.
    assert len(calls) == 4
    assert all(r.url.host == "api.openai.com" for r in calls)

    client.portal.call(lambda: _set_provider_config("openai", config_json='{"fallback_providers": ["groq"]}'))
    second = client.get("/v1/bridge/openai/models")
    assert second.status_code == 200
    assert second.json() == {"served": "api.groq.com", "auth": "Bearer gsk-groq"}
    assert calls[-1].headers["authorization"] == "Bearer gsk-groq"
    assert len(calls) == 9

    # Incompatible protocol families are never selected as fallback.
    client.portal.call(lambda: _set_provider_config("openai", config_json='{"fallback_providers": ["gemini"]}'))
    third = client.get("/v1/bridge/openai/models")
    assert third.status_code == 503
    assert len(calls) == 13


def test_bridge_ignores_failed_scans_and_respects_only_configured_pair_quotas(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    credential_id = client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    model_id = client.portal.call(lambda: _add_manual_model("gemini", "gemini-helium"))

    async def _failed_scan() -> None:
        async with AsyncSessionLocal() as db:
            run = await catalog.create_discovery_run(db, "gemini", "full", "Key")
            await catalog.finish_discovery_run(db, run.id, status="failed", errors=["network down"])

    client.portal.call(_failed_scan)
    calls = _mock_bridge(monkeypatch, lambda req: httpx.Response(200, json={"ok": True}))
    unknown = client.post(
        "/v1/bridge/gemini/models/never-scanned-model:generateContent",
        json={"contents": []},
    )
    assert unknown.status_code == 200
    assert len(calls) == 1

    # Configured quota applies only to the (credential, model) pair; other
    # models on the same key continue to forward normally.
    async def _quota() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(
                db,
                provider_key="gemini",
                credential_id=credential_id,
                model_id=model_id,
                rpm_limit=None,
                rpd_limit=1,
            )

    client.portal.call(_quota)
    first = client.post("/v1/bridge/gemini/models/gemini-helium:generateContent", json={"contents": []})
    assert first.status_code == 200
    blocked = client.post("/v1/bridge/gemini/models/gemini-helium:generateContent", json={"contents": []})
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "quota_exhausted"
    other = client.post("/v1/bridge/gemini/models/different-model:generateContent", json={"contents": []})
    assert other.status_code == 200


async def _add_manual_model(provider: str, model_id: str) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_manual_model(db, provider, model_id, model_id, ["text.chat"])
        return row.id


def test_bridge_base_url_override_auth_and_ui(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    client.portal.call(
        lambda: _set_provider_config(
            "openai",
            base_url="https://proxy.example.com/openai/v2",
            config_json='{"fallback_providers": ["groq"]}',
        )
    )
    calls = _mock_bridge(monkeypatch, lambda req: httpx.Response(200, json={"ok": True}))
    resp = client.post("/v1/bridge/openai/custom/path?x=1", json={"a": 1})
    assert resp.status_code == 200
    assert str(calls[-1].url) == "https://proxy.example.com/openai/v2/custom/path?x=1"

    gateway = client.get("/ai/gateway")
    assert gateway.status_code == 200
    assert "Transparent API bridge" in gateway.text
    assert "/v1/bridge/&lt;provider&gt;" in gateway.text
    providers = client.get("/ai/providers")
    assert "Cross-provider fallback (optional)" in providers.text
    assert 'value="groq"' in providers.text


def test_bridge_pinned_credential_and_provider_isolation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai-a", "A", priority=20))
    pinned = client.portal.call(lambda: _add_key("openai", "sk-openai-b", "B", priority=10))
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    calls = _mock_bridge(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            content=b"exact-bytes",
            headers={"content-length": "11", "x-upstream": "yes"},
        ),
    )
    resp = client.get(
        "/v1/bridge/openai/models",
        headers={"X-AgentMesh-Credential": pinned},
    )
    assert resp.status_code == 200
    assert resp.content == b"exact-bytes"
    assert resp.headers["content-length"] == "11"
    assert resp.headers["x-upstream"] == "yes"
    assert calls[-1].headers["authorization"] == "Bearer sk-openai-b"
    assert "x-agentmesh-credential" not in calls[-1].headers

    # A pinned key from another provider is rejected, never sent across providers.
    gemini_key = client.portal.call(lambda: _credential_fingerprint("gemini", "gemini-secret"))
    assert gemini_key
    cross = client.get(
        "/v1/bridge/openai/models",
        headers={"X-AgentMesh-Credential": gemini_key},
    )
    assert cross.status_code == 400
    assert cross.json()["error"]["code"] == "invalid_pinned_credential"
    assert len(calls) == 1

    head = client.head("/v1/bridge/openai/models")
    assert head.status_code == 200
    assert head.content == b""


async def _credential_fingerprint(provider: str, secret: str) -> str:
    from app.ai.models import AIProviderCredential

    async with AsyncSessionLocal() as db:
        row = await db.scalar(
            select(AIProviderCredential).where(
                AIProviderCredential.provider_key == provider,
                AIProviderCredential.key_fingerprint == catalog.fingerprint(secret),
            )
        )
        assert row is not None
        return row.id


def test_bridge_requires_platform_api_key(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))
    _mock_bridge(monkeypatch, lambda req: httpx.Response(200, json={"ok": True}))
    monkeypatch.setattr(settings, "control_api_token", "platform-secret")
    assert client.get("/v1/bridge/openai/models").status_code == 401
    authorized = client.get(
        "/v1/bridge/openai/models", headers={"Authorization": "Bearer platform-secret"}
    )
    assert authorized.status_code == 200
    assert authorized.json() == {"ok": True}


def test_bridge_gemini_helium_xhigh_and_unknown_fields_passthrough_verbatim(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Golden rule: provider-valid future/unknown fields must pass through byte-for-byte."""

    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    calls = _mock_bridge(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            content=b'{"candidates":[{"content":{"parts":[{"text":"ok"}]}}],"providerOnly":{"kept":true}}',
            headers={"content-type": "application/json", "x-goog-request-id": "req-123"},
        ),
    )

    body = {
        "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
        "generationConfig": {
            "thinkingConfig": {
                "thinkingLevel": "XHIGH",
                "includeThoughts": True,
                "futureBudgetHint": 999,
            },
            "temperature": 0.2,
            "maxOutputTokens": 128,
            "responseMimeType": "application/json",
            "unknownGenerationKnob": {"nested": [1, "two", False, None]},
        },
        "systemInstruction": {"parts": [{"text": "be precise"}]},
        "safetySettings": [{"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"}],
        "toolConfig": {"functionCallingConfig": {"mode": "AUTO", "experimentalFlag": True}},
        "unknownTopLevelFutureField": {"alpha": 1},
    }
    raw_body = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()

    response = client.post(
        "/v1/bridge/gemini/models/gemini-helium:generateContent?alt=json&$future=1",
        content=raw_body,
        headers={"content-type": "application/json", "x-client-feature": "preview-2026"},
    )

    assert response.status_code == 200
    assert response.headers["x-goog-request-id"] == "req-123"
    assert (
        response.content
        == b'{"candidates":[{"content":{"parts":[{"text":"ok"}]}}],"providerOnly":{"kept":true}}'
    )
    assert len(calls) == 1
    sent = calls[0]
    assert sent.method == "POST"
    assert (
        str(sent.url)
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-helium:generateContent?alt=json&$future=1"
    )
    assert json.loads(sent.content) == body
    assert sent.content == raw_body
    assert sent.headers["x-goog-api-key"] == "gemini-secret"
    assert "authorization" not in {k.lower() for k in sent.headers}
    assert sent.headers["x-client-feature"] == "preview-2026"


def test_bridge_unknown_model_and_unparseable_body_still_forward_quota_best_effort(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery/catalog must never block forwarding; quota inference is best-effort only."""

    _signin(client)
    credential_id = client.portal.call(lambda: _add_key("openai", "sk-openai"))
    calls = _mock_bridge(monkeypatch, lambda req: httpx.Response(200, json={"forwarded": True}))

    # Unknown model, unknown fields, and a body that is not valid JSON all must be forwarded.
    resp_unknown = client.post(
        "/v1/bridge/openai/v1/responses",
        json={"model": "totally-unknown-future-model", "mystery": {"x": [1, 2, 3]}},
    )
    assert resp_unknown.status_code == 200
    assert len(calls) == 1
    assert json.loads(calls[-1].content)["model"] == "totally-unknown-future-model"

    resp_unparseable = client.post(
        "/v1/bridge/openai/v1/responses",
        content=b"not json at all {{{",
        headers={"content-type": "application/json"},
    )
    assert resp_unparseable.status_code == 200
    assert len(calls) == 2
    assert calls[-1].content == b"not json at all {{{"

    # A known (credential, model) pair still reserves configured quota.
    model_id = client.portal.call(lambda: _add_manual_model("openai", "known-model"))

    async def _quota() -> None:
        async with AsyncSessionLocal() as db:
            await limits.set_quota(
                db,
                provider_key="openai",
                credential_id=credential_id,
                model_id=model_id,
                rpm_limit=None,
                rpd_limit=1,
            )

    client.portal.call(_quota)
    first = client.post("/v1/bridge/openai/v1/chat/completions", json={"model": "known-model", "messages": []})
    assert first.status_code == 200
    blocked = client.post("/v1/bridge/openai/v1/chat/completions", json={"model": "known-model", "messages": []})
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "quota_exhausted"
    # Different unknown model on the same key is not the same quota pair, so it still forwards.
    other = client.post("/v1/bridge/openai/v1/chat/completions", json={"model": "other-model", "messages": []})
    assert other.status_code == 200


def test_bridge_arbitrary_method_query_streaming_and_unknown_capability_not_blocked(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unrecognized endpoints/capabilities/methods must not be blocked; bytes stream through."""

    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-openai"))

    async def _sse(request: httpx.Request) -> httpx.Response:
        assert request.method == "PATCH"
        assert str(request.url) == "https://api.openai.com/v1/future/endpoint?foo=1&foo=2&bar=%7B%7D"
        assert json.loads(request.content)["unknown_capability_flag"] is True

        async def _chunks():
            yield b"event: delta\n"
            yield b'data: {"x":1}\n\n'
            yield b'data: {"future": "field"}\n\n'
            yield b"data: [DONE]\n\n"

        return httpx.Response(
            200,
            content=_chunks(),
            headers={"content-type": "text/event-stream", "x-provider-stream-id": "s1"},
        )

    calls = _mock_bridge(monkeypatch, _sse)
    with client.stream(
        "PATCH",
        "/v1/bridge/openai/future/endpoint?foo=1&foo=2&bar=%7B%7D",
        json={"unknown_capability_flag": True, "nested": {"future": [1]}},
    ) as response:
        assert response.status_code == 200
        assert response.headers["x-provider-stream-id"] == "s1"
        body = b"".join(response.iter_raw())
    assert body == b'event: delta\ndata: {"x":1}\n\ndata: {"future": "field"}\n\ndata: [DONE]\n\n'
    assert len(calls) == 1

    # DELETE with no body and unrecognized path also forwards.
    calls2 = _mock_bridge(monkeypatch, lambda req: httpx.Response(204, headers={"x-deleted": "yes"}))
    delete = client.request("DELETE", "/v1/bridge/openai/unknown/resource/123?force=true")
    assert delete.status_code == 204
    assert delete.headers["x-deleted"] == "yes"
    assert len(calls2) == 1
    assert calls2[0].method == "DELETE"
    assert str(calls2[0].url) == "https://api.openai.com/v1/unknown/resource/123?force=true"
