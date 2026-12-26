"""Anthropic Messages compatibility: Claude Code / OpenCode wire contracts."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai import anthropic_compat, catalog
from app.database import AsyncSessionLocal
from tests.test_ai_gateway_passthrough import _add_key, _add_model, _mock_provider, _signin


def _events(raw: str) -> list[tuple[str, dict[str, Any]]]:
    parsed: list[tuple[str, dict[str, Any]]] = []
    name = "message"
    for line in raw.splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                parsed.append((name, json.loads(payload)))
    return parsed


def test_anthropic_messages_translates_tools_system_and_thinking_for_gemini(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "claude-gemini"))
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "pong"}], "role": "model"}}],
                "usageMetadata": {"promptTokenCount": 21, "candidatesTokenCount": 3},
            },
        ),
    )
    resp = client.post(
        "/v1/messages?beta=true",
        headers={
            "x-api-key": "static-token",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "interleaved-thinking-2025-05-14",
        },
        json={
            "model": "claude-gemini",
            "max_tokens": 256,
            "system": [{"type": "text", "text": "Be brief."}],
            "thinking": {"type": "enabled", "budget_tokens": 10000},
            "context_management": {"edits": []},
            "metadata": {"user_id": "claude-code"},
            "tools": [{
                "name": "ping",
                "description": "Ping a host",
                "input_schema": {"type": "object", "properties": {"host": {"type": "string"}}},
            }],
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "ping example.com"}]},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "need tool", "signature": "sig"},
                        {"type": "tool_use", "id": "toolu_1", "name": "ping", "input": {"host": "example.com"}},
                    ],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "pong"}],
                },
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["type"] == "message"
    assert body["role"] == "assistant"
    assert body["model"] == "claude-gemini"
    assert body["content"] == [{"type": "text", "text": "pong"}]
    assert body["stop_reason"] == "end_turn"
    assert body["usage"] == {"input_tokens": 21, "output_tokens": 3}

    assert len(calls) == 1
    sent = json.loads(calls[0].content)
    assert sent["systemInstruction"] == {"parts": [{"text": "Be brief."}]}
    gen = sent["generationConfig"]
    assert gen["thinkingConfig"]["thinkingLevel"] == "HIGH"
    assert gen["thinkingConfig"]["includeThoughts"] is True
    assert gen["maxOutputTokens"] == 256
    assert "context_management" not in gen
    assert "metadata" not in gen
    assert sent["tools"][0]["function_declarations"][0]["name"] == "ping"
    contents = sent["contents"]
    assert contents[0]["parts"] == [{"text": "ping example.com"}]
    assert contents[1]["role"] == "model"
    assert contents[1]["parts"][0] == {
        "functionCall": {"name": "ping", "args": {"host": "example.com"}},
        "thoughtSignature": "sig",
    }
    assert contents[2]["parts"][0] == {
        "functionResponse": {"name": "ping", "response": {"result": "pong"}},
        "thoughtSignature": "sig",
    }


def test_anthropic_messages_stream_emits_full_event_sequence(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "claude-stream"))
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            stream=httpx.ByteStream(
                (
                    'data: {"candidates":[{"content":{"parts":[{"text":"plan","thought":true}]}}]}\n\n'
                    'data: {"candidates":[{"content":{"parts":[{"text":"Hi"}]}}]}\n\n'
                    'data: {"candidates":[{"content":{"parts":[{"text":"!"}]},"finishReason":"STOP"}],'
                    '"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":2}}\n\n'
                ).encode()
            ),
            headers={"content-type": "text/event-stream"},
        ),
    )
    resp = client.post(
        "/v1/messages",
        headers={"x-api-key": "static-token", "anthropic-version": "2023-06-01"},
        json={
            "model": "claude-stream",
            "max_tokens": 64,
            "stream": True,
            "system": "Be brief.",
            "thinking": {"type": "enabled", "budget_tokens": 10000},
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert ":streamGenerateContent?alt=sse" in str(calls[0].url)
    sent = json.loads(calls[0].content)
    assert sent["systemInstruction"] == {"parts": [{"text": "Be brief."}]}
    assert "system" not in sent["generationConfig"]
    assert "options" not in sent["generationConfig"]
    assert sent["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"
    events = _events(resp.text)
    assert [name for name, _ in events] == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "content_block_start",
        "content_block_delta",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    assert events[0][1]["message"]["model"] == "claude-stream"
    assert events[2][1]["delta"] == {"type": "thinking_delta", "thinking": "plan"}
    assert events[5][1]["delta"] == {"type": "text_delta", "text": "Hi"}
    assert events[6][1]["delta"] == {"type": "text_delta", "text": "!"}
    assert events[-2][1]["delta"]["stop_reason"] == "end_turn"
    assert events[-2][1]["usage"] == {"input_tokens": 5, "output_tokens": 2}


def test_anthropic_stream_emits_idle_pings_without_losing_chunks() -> None:
    async def _slow_frames():
        yield b"data: first\n\n"
        await asyncio.sleep(0.04)
        yield b"data: second\n\n"

    async def _collect() -> list[bytes]:
        return [frame async for frame in anthropic_compat._with_idle_pings(_slow_frames(), interval=0.01)]

    frames = asyncio.run(_collect())
    assert frames.count(anthropic_compat._PING_FRAME) >= 2
    assert frames[0] == b"data: first\n\n"
    assert frames[-1] == b"data: second\n\n"


def test_anthropic_messages_native_anthropic_upstream_is_verbatim(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("anthropic", "sk-ant-test"))
    client.portal.call(lambda: _add_model("anthropic", "claude-sonnet-4-5"))
    raw_response = {
        "id": "msg_native",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": [{"type": "text", "text": "native", "citations": None}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 9, "output_tokens": 1, "cache_read_input_tokens": 4},
        "vendor_future_field": {"keep": True},
    }
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200, json=raw_response, headers={"anthropic-ratelimit-requests-remaining": "99"}
        ),
    )
    payload = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 128,
        "anthropic_future_field": "verbatim",
        "system": [{"type": "text", "text": "cached", "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": "hi"}],
    }
    resp = client.post(
        "/v1/messages?beta=true",
        headers={
            "x-api-key": "static-token",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "prompt-caching-2024-07-31,future-beta",
        },
        json=payload,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == raw_response
    assert resp.headers["anthropic-ratelimit-requests-remaining"] == "99"
    assert len(calls) == 1
    assert calls[0].headers["anthropic-beta"] == "prompt-caching-2024-07-31,future-beta"
    assert calls[0].headers["anthropic-version"] == "2023-06-01"
    assert calls[0].headers["authorization"] == "Bearer sk-ant-test"
    sent = json.loads(calls[0].content)
    assert sent == payload

    raw_sse = (
        'event: message_start\ndata: {"type":"message_start","message":{"content":[]}}\n\n'
        'event: ping\ndata: {"type":"ping"}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200, stream=httpx.ByteStream(raw_sse.encode()), headers={"content-type": "text/event-stream"}
        ),
    )
    streamed = client.post("/v1/messages", headers={"x-api-key": "static-token"}, json={**payload, "stream": True})
    assert streamed.status_code == 200
    assert streamed.text == raw_sse


def test_anthropic_messages_preserves_upstream_400_for_capability_recovery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "claude-bad"))
    _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            400, json={"candidates": [], "error": {"message": "thinkingBudget is deprecated"}}
        ),
    )
    resp = client.post(
        "/v1/messages",
        headers={"x-api-key": "static-token"},
        json={"model": "claude-bad", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 400
    assert resp.json()["type"] == "error"
    assert resp.json()["error"]["type"] == "invalid_request_error"
    assert "thinkingBudget is deprecated" in resp.json()["error"]["message"]


def test_anthropic_profile_url_accepts_client_model_label_and_count_tokens(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.config.settings.control_api_token", "static-token")
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    model_id = client.portal.call(lambda: _add_model("gemini", "models/gemini-4-helium"))

    async def _create() -> tuple[str, str]:
        async with AsyncSessionLocal() as db:
            profile = await catalog.create_profile(
                db, provider_key="gemini", name="Claude Code", model_id=model_id
            )
            return profile.id, profile.slug

    profile_id, slug = client.portal.call(_create)
    assert profile_id
    client.post(
        f"/ai/profiles/{profile_id}/tokens",
        data={"csrf_token": _csrf(client, f"/ai/profiles/detail/{profile_id}"), "name": "claude-code"},
        follow_redirects=False,
    )
    raw = re.search(r"am_pt_[A-Za-z0-9_\-]+", client.get(f"/ai/profiles/detail/{profile_id}").text).group(0)
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}
        ),
    )
    body = {
        "model": "claude-sonnet-4-5",
        "max_tokens": 64,
        "messages": [{"role": "user", "content": "hello"}],
    }
    headers = {"x-api-key": raw, "anthropic-version": "2023-06-01"}

    # Profile-qualified URL selects the model; Claude Code's own model label is fine.
    ok = client.post(f"/p/default/{slug}/v1/messages?beta=true", headers=headers, json=body)
    assert ok.status_code == 200, ok.text
    assert ok.json()["content"][0]["text"] == "OK"
    assert str(calls[0].url).endswith("/models/gemini-4-helium:generateContent")

    # Generic /v1 stays strictly scoped to the profile's model.
    denied = client.post("/v1/messages", headers=headers, json=body)
    assert denied.status_code == 403
    assert denied.json()["error"]["type"] == "permission_error"

    # Count-tokens pre-flight works on the profile URL.
    counted = client.post(
        f"/p/default/{slug}/v1/messages/count_tokens",
        headers=headers,
        json={**body, "system": "You are helpful."},
    )
    assert counted.status_code == 200, counted.text
    assert counted.json()["input_tokens"] >= 1


def test_anthropic_tool_call_thought_signature_round_trip(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "claude-tools"))
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "candidates": [{
                    "content": {"parts": [
                        {"functionCall": {
                            "name": "get_weather",
                            "args": {"city": "Paris"},
                            "thoughtSignature": "sig-abc",
                        }}
                    ]}
                }]
            },
        ),
    )
    headers = {"x-api-key": "static-token", "anthropic-version": "2023-06-01"}
    first = client.post(
        "/v1/messages",
        headers=headers,
        json={
            "model": "claude-tools",
            "max_tokens": 128,
            "tools": [{
                "name": "get_weather",
                "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
            }],
            "messages": [{"role": "user", "content": "Weather in Paris?"}],
        },
    )
    assert first.status_code == 200, first.text
    blocks = first.json()["content"]
    assert first.json()["stop_reason"] == "tool_use"
    assert blocks[0]["type"] == "thinking"
    assert blocks[0]["signature"] == "sig-abc"
    assert blocks[1] == {
        "type": "tool_use",
        "id": blocks[1]["id"],
        "name": "get_weather",
        "input": {"city": "Paris"},
    }

    second = client.post(
        "/v1/messages",
        headers=headers,
        json={
            "model": "claude-tools",
            "max_tokens": 128,
            "tools": [{
                "name": "get_weather",
                "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
            }],
            "messages": [
                {"role": "user", "content": "Weather in Paris?"},
                {"role": "assistant", "content": blocks},
                {
                    "role": "user",
                    "content": [{
                        "type": "tool_result",
                        "tool_use_id": blocks[1]["id"],
                        "content": "18C sunny",
                    }],
                },
            ],
        },
    )
    assert second.status_code == 200, second.text
    assert len(calls) == 2
    sent = json.loads(calls[1].content)
    assert sent["contents"][1]["parts"][0]["thoughtSignature"] == "sig-abc"
    assert sent["contents"][2]["parts"][0]["thoughtSignature"] == "sig-abc"
    assert sent["contents"][2]["parts"][0]["functionResponse"]["response"]["result"] == "18C sunny"


def test_openai_tool_call_preserves_thought_signature(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "openai-tools"))
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{
                    "functionCall": {"name": "get_weather", "args": {"city": "Paris"}},
                    "thoughtSignature": "sig-oai",
                }]}}]
            },
        ),
    )
    headers = {"Authorization": "Bearer static-token"}
    tools = [{
        "type": "function",
        "function": {"name": "get_weather", "parameters": {"type": "object", "properties": {}}},
    }]
    first = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": "openai-tools", "tools": tools, "messages": [{"role": "user", "content": "Paris?"}]},
    )
    assert first.status_code == 200, first.text
    message = first.json()["choices"][0]["message"]
    assert first.json()["choices"][0]["finish_reason"] == "tool_calls"
    assert message["tool_calls"][0]["thought_signature"] == "sig-oai"

    second = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": "openai-tools",
            "tools": tools,
            "messages": [
                {"role": "user", "content": "Paris?"},
                message,
                {"role": "tool", "tool_call_id": message["tool_calls"][0]["id"], "content": "18C sunny"},
            ],
        },
    )
    assert second.status_code == 200, second.text
    sent = json.loads(calls[1].content)
    assert sent["contents"][1]["parts"][0]["thoughtSignature"] == "sig-oai"
    assert sent["contents"][2]["parts"][0]["thoughtSignature"] == "sig-oai"


def _csrf(client: TestClient, path: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', client.get(path).text)
    assert match
    return match.group(1)
