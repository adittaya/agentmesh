"""Streaming /v1 chat completions: protocol fidelity, rotation, safety."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.database import AsyncSessionLocal
from tests.test_ai_gateway_passthrough import _add_key, _add_model, _mock_provider, _signin


def _frames(raw: str) -> list[dict[str, Any]]:
    return [
        json.loads(payload)
        for line in raw.splitlines()
        if line.startswith("data:")
        for payload in [line[5:].strip()]
        if payload != "[DONE]"
    ]


def test_gemini_sse_translates_to_openai_chunks_and_preserves_xhigh(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", "stream-gemini"))
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            stream=httpx.ByteStream((
                'data: {"candidates":[{"content":{"parts":[{"text":"thinking","thought":true}]}}]}\n\n'
                'data: {"candidates":[{"content":{"parts":[{"text":"Hello"}]}}]}\n\n'
                'data: {"candidates":[{"content":{"parts":[{"text":" world"}]},"finishReason":"STOP"}],'
                '"usageMetadata":{"promptTokenCount":7,"candidatesTokenCount":2,"thoughtsTokenCount":3}}\n\n'
            ).encode()),
            headers={"content-type": "text/event-stream"},
        ),
    )
    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "stream-gemini",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "extra_body": {"generationConfig": {"thinkingConfig": {"thinkingLevel": "XHIGH"}}},
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache"
    assert len(calls) == 1
    assert ":streamGenerateContent?alt=sse" in str(calls[0].url)
    sent = json.loads(calls[0].content)
    assert sent["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "XHIGH"}}

    frames = _frames(resp.text)
    assert all(frame["object"] == "chat.completion.chunk" for frame in frames)
    # Lazy-open streams begin with an initial role chunk before upstream open.
    assert frames[0]["choices"][0]["delta"].get("role") == "assistant"
    reasoning_frames = [
        f for f in frames if f["choices"][0]["delta"].get("reasoning_content")
    ]
    assert reasoning_frames and reasoning_frames[0]["choices"][0]["delta"]["reasoning_content"] == "thinking"
    assert "".join(f["choices"][0]["delta"].get("content", "") for f in frames) == "Hello world"
    assert frames[-1]["choices"][0]["finish_reason"] == "stop"
    assert frames[-1]["usage"] == {
        "prompt_tokens": 7,
        "completion_tokens": 2,
        "total_tokens": 9,
        "reasoning_tokens": 3,
    }
    assert resp.text.strip().endswith("data: [DONE]")


def test_openai_compatible_sse_is_forwarded_verbatim(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("openrouter", "or-secret"))
    client.portal.call(lambda: _add_model("openrouter", "stream-or"))
    raw_sse = (
        'data: {"id":"abc","choices":[{"index":0,"delta":{"content":"Hi","future_delta":42}}]}\n\n'
        'data: {"id":"abc","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"vendor_metric":1.5}\n\n'
        'data: [DONE]\n\n'
    )
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200, stream=httpx.ByteStream(raw_sse.encode()), headers={"content-type": "text/event-stream"}
        ),
    )
    resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "stream-or",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "future_option": {"keep": True},
        },
    )
    assert resp.status_code == 200
    assert len(calls) == 1
    assert json.loads(calls[0].content)["future_option"] == {"keep": True}
    assert json.loads(calls[0].content)["stream"] is True
    assert resp.text == raw_sse


def test_streaming_rotates_before_first_chunk_on_quota_429(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    first = client.portal.call(lambda: _add_key("gemini", "key-1"))
    client.portal.call(lambda: _add_key("gemini", "key-2"))
    model_id = client.portal.call(lambda: _add_model("gemini", "stream-quota"))

    async def _set_hints() -> None:
        from sqlalchemy import update

        from app.ai.models import AIModel

        async with AsyncSessionLocal() as db:
            await db.execute(
                update(AIModel).where(AIModel.id == model_id).values(rpm_limit=5, rpd_limit=20)
            )
            await db.commit()

    client.portal.call(_set_hints)
    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-goog-api-key") or "")
        if request.headers.get("x-goog-api-key") == "key-1":
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "message": "Quota exceeded for metric: generate_content_requests_per_day, limit: 20",
                        "status": "RESOURCE_EXHAUSTED",
                    }
                },
            )
        return httpx.Response(
            200,
            stream=httpx.ByteStream(
                b'data: {"candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}\n\n'
            ),
            headers={"content-type": "text/event-stream"},
        )

    _mock_provider(monkeypatch, _handler)
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "stream-quota", "messages": [], "stream": True},
    )
    assert resp.status_code == 200, resp.text
    assert "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(resp.text)) == "ok"
    # Daily/RPD exhaustion rotates immediately to key-2.
    assert seen == ["key-1", "key-2"]

    async def _parked() -> bool:
        from app.ai.models import AIProviderCredential

        async with AsyncSessionLocal() as db:
            row = await db.get(AIProviderCredential, first)
            assert row is not None
            return row.cooldown_until is not None

    assert client.portal.call(_parked) is True


def test_streaming_never_retries_after_partial_delivery(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "key-1"))
    client.portal.call(lambda: _add_key("gemini", "key-2"))
    client.portal.call(lambda: _add_model("gemini", "stream-no-replay"))
    seen: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-goog-api-key") or "")
        return httpx.Response(
            200,
            stream=httpx.ByteStream(
                b'data: {"candidates":[{"content":{"parts":[{"text":"part"}]}}]}\n\n'
            ),
            headers={"content-type": "text/event-stream"},
        )

    _mock_provider(monkeypatch, _handler)
    resp = client.post(
        "/v1/chat/completions",
        json={"model": "stream-no-replay", "messages": [], "stream": True},
    )
    assert resp.status_code == 200
    assert "".join(f["choices"][0]["delta"].get("content", "") for f in _frames(resp.text)) == "part"
    assert seen == ["key-1"]
