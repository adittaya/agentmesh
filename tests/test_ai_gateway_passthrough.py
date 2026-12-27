"""Fidelity tests: /v1 gateway and adapters must forward unknown/future fields."""

from __future__ import annotations

import inspect
import json
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai import catalog
from app.ai.adapters import _gemini_generation_config, _openai_options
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
    response = client.post(
        "/signup",
        data={
            "csrf_token": _csrf(client, "/signup"),
            "email": "gateway-owner@example.com",
            "password": "correct-horse-battery",
            "confirm_password": "correct-horse-battery",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


async def _add_key(provider: str, secret: str) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_credential(db, provider, "Key", secret, 100)
        return row.id


async def _add_model(provider: str, model_id: str) -> str:
    async with AsyncSessionLocal() as db:
        row = await catalog.add_manual_model(
            db, provider, model_id, model_id, ["text.chat"], context_window=8192
        )
        return row.id


def _mock_provider(monkeypatch: pytest.MonkeyPatch, handler: Any) -> list[httpx.Request]:
    """Route adapter httpx calls through an in-memory transport."""
    calls: list[httpx.Request] = []

    async def _wrapped(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        result = handler(request)
        if inspect.isawaitable(result):
            result = await result
        return result

    monkeypatch.setattr(
        "app.ai.adapters.httpx.AsyncClient",
        lambda **kwargs: _RealClient(transport=httpx.MockTransport(_wrapped), **kwargs),
    )
    return calls


def test_gateway_forwards_unknown_fields_and_native_xhigh_verbatim(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native Gemini generationConfig (XHIGH) and future fields reach the provider intact."""

    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "gw-gemini-xhigh"))

    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": {}},
        ),
    )

    native_config = {
        "thinkingConfig": {
            "thinkingLevel": "XHIGH",
            "includeThoughts": True,
            "futureBudgetHint": 999,
        },
        "temperature": 0.2,
        "maxOutputTokens": 128,
        "responseMimeType": "application/json",
        "unknownGenerationKnob": {"nested": [1, "two", False, None]},
    }
    unknown_top_level = {
        "logprobs": True,
        "top_logprobs": 5,
        "n": 2,
        "tool_choice": "auto",
        "parallel_tool_calls": False,
        "modalities": ["text"],
        "service_tier": "flex",
        "metadata": {"tenant": "alpha"},
        "store": False,
        "user": "u-123",
        "stream_options": {"include_usage": True},
        "futureTopLevelKnob": {"alpha": [1, 2, 3]},
    }
    extra_body = {
        "generationConfig": native_config,
        "futureExtraBodyKey": "provider-decides",
    }

    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "gw-gemini-xhigh",
            "messages": [{"role": "user", "content": "hello"}],
            **unknown_top_level,
            "extra_body": extra_body,
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["choices"][0]["message"]["content"] == "ok"
    assert len(calls) == 1
    assert calls[0].url.path.endswith("/models/gw-gemini-xhigh:generateContent")
    sent = json.loads(calls[0].content)
    assert sent["generationConfig"] == {
        **native_config,
        **{
            key: value
            for key, value in unknown_top_level.items()
            if key not in {"stream_options", "tool_choice"}
        },
        "futureExtraBodyKey": "provider-decides",
    }
    # tool_choice is translated to Gemini toolConfig, never forwarded raw
    # inside generationConfig (Gemini rejects it there as an unknown field).
    assert sent["toolConfig"] == {"functionCallingConfig": {"mode": "AUTO"}}
    assert sent["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "XHIGH"
    assert sent["generationConfig"]["unknownGenerationKnob"] == native_config["unknownGenerationKnob"]


def test_gateway_forwards_all_options_to_openai_compatible_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenAI-compatible upstream receives known, unknown and extra_body fields."""

    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "sk-openrouter"))
    client.portal.call(lambda: _add_model("openrouter", "gw-oa-passthrough"))

    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "id": "cmpl-1",
                "choices": [{"message": {"role": "assistant", "content": "hi"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            },
        ),
    )

    body = {
        "model": "gw-oa-passthrough",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0.4,
        "max_completion_tokens": 4096,
        "top_k": 40,
        "response_format": {"type": "json_object"},
        "tool_choice": "required",
        "parallel_tool_calls": False,
        "logprobs": True,
        "n": 3,
        "user": "u-9",
        "store": True,
        "metadata": {"trace": "abc"},
        "futureCustomOption": {"k": [1, None]},
        "extra_body": {"futureExtraOption": {"nested": True}, "prediction": {"type": "content"}},
    }
    resp = client.post("/v1/chat/completions", json=body)
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    assert calls[0].url.path == "/api/v1/chat/completions"
    sent = json.loads(calls[0].content)
    assert sent["model"] == "gw-oa-passthrough"
    assert sent["messages"] == body["messages"]
    assert sent["stream"] is False
    for key, value in body.items():
        if key not in {"model", "messages", "extra_body"}:
            assert sent[key] == value, key
    assert sent["futureExtraOption"] == {"nested": True}
    assert sent["prediction"] == {"type": "content"}


def test_gemini_translation_drops_unsupported_openai_tool_schema_and_stream_options(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenCode/OpenAI tool schemas are translated to Gemini's Schema subset.

    Native Gemini generationConfig fields and every supported schema keyword
    still reach the provider verbatim; only JSON Schema keywords Gemini rejects
    and the OpenAI-only ``stream_options`` knob are dropped.
    """

    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "gw-gemini-tools"))

    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": {}},
        ),
    )

    parameters = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "title": "Args",
        "properties": {
            "count": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10,
                "exclusiveMinimum": 0,
                "exclusiveMaximum": 11,
                "const": 2,
                "default": 3,
                "nullable": False,
            },
            "items": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "readOnly": True},
                "uniqueItems": True,
            },
        },
        "required": ["count"],
        "propertyOrdering": ["count", "items"],
    }
    body = {
        "model": "gw-gemini-tools",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Look up a value",
                    "parameters": parameters,
                },
            }
        ],
        "stream_options": {"include_usage": True},
        "extra_body": {"generationConfig": {"thinkingConfig": {"thinkingLevel": "XHIGH"}}},
    }
    resp = client.post("/v1/chat/completions", json=body)
    assert resp.status_code == 200, resp.text
    sent = json.loads(calls[0].content)
    assert "stream_options" not in sent["generationConfig"]
    assert sent["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "XHIGH"
    params = sent["tools"][0]["function_declarations"][0]["parameters"]
    assert "$schema" not in params
    assert "additionalProperties" not in params
    assert params["title"] == "Args"
    assert params["required"] == ["count"]
    assert params["propertyOrdering"] == ["count", "items"]
    assert params["properties"]["count"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 10,
        "default": 3,
        "nullable": False,
    }
    assert params["properties"]["items"] == {
        "type": "array",
        "items": {"type": "string", "minLength": 1},
    }

    # Streaming path uses the same translation.
    calls.clear()
    resp = client.post("/v1/chat/completions", json={**body, "stream": True})
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    assert calls[0].url.path.endswith("/models/gw-gemini-tools:streamGenerateContent")
    streamed = json.loads(calls[0].content)
    assert "stream_options" not in streamed.get("generationConfig", {})
    assert streamed["tools"][0]["function_declarations"][0]["parameters"] == params


def test_gemini_tool_names_sanitized_upstream_and_restored_for_client(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex/MCP tool names Gemini rejects (slashes, spaces, leading digits)
    are sanitized in function_declarations and mapped back in tool calls."""

    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "gw-gemini-names"))

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith(":streamGenerateContent"):
            frame = {
                "candidates": [{
                    "content": {"parts": [{
                        "functionCall": {"name": "server_tool_with_slashes", "args": {"x": "hello"}},
                        "thoughtSignature": "sig-1",
                    }]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2},
            }
            return httpx.Response(
                200,
                content=f"data: {json.dumps(frame)}\n\n".encode(),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{
                    "content": {"parts": [{
                        "functionCall": {"name": "server_tool_with_slashes", "args": {"x": "hello"}},
                        "thoughtSignature": "sig-1",
                    }]},
                    "finishReason": "STOP",
                }],
                "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 2},
            },
        )

    calls = _mock_provider(monkeypatch, _handler)

    def _tool(name: str) -> dict:
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": "t",
                "parameters": {"type": "object", "properties": {"x": {"type": "string"}}},
            },
        }

    body = {
        "model": "gw-gemini-names",
        "messages": [{"role": "user", "content": "call the slash tool"}],
        "tools": [
            _tool("1leading_digit"),
            _tool("server/tool/with/slashes"),
            _tool("has space"),
            _tool("good_name"),
        ],
    }
    resp = client.post("/v1/chat/completions", json=body)
    assert resp.status_code == 200, resp.text
    sent = json.loads(calls[0].content)
    decl_names = [d["name"] for d in sent["tools"][0]["function_declarations"]]
    assert decl_names == ["_1leading_digit", "server_tool_with_slashes", "has_space", "good_name"]
    message = resp.json()["choices"][0]["message"]
    assert message["tool_calls"][0]["function"]["name"] == "server/tool/with/slashes"
    assert message["tool_calls"][0]["thought_signature"] == "sig-1"

    # Streaming path sanitizes declarations and restores names in chunks too.
    calls.clear()
    resp = client.post("/v1/chat/completions", json={**body, "stream": True})
    assert resp.status_code == 200, resp.text
    streamed = json.loads(calls[0].content)
    streamed_names = [d["name"] for d in streamed["tools"][0]["function_declarations"]]
    assert streamed_names == decl_names
    assert "server/tool/with/slashes" in resp.text
    assert "server_tool_with_slashes" not in resp.text


def test_adapters_preserve_unknown_and_future_options_without_validation() -> None:
    """Option builders forward unknown fields and XHIGH without enum checks."""

    options = {
        "temperature": 0.5,
        "max_completion_tokens": 8192,
        "top_k": 40,
        "response_format": {"type": "json_object"},
        "tool_choice": "required",
        "parallel_tool_calls": False,
        "logprobs": True,
        "n": 3,
        "user": "u-1",
        "store": True,
        "futureCustomOption": {"future": [1, "two", None]},
    }
    assert _openai_options(options) == options

    # Normalization for known keys stays intact, while unknown keys pass through.
    config = _gemini_generation_config(
        {
            "thinking_level": "xhigh",
            "thinking_summaries": "auto",
            "frequency_penalty": 0.5,
            "presence_penalty": 0.5,
            "futureGeminiKnob": "kept",
            "generationConfig": {
                "thinkingConfig": {"thinkingLevel": "XHIGH", "futureBudgetHint": 42},
                "unknownGenerationKnob": {"nested": [1, False]},
            },
        }
    )
    assert config["thinkingConfig"] == {"thinkingLevel": "XHIGH", "futureBudgetHint": 42}
    assert config["frequency_penalty"] == 0.5
    assert config["presence_penalty"] == 0.5
    assert config["futureGeminiKnob"] == "kept"
    assert config["unknownGenerationKnob"] == {"nested": [1, False]}

    # Unrecognized thinking levels are not enum-checked by the platform.
    assert _gemini_generation_config({"thinking_level": "ULTRA_FUTURE"}) == {
        "thinkingConfig": {"thinkingLevel": "ULTRA_FUTURE"}
    }


def test_gateway_never_checks_discovery_metadata_before_forwarding(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Discovery metadata is informational; streaming/error behavior is unchanged."""

    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "gw-no-discovery"))

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("discovery metadata must not validate request fields")

    monkeypatch.setattr("app.ai.discovery.discover_models", _forbid)
    monkeypatch.setattr("app.ai.serving.provider_serving_config", _forbid)

    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": {}},
        ),
    )
    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "gw-no-discovery",
            "messages": [{"role": "user", "content": "hello"}],
            "extra_body": {
                "generationConfig": {"thinkingConfig": {"thinkingLevel": "XHIGH"}},
                "undocumentedFutureField": {"v": 1},
            },
        },
    )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    assert json.loads(calls[0].content)["generationConfig"] == {
        "thinkingConfig": {"thinkingLevel": "XHIGH"},
        "undocumentedFutureField": {"v": 1},
    }

    # Streaming forwarding and upstream error envelope remain intact.
    stream_resp = client.post(
        "/v1/chat/completions",
        json={"model": "gw-no-discovery", "messages": [], "stream": True},
    )
    assert stream_resp.status_code == 200
    assert stream_resp.headers["content-type"].startswith("text/event-stream")
    assert "data: [DONE]" in stream_resp.text

    fail_calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(400, json={"error": {"message": "provider rejected"}}),
    )
    error_resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "gw-no-discovery",
            "messages": [{"role": "user", "content": "hello"}],
            "unknownField": "forwarded",
        },
    )
    assert error_resp.status_code == 502
    assert error_resp.json()["error"]["type"] == "upstream_error"
    assert len(fail_calls) == 1
    assert json.loads(fail_calls[0].content)["generationConfig"]["unknownField"] == "forwarded"
