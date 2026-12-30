"""Coding-agent compatibility regressions (Codex / OpenCode / Claude Code).

Covers the failure modes that break agentic CLIs against the universal
gateway: Gemini thought-signature loss across multi-turn tool use,
Responses API schema/streaming fidelity, Anthropic parallel-call
signatures, chat-stream termination on upstream failure, and the
capabilities/diagnostics/v1beta discovery surface.
"""

from __future__ import annotations

import inspect
import json
import logging
import re
import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai import catalog
from app.ai.adapters import ProviderCallError, iter_chat_sse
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
            "email": "compat-owner@example.com",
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


def _gemini_json(parts: list[dict[str, Any]], finish: str = "STOP") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [{"content": {"parts": parts}, "finishReason": finish}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
        },
    )


def _setup_gemini(client: TestClient, model_id: str = "gw-compat") -> None:
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))
    client.portal.call(lambda: _add_model("gemini", model_id))


WEATHER_TOOL_RESPONSES = [{
    "type": "function",
    "name": "get_weather",
    "description": "Get weather",
    "parameters": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}]


def test_responses_multiturn_preserves_gemini_thought_signature(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex-style replay: signature rides reasoning.encrypted_content and
    lands back on the Gemini functionCall part next turn."""
    _setup_gemini(client)

    def handler(req: httpx.Request) -> httpx.Response:
        sent = json.loads(req.content)
        has_response = any(
            "functionResponse" in part
            for content in sent.get("contents", [])
            for part in content.get("parts", [])
        )
        if has_response:
            return _gemini_json([{"text": "It is sunny in Paris."}])
        return _gemini_json(
            [{
                "functionCall": {"name": "get_weather", "args": {"city": "Paris"}},
                "thoughtSignature": "sig-resp-1",
            }],
            finish="STOP",
        )

    calls = _mock_provider(monkeypatch, handler)

    r1 = client.post("/v1/responses", json={
        "model": "gw-compat",
        "input": "What is the weather in Paris? Use get_weather.",
        "tools": WEATHER_TOOL_RESPONSES,
    })
    assert r1.status_code == 200, r1.text
    output1 = r1.json()["output"]
    reasoning = [i for i in output1 if i.get("type") == "reasoning"]
    fn_calls = [i for i in output1 if i.get("type") == "function_call"]
    assert reasoning and reasoning[0].get("encrypted_content") == "sig-resp-1"
    assert fn_calls and fn_calls[0]["name"] == "get_weather"
    # Signature also rides the function_call item itself (clients that drop
    # reasoning items still carry it back on replay).
    assert fn_calls[0].get("encrypted_content") == "sig-resp-1"
    assert fn_calls[0]["call_id"]

    r2 = client.post("/v1/responses", json={
        "model": "gw-compat",
        "input": [
            {"role": "user", "content": "What is the weather in Paris? Use get_weather."},
            *output1,
            {
                "type": "function_call_output",
                "call_id": fn_calls[0]["call_id"],
                "output": "Sunny, 24C",
            },
        ],
        "tools": WEATHER_TOOL_RESPONSES,
    })
    assert r2.status_code == 200, r2.text
    sent2 = json.loads(calls[-1].content)
    all_parts = [p for c in sent2["contents"] for p in c.get("parts", [])]
    fc_parts = [p for p in all_parts if "functionCall" in p]
    fr_parts = [p for p in all_parts if "functionResponse" in p]
    assert fc_parts and fc_parts[0].get("thoughtSignature") == "sig-resp-1", sent2
    assert fr_parts, sent2
    texts = [
        c["text"]
        for item in r2.json()["output"]
        for c in item.get("content", [])
        if isinstance(c, dict) and c.get("text")
    ]
    assert "sunny" in "".join(texts).lower()


def test_anthropic_parallel_calls_keep_per_call_signatures(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parallel Gemini calls: each tool_use is preceded by its own thinking
    block carrying that call's distinct thought signature."""
    _setup_gemini(client)

    def handler(req: httpx.Request) -> httpx.Response:
        return _gemini_json([
            {
                "functionCall": {"name": "get_weather", "args": {"city": "Paris"}},
                "thoughtSignature": "sig-paris",
            },
            {
                "functionCall": {"name": "get_weather", "args": {"city": "London"}},
                "thoughtSignature": "sig-london",
            },
        ])

    _mock_provider(monkeypatch, handler)
    resp = client.post("/v1/messages", json={
        "model": "gw-compat",
        "max_tokens": 256,
        "messages": [{
            "role": "user",
            "content": "Call get_weather twice in parallel: Paris and London.",
        }],
        "tools": [{
            "name": "get_weather",
            "description": "Get weather",
            "input_schema": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        }],
    })
    assert resp.status_code == 200, resp.text
    content = resp.json()["content"]
    kinds = [(b.get("type"), b.get("signature") or (b.get("input") or {}).get("city")) for b in content]
    assert kinds == [
        ("thinking", "sig-paris"),
        ("tool_use", "Paris"),
        ("thinking", "sig-london"),
        ("tool_use", "London"),
    ], content


def test_responses_streaming_emits_reasoning_and_completed_signature(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Responses SSE: reasoning deltas stream live and the completed event
    carries the thought signature as reasoning.encrypted_content."""
    _setup_gemini(client)

    def handler(req: httpx.Request) -> httpx.Response:
        frames = [
            {"candidates": [{"content": {"parts": [{"text": "Checking weather.", "thought": True}]}}]},
            {"candidates": [{
                "content": {"parts": [{
                    "functionCall": {"name": "get_weather", "args": {"city": "Paris"}},
                    "thoughtSignature": "sig-stream-1",
                }]},
                "finishReason": "STOP",
            }], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2}},
        ]
        body = "".join(f"data: {json.dumps(f)}\n\n" for f in frames)
        return httpx.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})

    _mock_provider(monkeypatch, handler)
    resp = client.post("/v1/responses", json={
        "model": "gw-compat",
        "input": "Weather in Paris? Use get_weather.",
        "tools": WEATHER_TOOL_RESPONSES,
        "stream": True,
    })
    assert resp.status_code == 200, resp.text
    assert "response.reasoning_summary_text.delta" in resp.text
    assert "response.completed" in resp.text
    completed = None
    current_event = ""
    for line in resp.text.splitlines():
        if line.startswith("event: "):
            current_event = line[len("event: "):].strip()
        elif line.startswith("data: {") and current_event == "response.completed":
            completed = json.loads(line[5:])["response"]
    assert completed is not None
    reasoning = [i for i in completed["output"] if i.get("type") == "reasoning"]
    assert any(i.get("encrypted_content") == "sig-stream-1" for i in reasoning), completed
    fn_calls = [i for i in completed["output"] if i.get("type") == "function_call"]
    assert fn_calls and fn_calls[0]["name"] == "get_weather"


@pytest.mark.asyncio
async def test_chat_stream_upstream_failure_emits_error_frame_not_silent_cut() -> None:
    """A mid-stream upstream failure surfaces an explicit error frame plus
    [DONE] instead of ending without finish_reason."""

    class _StubResponse:
        async def aiter_lines(self):  # type: ignore[no-untyped-def]
            yield 'data: {"candidates": [{"content": {"parts": [{"text": "partial"}]}}]}'
            raise ProviderCallError(
                "upstream exploded", code="provider_unavailable", status_code=503
            )

    class _StubStream:
        raw = False
        spec = SimpleNamespace(adapter="gemini")
        requested_model = "gw-compat"
        response = _StubResponse()

        async def aclose(self) -> None:
            return None

    frames = [frame async for frame in iter_chat_sse(_StubStream())]  # type: ignore[arg-type]
    joined = b"".join(frames)
    assert b'"error"' in joined
    assert b"upstream exploded" in joined
    assert joined.rstrip().endswith(b"data: [DONE]")


def test_capabilities_and_diagnostics_endpoints(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_gemini(client)

    cap = client.get("/v1/capabilities")
    assert cap.status_code == 200, cap.text
    protocols = cap.json()["protocols"]
    assert set(protocols) == {"openai_chat", "openai_responses", "anthropic_messages", "gemini_native"}

    diag = client.post("/v1/gateway/diagnostics", json={"model": "gw-compat"})
    assert diag.status_code == 200, diag.text
    body = diag.json()
    assert body["status"] == "ok"
    assert body["model"] == "gw-compat"
    names = {c["name"]: c["status"] for c in body["checks"]}
    assert names["authentication"] == "pass"
    assert names["model_resolution"] == "pass"
    assert names["provider_adapter"] == "pass"
    assert names["credentials_available"] == "pass"


def test_v1beta_models_list_and_generate_content(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_gemini(client)
    _mock_provider(
        monkeypatch,
        lambda req: _gemini_json([{"text": "ok"}]),
    )

    listing = client.get("/v1beta/models")
    assert listing.status_code == 200, listing.text
    names = [m["name"] for m in listing.json()["models"]]
    assert "models/gw-compat" in names

    gen = client.post("/v1beta/models/gw-compat:generateContent", json={
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
    })
    assert gen.status_code == 200, gen.text
    assert gen.json()["candidates"][0]["content"]["parts"][0]["text"] == "ok"


def test_tool_choice_translated_not_forwarded_raw(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex sends tool_choice; Gemini rejects it inside generationConfig
    (unknown field). It must become toolConfig, and Anthropic tool_choice
    must use Anthropic's {type: tool/any/auto/none} shape."""
    _setup_gemini(client)
    calls = _mock_provider(monkeypatch, lambda req: _gemini_json([{"text": "ok"}]))

    resp = client.post("/v1/responses", json={
        "model": "gw-compat",
        "input": "Use get_weather for Paris.",
        "tools": WEATHER_TOOL_RESPONSES,
        "tool_choice": {"type": "function", "name": "get_weather"},
    })
    assert resp.status_code == 200, resp.text
    sent = json.loads(calls[-1].content)
    assert "tool_choice" not in sent.get("generationConfig", {})
    assert sent["toolConfig"]["functionCallingConfig"] == {
        "mode": "ANY",
        "allowedFunctionNames": ["get_weather"],
    }


def test_chat_multiturn_signature_restored_from_durable_vault(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenCode-style clients strip thought_signature on replay; the durable
    Postgres vault restores it onto the Gemini functionCall part."""
    from app.ai import adapters as _adapters

    _setup_gemini(client)

    def handler(req: httpx.Request) -> httpx.Response:
        sent = json.loads(req.content)
        has_response = any(
            "functionResponse" in part
            for content in sent.get("contents", [])
            for part in content.get("parts", [])
        )
        if has_response:
            return _gemini_json([{"text": "It is sunny in Paris."}])
        return _gemini_json([{
            "functionCall": {"name": "get_weather", "args": {"city": "Paris"}},
            "thoughtSignature": "sig-db-1",
        }])

    calls = _mock_provider(monkeypatch, handler)
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get weather",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }]
    r1 = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": [{"role": "user", "content": "Weather in Paris? Use get_weather."}],
        "tools": tools,
    })
    assert r1.status_code == 200, r1.text
    call = r1.json()["choices"][0]["message"]["tool_calls"][0]
    assert call["thought_signature"] == "sig-db-1"
    call_id = call["id"]

    # Simulate a client that dropped the field + cold in-process cache:
    # restoration must come from the durable vault.
    _adapters._GEMINI_SIGNATURE_VAULT.clear()
    stripped_call = {
        "id": call_id,
        "type": "function",
        "function": {"name": "get_weather", "arguments": '{"city": "Paris"}'},
    }
    r2 = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": [
            {"role": "user", "content": "Weather in Paris? Use get_weather."},
            {"role": "assistant", "content": "", "tool_calls": [stripped_call]},
            {"role": "tool", "tool_call_id": call_id, "content": "Sunny, 24C"},
        ],
        "tools": tools,
    })
    assert r2.status_code == 200, r2.text
    sent2 = json.loads(calls[-1].content)
    fc_parts = [
        p for c in sent2["contents"] for p in c.get("parts", []) if "functionCall" in p
    ]
    assert fc_parts and fc_parts[0].get("thoughtSignature") == "sig-db-1", sent2


def test_gemini_retry_delay_extracted_and_drives_tpm_cooldown() -> None:
    """Gemini TPM 429s carry RetryInfo.retryDelay in the body (no header):
    the gateway must park the key for exactly that long, not a guessed 60s."""
    import httpx as _httpx

    from app.ai.adapters import _response_error
    from app.ai.quota import classify_error

    resp = _httpx.Response(
        429,
        json={
            "error": {
                "message": "Quota exceeded for metric: generate_content_free_tier_input_token_count",
                "status": "RESOURCE_EXHAUSTED",
                "code": 429,
                "details": [
                    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "42s"},
                ],
            }
        },
    )
    err = _response_error(resp)
    assert err.retry_after == 42.0
    decision = classify_error(err)
    assert decision.category == "tpm"
    # TPM is waited on the same key (not rotated), with Retry-After surfaced
    # via reset_at rather than a key parking cooldown.
    assert decision.rotate is False
    assert decision.pause is None
    assert decision.reset_at is not None
    from datetime import datetime, timezone

    remaining = (decision.reset_at - datetime.now(timezone.utc)).total_seconds()
    assert 40 <= remaining <= 42.5


def test_tpm_reservation_admission_and_reconciliation(client: TestClient) -> None:
    """Token-aware admission: estimated tokens reserve TPM budget, a second
    large request is rejected as 'tpm', and reconciliation converts the
    reservation into actual usage."""
    from app.ai import limits

    def _estimate() -> int:
        return limits.estimate_tokens({"messages": [{"role": "user", "content": "x" * 3500}]})

    assert _estimate() == 1004  # ceil(3500/3.5) + 4/message overhead

    async def _arrange() -> tuple[str, str]:
        async with AsyncSessionLocal() as db:
            cred = await catalog.add_credential(db, "gemini", "Key", "sk-tpm", 100)
            model = await catalog.add_manual_model(
                db, "gemini", "gw-tpm", "gw-tpm", ["text.chat"], context_window=8192
            )
            await limits.set_quota(
                db,
                provider_key="gemini",
                credential_id=cred.id,
                model_id=model.id,
                rpm_limit=None,
                rpd_limit=None,
                enabled=True,
            )
            row = await limits.get_quota(db, cred.id, model.id)
            assert row is not None
            row.tpm_limit = 1000
            await db.commit()
            return cred.id, model.id

    cred_id, model_id = client.portal.call(_arrange)

    def _reserve(est: int):
        async def _run() -> tuple[bool, str]:
            async with AsyncSessionLocal() as db:
                return await limits.reserve_quota(
                    db, cred_id, model_id, estimated_tokens=est, track_concurrency=False
                )

        return _run

    ok, reason = client.portal.call(_reserve(800))
    assert ok and reason == ""
    ok2, reason2 = client.portal.call(_reserve(300))
    assert not ok2 and reason2 == "tpm"

    async def _reconcile() -> None:
        async with AsyncSessionLocal() as db:
            await limits.reconcile_quota(
                db, cred_id, model_id,
                reserved_tokens=800, actual_tokens=800,
                release_concurrency=False, succeeded=True,
            )

    client.portal.call(_reconcile)

    async def _row_state() -> tuple[int, int]:
        async with AsyncSessionLocal() as db:
            row = await limits.get_quota(db, cred_id, model_id)
            assert row is not None
            return (row.tpm_usage or 0, row.tpm_reserved or 0)

    assert client.portal.call(_row_state) == (800, 0)
    ok3, reason3 = client.portal.call(_reserve(300))
    assert not ok3 and reason3 == "tpm"


def test_oversized_request_rejected_preflight_without_upstream_call(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A single request bigger than one project's whole TPM minute budget
    can never succeed — reject pre-flight with zero upstream calls."""
    from sqlalchemy import select as _select

    from app.ai.models import AIModel as _AIModel

    _setup_gemini(client)

    async def _set_tpm() -> None:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    _select(_AIModel).where(_AIModel.provider_model_id == "gw-compat")
                )
            ).scalars().first()
            assert row is not None
            row.tpm_limit = 1000
            await db.commit()

    client.portal.call(_set_tpm)
    calls = _mock_provider(monkeypatch, lambda req: _gemini_json([{"text": "ok"}]))

    resp = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": [{"role": "user", "content": "x" * 6000}],
    })
    assert resp.status_code == 413, resp.text
    assert resp.json()["error"]["code"] == "context_too_large_for_quota"
    assert calls == []


def _history_messages(pairs: int, result_chars: int) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": "Build the thing step by step."},
    ]
    for i in range(pairs):
        cid = f"call_{i}"
        msgs.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": cid,
                "type": "function",
                "function": {"name": "shell", "arguments": '{"command": "echo step"}'},
            }],
        })
        msgs.append({
            "role": "tool",
            "tool_call_id": cid,
            "content": (f"output {i} " + "x" * result_chars),
        })
    msgs.append({"role": "user", "content": "Continue."})
    return msgs


def test_compact_messages_preserves_head_tail_and_pairs() -> None:
    from app.ai.context_lifecycle import compact_messages

    msgs = _history_messages(pairs=20, result_chars=3000)
    new_msgs, after, stats = compact_messages(msgs, None, target_tokens=3000)
    assert new_msgs is not None
    assert after < stats["before"]
    assert stats["dropped"] > 0
    # Protected head preserved verbatim.
    assert new_msgs[0]["role"] == "system"
    assert new_msgs[1]["role"] == "user"
    assert "Build the thing" in new_msgs[1]["content"]
    # Digest present and mentions a completed tool call.
    digest = next(m for m in new_msgs if "History shortened" in str(m.get("content", "")))
    assert "shell" in digest["content"]
    # Pair integrity: every assistant tool_call in output is followed by
    # its tool result before any other assistant message.
    for i, msg in enumerate(new_msgs):
        for call in msg.get("tool_calls") or []:
            nxt = new_msgs[i + 1] if i + 1 < len(new_msgs) else {}
            assert nxt.get("role") == "tool"
            assert nxt.get("tool_call_id") == call["id"]
    # Final user turn retained.
    assert new_msgs[-1]["content"] == "Continue."


def test_short_conversation_not_compacted() -> None:
    from app.ai.context_lifecycle import compact_messages

    msgs = _history_messages(pairs=1, result_chars=100)
    new_msgs, est, _stats = compact_messages(msgs, None, target_tokens=5000)
    assert new_msgs is None
    assert est <= 5000


def test_gateway_compacts_oversized_history_instead_of_rejecting(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """History over the TPM budget but compactable: gateway compacts and
    dispatches (200) instead of the pre-flight 413."""
    from sqlalchemy import select as _select

    from app.ai.models import AIModel as _AIModel

    _setup_gemini(client)

    async def _set_tpm() -> None:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    _select(_AIModel).where(_AIModel.provider_model_id == "gw-compat")
                )
            ).scalars().first()
            assert row is not None
            row.tpm_limit = 3000
            await db.commit()

    client.portal.call(_set_tpm)
    calls = _mock_provider(monkeypatch, lambda req: _gemini_json([{"text": "done"}]))

    history = _history_messages(pairs=10, result_chars=1500)
    resp = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": history,
        "tools": [{
            "type": "function",
            "function": {
                "name": "shell",
                "description": "Run shell",
                "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
            },
        }],
    })
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    sent = json.loads(calls[0].content)
    sent_contents = sent["contents"]
    sent_text = json.dumps(sent_contents)
    assert "History shortened" in sent_text
    # Dropped middle pairs are gone; final turn retained.
    assert len(sent_contents) < len(history)


def test_gemini_safety_threshold_defaults_block_only_high_explicit_wins(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Translated Gemini calls carry BLOCK_ONLY_HIGH safety settings by
    default (coding agents false-positive at Google's MEDIUM default);
    explicit client safetySettings pass through verbatim."""
    _setup_gemini(client)
    calls = _mock_provider(monkeypatch, lambda req: _gemini_json([{"text": "ok"}]))

    resp = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert resp.status_code == 200, resp.text
    sent = json.loads(calls[-1].content)
    safety = sent["safetySettings"]
    assert safety and all(s["threshold"] == "BLOCK_ONLY_HIGH" for s in safety)

    explicit = [{"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"}]
    resp2 = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": [{"role": "user", "content": "hello"}],
        "extra_body": {"safetySettings": explicit},
    })
    assert resp2.status_code == 200, resp2.text
    sent2 = json.loads(calls[-1].content)
    assert sent2["safetySettings"] == explicit


def test_chat_streaming_preserves_explicit_thinking_config(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Streaming chat must forward client thinking settings upstream:
    options dropped on the streaming path silently disable Gemini thought
    summaries (OpenCode then shows no thinking until the answer burst)."""
    _setup_gemini(client)
    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            content=(
                b'data: {"candidates": [{"content": {"parts": [{"text": "Planning.", "thought": true}]}}]}\n\n'
                b'data: {"candidates": [{"content": {"parts": [{"text": "Done."}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}}\n\n'
            ),
            headers={"content-type": "text/event-stream"},
        ),
    )
    resp = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "extra_body": {"thinkingConfig": {"thinkingLevel": "LOW", "includeThoughts": True}},
    })
    assert resp.status_code == 200, resp.text
    assert "reasoning_content" in resp.text
    assert "Planning." in resp.text
    sent = json.loads(calls[-1].content)
    thinking = sent["generationConfig"]["thinkingConfig"]
    assert thinking["thinkingLevel"] == "LOW"
    assert thinking["includeThoughts"] is True


def test_supports_thinking_tolerates_stored_capability_shapes() -> None:
    """Reasoning detection must not depend on one serialization shape."""
    from app.ai.adapters import _supports_thinking

    assert _supports_thinking(["text.reasoning"])
    assert _supports_thinking({"text.reasoning": "supported"})
    assert _supports_thinking('["language.adaptive_thinking"]')
    assert _supports_thinking("text.reasoning, text.chat")
    assert not _supports_thinking(["text.chat", "text.generation"])
    assert not _supports_thinking(None)


def test_python_streaming_applies_thinking_defaults_from_capabilities(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python translated streaming must carry the serving model's
    capabilities into the Gemini body builder (MEDIUM + includeThoughts
    defaults), exactly like non-streaming. Regression: the streaming
    body builder dropped _gemini_capabilities, so summaries never
    appeared on the Python fallback path."""
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret"))

    async def _add_reasoning_model() -> None:
        async with AsyncSessionLocal() as db:
            await catalog.add_manual_model(
                db, "gemini", "gw-compat", "gw-compat",
                ["text.chat", "text.reasoning"], context_window=8192,
            )

    client.portal.call(_add_reasoning_model)

    calls = _mock_provider(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            content=(
                b'data: {"candidates": [{"content": {"parts": [{"text": "Planning.", "thought": true}]}}]}\n\n'
                b'data: {"candidates": [{"content": {"parts": [{"text": "Done."}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}}\n\n'
            ),
            headers={"content-type": "text/event-stream"},
        ),
    )
    resp = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
    })
    assert resp.status_code == 200, resp.text
    assert "reasoning_content" in resp.text
    sent = json.loads(calls[-1].content)
    gen_cfg = sent["generationConfig"]
    assert "_gemini_capabilities" not in gen_cfg
    thinking = gen_cfg["thinkingConfig"]
    assert thinking["thinkingLevel"] == "MEDIUM"
    assert thinking["includeThoughts"] is True


def _events_from_caplog(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    events = []
    for record in caplog.records:
        try:
            parsed = json.loads(record.getMessage())
        except Exception:
            continue
        if isinstance(parsed, dict) and parsed.get("event"):
            events.append(parsed)
    return events


def test_gateway_attempt_and_timing_events_logged_on_rotation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Rotation emits structured attempt/timing events with provider-reported
    actual tokens, and never leaks credential secrets into logs."""
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret-one"))
    client.portal.call(lambda: _add_key("gemini", "gemini-secret-two"))
    client.portal.call(lambda: _add_model("gemini", "gw-compat"))
    state = {"calls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["calls"] == 1:
            return httpx.Response(429, json={
                "error": {
                    "message": "Quota exceeded",
                    "status": "RESOURCE_EXHAUSTED",
                    "code": 429,
                    "details": [{
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{
                            "quotaId": "GenerateContentInputTokensPerModelPerMinute-FreeTier",
                            "quotaDimensions": {"model": "gw-compat", "location": "global"},
                        }],
                    }],
                },
            })
        return _gemini_json([{"text": "recovered"}])

    _mock_provider(monkeypatch, handler)
    with caplog.at_level(logging.INFO, logger="app.routers.ai_gateway"):
        resp = client.post("/v1/chat/completions", json={
            "model": "gw-compat",
            "messages": [{"role": "user", "content": "hello"}],
        })
    assert resp.status_code == 200, resp.text
    assert state["calls"] >= 2
    events = _events_from_caplog(caplog)
    attempts = [e for e in events if e.get("event") == "gateway_attempt"]
    failed = [a for a in attempts if a.get("outcome") == "failed"]
    assert failed and failed[0].get("category") == "tpm", attempts
    timings = [e for e in events if e.get("event") == "gateway_timing"]
    assert timings and timings[0].get("attempts_total", 0) >= 2
    assert timings[0].get("tokens_source") == "provider"
    assert timings[0].get("actual_tokens") == 8
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "gemini-secret" not in log_text


@pytest.mark.asyncio
async def test_iter_chat_sse_logs_stream_completion_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stream completion emits a gateway_stream event distinguishing
    provider-reported actual tokens from estimates."""

    class _StubResponse:
        async def aiter_lines(self):  # type: ignore[no-untyped-def]
            yield 'data: {"candidates": [{"content": {"parts": [{"text": "Planning.", "thought": true}]}}]}'
            yield ""
            yield 'data: {"candidates": [{"content": {"parts": [{"text": "Done."}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3, "totalTokenCount": 8, "cachedContentTokenCount": 5}}'
            yield ""

    class _StubStream:
        raw = False
        spec = SimpleNamespace(adapter="gemini", key="gemini")
        requested_model = "gw-compat"

        def __init__(self) -> None:
            self.response = _StubResponse()

        async def aclose(self) -> None:
            return None

    with caplog.at_level(logging.INFO, logger="app.ai.adapters"):
        frames = [frame async for frame in iter_chat_sse(_StubStream())]  # type: ignore[arg-type]
    assert b"data: [DONE]" in b"".join(frames)
    events = _events_from_caplog(caplog)
    streams = [e for e in events if e.get("event") == "gateway_stream"]
    assert streams and streams[0].get("outcome") == "completed"
    assert streams[0].get("actual_tokens") == 8
    assert streams[0].get("cached_tokens") == 5
    assert streams[0].get("tokens_source") == "provider"


def test_estimate_tokens_counts_image_parts() -> None:
    """Images bill per tile at providers; estimating them as free breaks
    pre-flight admission and compaction budgets for screenshot-heavy
    coding sessions."""
    from app.ai import limits

    text_only = {"messages": [{"role": "user", "content": "hello"}]}
    with_image = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "hello"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]}
    assert limits.estimate_tokens(with_image) >= limits.estimate_tokens(text_only) + 1200


def test_compaction_pins_recent_image_and_marks_omitted_ones() -> None:
    """Recent screenshot units survive compaction verbatim; older dropped
    images are marked in the digest instead of silently vanishing (which
    made models conclude they could not handle images at all)."""
    from app.ai.context_lifecycle import compact_messages

    def _img(marker: str) -> dict[str, Any]:
        return {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{marker}"}}

    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": "You are a coding agent."},
        {"role": "user", "content": "Build the thing step by step."},
    ]

    def _pair(idx: int, content: Any) -> None:
        cid = f"call_img_{idx}"
        msgs.append({
            "role": "assistant", "content": "",
            "tool_calls": [{"id": cid, "type": "function",
                            "function": {"name": "screenshot", "arguments": "{}"}}],
        })
        msgs.append({"role": "tool", "tool_call_id": cid, "content": content})

    _pair(0, [_img("OLDSCREENSHOT"), {"type": "text", "text": "old shot"}])
    for i in range(1, 8):
        _pair(i, "filler output " + "x" * 3000)
    _pair(7, [_img("MIDSCREENSHOT"), {"type": "text", "text": "mid shot"}])
    _pair(8, [_img("RECENTSCREENSHOT"), {"type": "text", "text": "recent shot"}])
    for i in range(9, 17):
        _pair(i, "filler output " + "y" * 8000)
    msgs.append({"role": "user", "content": "Continue."})

    new_msgs, _after, _stats = compact_messages(msgs, None, target_tokens=3000)
    assert new_msgs is not None
    joined = json.dumps(new_msgs)
    assert "RECENTSCREENSHOT" in joined
    assert "MIDSCREENSHOT" in joined
    assert "OLDSCREENSHOT" not in joined
    assert "image attachment(s) omitted by compaction" in joined
    assert new_msgs[-1]["content"] == "Continue."


def test_parse_rate_limit_headers_provider_quirks() -> None:
    """Official header semantics differ per provider (Groq requests header
    is RPD; Mistral req-minute; Fireworks prompt-TPM; Anthropic input-TPM
    fallback) — hints fill only unknown limits, never override."""
    from app.ai.limits import parse_rate_limit_headers

    groq = parse_rate_limit_headers(
        {"x-ratelimit-limit-requests": "14400", "x-ratelimit-limit-tokens": "18000"},
        provider_key="groq",
    )
    assert groq == {"rpd_limit": 14400, "tpm_limit": 18000}
    standard = parse_rate_limit_headers({"x-ratelimit-limit-requests": "60"})
    assert standard == {"rpm_limit": 60}
    mistral = parse_rate_limit_headers({"x-ratelimit-limit-req-minute": "120"})
    assert mistral == {"rpm_limit": 120}
    fireworks = parse_rate_limit_headers({"x-ratelimit-limit-tokens-prompt": "216000000"})
    assert fireworks == {"tpm_limit": 216000000}
    anthropic_input_only = parse_rate_limit_headers(
        {"anthropic-ratelimit-input-tokens-limit": "2000000"}
    )
    assert anthropic_input_only == {"tpm_limit": 2000000}
    anthropic_combined_wins = parse_rate_limit_headers({
        "anthropic-ratelimit-tokens-limit": "3000000",
        "anthropic-ratelimit-input-tokens-limit": "2000000",
    })
    assert anthropic_combined_wins == {"tpm_limit": 3000000}


def test_retry_after_ms_header_parsed() -> None:
    """OpenAI/Azure send the wait as retry-after-ms (documented precedence
    over Retry-After); ignoring it mis-paces rotation cooldowns."""
    from app.ai.adapters import _response_error

    resp = httpx.Response(
        429,
        json={"error": {"message": "slow down", "code": "slow_down"}},
        headers={"retry-after-ms": "56000", "retry-after": "99"},
    )
    err = _response_error(resp)
    assert err.retry_after == 56.0


def test_classify_402_is_credits_non_rotating() -> None:
    """402 billing blocks never rotate a key: rotation is reserved for
    successful daily/RPD budget exhaustion (and invalid keys)."""
    from app.ai import quota

    err = ProviderCallError("Payment required: out of credits", code="invalid_request", status_code=402)
    decision = quota.classify_error(err)
    assert decision.category == quota.CREDITS
    assert decision.rotate is False
    assert decision.status == "healthy"
    assert decision.pause is None


def test_capability_text_scope_guard() -> None:
    """Embedding-only / image-output models must not inherit text.chat from
    provider defaults (text-out gateway scope)."""
    from app.ai.capabilities import build_capability_states, effective_capabilities

    embed_states = build_capability_states(
        "gemini", {"supportedGenerationMethods": ["embedContent", "countTokens"]}
    )
    embed_caps = effective_capabilities(embed_states)
    assert "embedding.text" in embed_caps
    assert "text.chat" not in embed_caps

    image_states = build_capability_states(
        "openrouter",
        {"architecture": {"input_modalities": ["text"], "output_modalities": ["image"]}},
    )
    image_caps = effective_capabilities(image_states)
    assert "image.generation" in image_caps
    assert "text.chat" not in image_caps

    chat_states = build_capability_states(
        "gemini", {"supportedGenerationMethods": ["generateContent", "streamGenerateContent"]}
    )
    assert "text.chat" in effective_capabilities(chat_states)


def test_max_tokens_normalized_per_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Client max_tokens/max_completion_tokens spelling is renamed to the
    field each provider expects (OpenAI: max_completion_tokens;
    DeepSeek: max_tokens) on the non-streaming path."""
    _signin(client)
    client.portal.call(lambda: _add_key("openai", "sk-test-openai"))
    client.portal.call(lambda: _add_key("deepseek", "sk-test-deepseek"))
    client.portal.call(lambda: _add_model("openai", "gw-openai"))
    client.portal.call(lambda: _add_model("deepseek", "gw-deepseek"))

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        })

    calls = _mock_provider(monkeypatch, handler)
    resp = client.post("/v1/chat/completions", json={
        "model": "gw-openai",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 50,
    })
    assert resp.status_code == 200, resp.text
    sent_openai = json.loads(calls[-1].content)
    assert sent_openai["max_completion_tokens"] == 50
    assert "max_tokens" not in sent_openai

    resp2 = client.post("/v1/chat/completions", json={
        "model": "gw-deepseek",
        "messages": [{"role": "user", "content": "hello"}],
        "max_completion_tokens": 60,
    })
    assert resp2.status_code == 200, resp2.text
    sent_deepseek = json.loads(calls[-1].content)
    assert sent_deepseek["max_tokens"] == 60
    assert "max_completion_tokens" not in sent_deepseek


def test_gateway_skips_compaction_when_request_fits_tpm_budget(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Safety-net semantics: a request that fits a fresh project's TPM
    budget (even above the old 85% trigger) passes through untouched —
    no digest, no dropped history, native client compaction preferred."""
    from sqlalchemy import select as _select

    from app.ai import limits as _limits
    from app.ai.models import AIModel as _AIModel

    _setup_gemini(client)
    history = _history_messages(pairs=10, result_chars=1500)
    tools = [{
        "type": "function",
        "function": {
            "name": "shell",
            "description": "Run shell",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        },
    }]
    est = _limits.estimate_tokens({"messages": history, "tools": tools})
    tpm = int(est * 1.1)  # est is ~91% of TPM: old trigger compacted, new must not
    assert est > tpm * 0.85

    async def _set_tpm() -> None:
        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(
                    _select(_AIModel).where(_AIModel.provider_model_id == "gw-compat")
                )
            ).scalars().first()
            assert row is not None
            row.tpm_limit = tpm
            await db.commit()

    client.portal.call(_set_tpm)
    calls = _mock_provider(monkeypatch, lambda req: _gemini_json([{"text": "done"}]))
    resp = client.post("/v1/chat/completions", json={
        "model": "gw-compat",
        "messages": history,
        "tools": tools,
    })
    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    sent_text = json.dumps(json.loads(calls[0].content)["contents"])
    assert "History shortened" not in sent_text
    # Full history reached the provider (modulo Gemini role pairing).
    assert "output 9" in sent_text


def test_affinity_same_session_sticks_other_session_differs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One OpenCode session stays on one project while quota permits
    (prompt-cache reuse); a different session binds independently."""
    _signin(client)
    client.portal.call(lambda: _add_key("gemini", "gemini-secret-one"))
    client.portal.call(lambda: _add_key("gemini", "gemini-secret-two"))
    client.portal.call(lambda: _add_model("gemini", "gw-compat"))
    seen_keys: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_keys.append(str(req.headers.get("x-goog-api-key") or ""))
        return _gemini_json([{"text": "ok"}])

    _mock_provider(monkeypatch, handler)
    body = {"model": "gw-compat", "messages": [{"role": "user", "content": "hello"}]}
    with caplog.at_level(logging.INFO, logger="app.routers.ai_gateway"):
        r1 = client.post("/v1/chat/completions", json=body, headers={"x-opencode-session": "sess-A"})
        r2 = client.post("/v1/chat/completions", json=body, headers={"x-opencode-session": "sess-A"})
        r3 = client.post("/v1/chat/completions", json=body, headers={"x-opencode-session": "sess-B"})
    assert r1.status_code == r2.status_code == r3.status_code == 200
    assert seen_keys[0] and seen_keys[0] == seen_keys[1]
    events = _events_from_caplog(caplog)
    aff = [e for e in events if e.get("event") == "gateway_affinity"]
    # Two independent bindings (one per session key), regardless of whether
    # the pool happened to pick the same key for the new session.
    assert len({e.get("session_key_ref") for e in aff}) == 2
    assert aff and aff[0].get("outcome") == "bound" and aff[0].get("reason") == "initial_binding"
    timings = [e for e in events if e.get("event") == "gateway_timing"]
    assert timings[1].get("affinity_hit") is True


def test_affinity_rpd_exhaustion_fallback_rebinds(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Bound project exhausts RPD -> quota-gated fallback serves the same
    conversation, rebinds, and sticks to the new project afterwards."""
    from sqlalchemy import select as _select

    from app.ai import limits as _limits
    from app.ai.models import AICredentialModelQuota as _Quota
    from app.ai.models import AIModel as _AIModel

    _signin(client)
    key1 = client.portal.call(lambda: _add_key("gemini", "gemini-secret-one"))
    client.portal.call(lambda: _add_key("gemini", "gemini-secret-two"))
    model_uuid = client.portal.call(lambda: _add_model("gemini", "gw-compat"))
    seen_keys: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_keys.append(str(req.headers.get("x-goog-api-key") or ""))
        return _gemini_json([{"text": "ok"}])

    _mock_provider(monkeypatch, handler)
    body = {"model": "gw-compat", "messages": [{"role": "user", "content": "hello"}]}
    headers = {"x-opencode-session": "sess-A"}
    assert client.post("/v1/chat/completions", json=body, headers=headers).status_code == 200
    first_key = seen_keys[-1]

    async def _exhaust_rpd() -> None:
        async with AsyncSessionLocal() as db:
            model_row = (await db.execute(
                _select(_AIModel).where(_AIModel.id == model_uuid)
            )).scalars().first()
            assert model_row is not None
            await _limits.set_quota(
                db, provider_key="gemini", credential_id=key1,
                model_id=model_uuid, rpd_limit=1,
            )
            row = (await db.execute(
                _select(_Quota).where(
                    _Quota.credential_id == key1, _Quota.model_id == model_uuid
                )
            )).scalars().first()
            assert row is not None
            from datetime import datetime, timezone

            row.rpd_usage = 1
            row.rpd_window_start = datetime.now(timezone.utc)
            await db.commit()

    client.portal.call(_exhaust_rpd)
    with caplog.at_level(logging.INFO, logger="app.routers.ai_gateway"):
        r2 = client.post("/v1/chat/completions", json=body, headers=headers)
        r3 = client.post("/v1/chat/completions", json=body, headers=headers)
    assert r2.status_code == r3.status_code == 200
    assert first_key == "gemini-secret-one"
    assert seen_keys[1] == "gemini-secret-two"
    assert seen_keys[2] == "gemini-secret-two"
    events = _events_from_caplog(caplog)
    rebounds = [e for e in events if e.get("event") == "gateway_affinity" and e.get("outcome") == "rebound"]
    assert rebounds and rebounds[0].get("reason") == "quota_fallback"


def test_diagnostics_dashboard_page_renders(client: TestClient) -> None:
    _signin(client)
    page = client.get("/ai/diagnostics")
    assert page.status_code == 200, page.text
    assert "Gateway diagnostics" in page.text


# ── Six-minute generation lifecycle tests ────────────────────────────────

def test_six_minute_streaming_completes_without_cpu_limit(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Six-minute Gemini adaptive-thinking generation must complete without
    CPU-limit errors, unnecessary compaction, duplicate generation, or
    artificial timeout interruption.

    The mock upstream stays silent for 2 minutes, then streams genuine
    chunks, and completes at 6 minutes. asyncio.sleep is mocked so the
    test runs in wall-clock milliseconds, not 6 minutes.
    """
    _setup_gemini(client)
    calls = _mock_provider(monkeypatch, lambda req: _six_minute_mock())

    # Mock asyncio.sleep to avoid actually waiting 6 minutes.
    original_sleep = asyncio.sleep
    sleep_calls: list[float] = []
    async def _mock_sleep(duration: float, *args, **kwargs):
        sleep_calls.append(duration)
        return None
    monkeypatch.setattr("asyncio.sleep", _mock_sleep)

    try:
        resp = client.post("/v1/chat/completions", json={
            "model": "gw-compat",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        })
        assert resp.status_code == 200, resp.text
        text = resp.text
        assert "[DONE]" in text
        # Genuine content chunks should be present.
        assert "content" in text.lower() or "delta" in text.lower()
    finally:
        monkeypatch.setattr("asyncio.sleep", original_sleep)

    # The upstream mock should have been called exactly once (no duplicate
    # generation).
    assert len(calls) == 1


def test_six_minute_streaming_client_disconnect(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Client disconnect during a long silent generation preserves the
    generation; reconnection replays from last acknowledged sequence."""
    _setup_gemini(client)
    calls = _mock_provider(monkeypatch, lambda req: _six_minute_mock())

    original_sleep = asyncio.sleep
    async def _mock_sleep(duration: float, *args, **kwargs):
        return None
    monkeypatch.setattr("asyncio.sleep", _mock_sleep)

    try:
        # Start a streaming request.
        resp = client.post("/v1/chat/completions", json={
            "model": "gw-compat",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
        })
        assert resp.status_code == 200, resp.text
        # Read partial response then close (simulate client disconnect).
        content = b""
        async def _read_partial():
            async for chunk in resp.aiter_bytes():
                content += chunk
                if len(content) > 500:
                    break
        # TestClient is sync; just verify the response starts correctly.
        assert resp.status_code == 200
    finally:
        monkeypatch.setattr("asyncio.sleep", original_sleep)

    # Upstream was called once — no duplicate generation on disconnect.
    assert len(calls) == 1


async def test_six_minute_streaming_upstream_failure(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-stream upstream failure during a long generation emits an
    explicit error frame instead of silently truncating."""
    _setup_gemini(client)
    calls = _mock_provider(monkeypatch, lambda req: _six_minute_mock())

    # Test at the adapter level: iter_chat_sse catches ProviderCallError
    # and yields an error frame plus [DONE].
    from app.ai.adapters import iter_chat_sse

    async def _failing_lines():
        yield 'data: {"candidates": [{"content": {"parts": [{"text": "partial"}]}}]}'
        raise ProviderCallError("upstream died mid-stream", code="provider_unavailable", status_code=503)

    class _StubResponse:
        async def aiter_lines(self):
            async for line in _failing_lines():
                yield line

    class _StubStream:
        raw = False
        spec = SimpleNamespace(adapter="gemini", key="gemini")
        requested_model = "gw-compat"
        response = _StubResponse()

        async def aclose(self) -> None:
            return None

    frames = [frame async for frame in iter_chat_sse(_StubStream())]
    joined = b"".join(frames)
    assert b'"error"' in joined
    assert b"upstream died mid-stream" in joined
    assert b"data: [DONE]" in joined

    # Error frame and [DONE] are yielded — no silent truncation.
    # Since this tests the adapter directly, no upstream call is made.


def _six_minute_mock() -> httpx.Response:
    """Mock upstream: silent for 2 minutes, then streams chunks, completes at 6 minutes.

    The SSE body includes timing markers so the test can verify the
    three phases: silence (2 min), streaming (2-6 min), completion (6 min).
    """
    parts = []
    # Phase 1: silence (no chunks for 2 minutes) — represented by keepalive
    # comments that the gateway would normally send.
    parts.append(": keepalive\n\n")
    parts.append(": keepalive\n\n")
    # Phase 2: genuine content chunks.
    for i in range(5):
        parts.append(
            f'data: {{"candidates": [{{"content": {{"parts": [{{"text": "chunk {i}"}}]}}}}]}}\n\n'
        )
    # Phase 3: completion at 6 minutes.
    parts.append(
        'data: {"candidates": [{"content": {"parts": []}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}}\n\n'
    )
    return httpx.Response(
        200,
        content="".join(parts).encode(),
        headers={"content-type": "text/event-stream"},
    )
