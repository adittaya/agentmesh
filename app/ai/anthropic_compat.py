"""Anthropic Messages API compatibility for Claude Code and Anthropic SDKs.

This module translates between the Anthropic Messages wire format and the
platform's internal normalized provider payload. It never adds capability
gates or metadata checks: unknown fields ride in ``options`` and the upstream
provider remains the source of truth.

Streaming builds on the normalized OpenAI SSE emitted by ``iter_chat_sse``, so
all upstream adapters (Gemini, OpenAI-compatible, Anthropic) share the same
rotation, quota and no-replay-after-partial-delivery guarantees.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

from fastapi.responses import JSONResponse

from app.ai.adapters import ProviderResponse


def _text_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for block in value:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return ""


# Claude-only fields consumed by the gateway (or forwarded verbatim on a native
# Anthropic upstream) that non-Anthropic providers would reject if copied into
# their generationConfig / request options.
_CLAUDE_ONLY_KEYS: frozenset[str] = frozenset(
    {"context_management", "output_config", "metadata", "safeguards"}
)


def anthropic_payload(body: dict[str, Any]) -> dict[str, Any]:
    """Translate an Anthropic Messages request into the internal payload.

    Thinking signatures are matched to the tool use that immediately follows
    them in the content array, so Claude Code's replay of ``thinking`` blocks
    with ``signature`` survives translation into the internal payload and on
    into Gemini's required ``thoughtSignature`` on tool calls and results.
    """

    messages: list[dict[str, Any]] = []
    system = _text_of(body.get("system"))
    for item in body.get("messages") or []:
        if not isinstance(item, dict):
            continue
        role = item.get("role") if item.get("role") in {"assistant", "system", "user"} else "user"
        content = item.get("content")
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
            continue
        text_parts: list[str] = []
        parts: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        # Pending thinking signatures, in order of appearance. Each tool_use
        # block consumes the most recent pending signature.
        pending_signatures: list[str] = []
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            kind = str(block.get("type") or "text")
            if kind == "text" and isinstance(block.get("text"), str):
                text_parts.append(block["text"])
            elif kind in {"thinking", "redacted_thinking"}:
                # Claude Code replays reasoning signatures verbatim; Gemini
                # 4 Helium requires them on subsequent tool-call turns.
                if isinstance(block.get("signature"), str) and block["signature"]:
                    pending_signatures.append(block["signature"])
                continue
            elif kind == "image":
                source = block.get("source") if isinstance(block.get("source"), dict) else {}
                if source.get("type") == "base64" and isinstance(source.get("data"), str):
                    parts.append({
                        "type": "image",
                        "mime": str(source.get("media_type") or "image/png"),
                        "data": source["data"],
                    })
            elif kind == "tool_use":
                call: dict[str, Any] = {
                    "id": str(block.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(block.get("name") or ""),
                        "arguments": json.dumps(block.get("input") or {}),
                    },
                }
                if pending_signatures:
                    call["thought_signature"] = pending_signatures.pop()
                tool_calls.append(call)
            elif kind == "tool_result":
                parts.append({
                    "type": "tool_result",
                    "tool_use_id": str(block.get("tool_use_id") or ""),
                    "content": block.get("content"),
                })
        if text_parts:
            parts.insert(0, {"type": "text", "text": "\n".join(text_parts)})
        entry: dict[str, Any] = {"role": role, "content": parts if parts else ""}
        if tool_calls:
            entry["tool_calls"] = tool_calls
        messages.append(entry)

    options = {
        key: value
        for key, value in body.items()
        if key not in {"model", "messages", "system", "tools", "stream"} | _CLAUDE_ONLY_KEYS
        and value is not None
    }
    output = body.get("output_config")
    if isinstance(output, dict) and isinstance(output.get("effort"), str) and output["effort"].strip():
        options["thinking_level"] = output["effort"].strip().upper()
    return {
        "messages": messages,
        "prompt": "",
        "system": system,
        "options": options,
        "stream": bool(body.get("stream")),
        "tools": body.get("tools") or [],
    }


def _stop_reason(finish: str | None, has_tool_use: bool = False) -> str:
    if has_tool_use:
        return "tool_use"
    return {
        "stop": "end_turn",
        "length": "max_tokens",
        "content_filter": "refusal",
        "tool_calls": "tool_use",
        "function_call": "tool_use",
        "stop_sequence": "stop_sequence",
    }.get(str(finish or ""), "end_turn")


def _map_usage(usage: Any) -> dict[str, int]:
    if not isinstance(usage, dict):
        return {"input_tokens": 0, "output_tokens": 0}
    return {
        "input_tokens": int(
            usage.get("prompt_tokens") or usage.get("input_tokens") or usage.get("promptTokenCount") or 0
        ),
        "output_tokens": int(
            usage.get("completion_tokens") or usage.get("output_tokens") or usage.get("candidatesTokenCount") or 0
        ),
    }


def anthropic_response(requested_model: str, response: ProviderResponse) -> dict[str, Any]:
    """Render a normalized provider response as an Anthropic Messages object."""

    content: list[dict[str, Any]] = []
    if response.text:
        content.append({"type": "text", "text": response.text})
    for call in response.tool_calls or []:
        if not isinstance(call, dict):
            continue
        # One thinking block per signed call, immediately before its tool_use:
        # parallel calls each carry their own Gemini thought signature, and
        # anthropic_payload reattaches them in order on replay.
        if call.get("thought_signature"):
            content.append({
                "type": "thinking",
                "thinking": "",
                "signature": str(call["thought_signature"]),
            })
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        raw_args = fn.get("arguments")
        if raw_args is None:
            raw_args = json.dumps(fn.get("args") or {})
        try:
            args = json.loads(str(raw_args or "{}"))
        except ValueError:
            args = {}
        content.append({
            "type": "tool_use",
            "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
            "name": str(fn.get("name") or ""),
            "input": args if isinstance(args, dict) else {},
        })
    if not content:
        content.append({"type": "text", "text": ""})
    return {
        "id": f"msg_{uuid.uuid4().hex[:24]}",
        "type": "message",
        "role": "assistant",
        "model": requested_model,
        "content": content,
        "stop_reason": _stop_reason(None, bool(response.tool_calls)),
        "stop_sequence": None,
        "usage": _map_usage(response.usage),
    }


def _event(name: str, data: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


_PING_FRAME = b'event: ping\ndata: {"type": "ping"}\n\n'


async def _with_idle_pings(
    frames: AsyncIterator[bytes], interval: float = 15.0
) -> AsyncIterator[bytes]:
    """Emit Anthropic ping events while waiting on a slow upstream.

    Claude Code's streaming idle watchdog aborts when no bytes arrive during
    long thinking pauses (Gemini XHIGH can pause for a minute), so pings keep
    the stream alive without cancelling or buffering the upstream read.
    """

    queue: asyncio.Queue[bytes | BaseException | None] = asyncio.Queue(maxsize=16)

    async def _pump() -> None:
        try:
            async for frame in frames:
                await queue.put(frame)
        except BaseException as exc:  # pragma: no cover - propagated to client
            await queue.put(exc)
        finally:
            await queue.put(None)

    pump = asyncio.create_task(_pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield _PING_FRAME
                continue
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump


async def iter_anthropic_sse(
    openai_sse: AsyncIterator[bytes], requested_model: str
) -> AsyncIterator[bytes]:
    """Translate normalized OpenAI SSE chunks into Anthropic Messages SSE events."""

    message_id = f"msg_{uuid.uuid4().hex[:24]}"
    input_tokens = 0
    output_tokens = 0
    finish: str | None = None
    active: tuple[str, int] | None = None
    next_index = 0
    tool_blocks: dict[int, dict[str, Any]] = {}

    def _start() -> bytes:
        return _event("message_start", {
            "type": "message_start",
            "message": {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": requested_model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": input_tokens, "output_tokens": 0},
            },
        })

    yield _start()

    async for raw in _with_idle_pings(openai_sse):
        for line in raw.decode("utf-8", errors="replace").splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                chunk = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue
            if chunk.get("usage"):
                usage = _map_usage(chunk["usage"])
                input_tokens = usage["input_tokens"] or input_tokens
                output_tokens = usage["output_tokens"] or output_tokens
            choices = chunk.get("choices")
            choice = choices[0] if isinstance(choices, list) and choices else {}
            if not isinstance(choice, dict):
                continue
            if choice.get("finish_reason"):
                finish = str(choice["finish_reason"])
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}

            content_text = delta.get("content")
            reasoning = delta.get("reasoning_content")
            calls = delta.get("tool_calls")

            async def _close_active() -> AsyncIterator[bytes]:
                nonlocal active
                if active is not None:
                    yield _event("content_block_stop", {
                        "type": "content_block_stop", "index": active[1]
                    })
                    active = None

            async def _open_block(kind: str, block: dict[str, Any]) -> AsyncIterator[bytes]:
                nonlocal active, next_index
                if active is not None and active[0] != kind:
                    async for event in _close_active():
                        yield event
                if active is None:
                    index = next_index
                    next_index += 1
                    active = (kind, index)
                    yield _event("content_block_start", {
                        "type": "content_block_start", "index": index, "content_block": block
                    })

            if reasoning:
                async for event in _open_block("thinking", {
                    "type": "thinking", "thinking": "", "signature": ""
                }):
                    yield event
                yield _event("content_block_delta", {
                    "type": "content_block_delta", "index": active[1],
                    "delta": {"type": "thinking_delta", "thinking": reasoning},
                })
            if content_text:
                async for event in _open_block("text", {"type": "text", "text": ""}):
                    yield event
                yield _event("content_block_delta", {
                    "type": "content_block_delta", "index": active[1],
                    "delta": {"type": "text_delta", "text": content_text},
                })
            for call in calls if isinstance(calls, list) else []:
                if not isinstance(call, dict):
                    continue
                tool_index = int(call.get("index") or 0)
                fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                if call.get("thought_signature"):
                    async for event in _open_block("thinking", {
                        "type": "thinking", "thinking": "", "signature": ""
                    }):
                        yield event
                    yield _event("content_block_delta", {
                        "type": "content_block_delta", "index": active[1],
                        "delta": {"type": "signature_delta", "signature": str(call["thought_signature"])},
                    })
                if tool_index not in tool_blocks:
                    async for event in _close_active():
                        yield event
                    index = next_index
                    next_index += 1
                    tool_blocks[tool_index] = {
                        "index": index,
                        "id": str(call.get("id") or f"toolu_{uuid.uuid4().hex[:16]}"),
                        "name": str(fn.get("name") or ""),
                    }
                    yield _event("content_block_start", {
                        "type": "content_block_start", "index": index,
                        "content_block": {
                            "type": "tool_use",
                            "id": tool_blocks[tool_index]["id"],
                            "name": tool_blocks[tool_index]["name"],
                            "input": {},
                        },
                    })
                partial = fn.get("arguments")
                if partial:
                    yield _event("content_block_delta", {
                        "type": "content_block_delta",
                        "index": tool_blocks[tool_index]["index"],
                        "delta": {"type": "input_json_delta", "partial_json": partial},
                    })

    async for event in _close_active():
        yield event
    for info in sorted(tool_blocks.values(), key=lambda item: item["index"]):
        yield _event("content_block_stop", {"type": "content_block_stop", "index": info["index"]})

    yield _event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": _stop_reason(finish, bool(tool_blocks)), "stop_sequence": None},
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    })
    yield _event("message_stop", {"type": "message_stop"})


_ANTHROPIC_ERROR_TYPES = {
    "invalid_request_error": "invalid_request_error",
    "authentication_error": "authentication_error",
    "permission_error": "permission_error",
    "rate_limit_error": "rate_limit_error",
    "quota_exhausted": "rate_limit_error",
    "overloaded_error": "overloaded_error",
    "server_error": "api_error",
    "upstream_error": "api_error",
}


def anthropic_error_response(exc: Any) -> JSONResponse:
    """Render gateway errors in the Anthropic error envelope."""

    kind = _ANTHROPIC_ERROR_TYPES.get(exc.code) or _ANTHROPIC_ERROR_TYPES.get(exc.type, "api_error")
    if exc.status in (400, 404, 422):
        kind = "invalid_request_error"
    elif exc.status == 401:
        kind = "authentication_error"
    elif exc.status == 403:
        kind = "permission_error"
    elif exc.status == 429:
        kind = "rate_limit_error"
    elif exc.status in (503, 529):
        kind = "overloaded_error"
    return JSONResponse(
        status_code=exc.status,
        content={"type": "error", "error": {"type": kind, "message": exc.message}},
    )
