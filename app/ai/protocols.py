"""Universal AI protocol translation layer.

Translates between any incoming client protocol (OpenAI Chat, OpenAI Responses,
Anthropic Messages, Gemini Native) and the platform's internal normalized
payload, and back again. Any AI client, SDK, or CLI can use the same base URL.

The platform's golden rule applies: if the real provider accepts a valid
request, AgentMesh must not reject, restrict, or unnecessarily rewrite it.
Unknown fields ride in ``options`` and the upstream provider remains the
source of truth.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, AsyncIterator

from app.ai.adapters import ProviderResponse

# ---------------------------------------------------------------------------
# OpenAI Responses API <-> internal payload
# ---------------------------------------------------------------------------

def openai_responses_to_internal(body: dict[str, Any]) -> dict[str, Any]:
    """Translate an OpenAI Responses API request into the internal payload.

    Handles:
      - ``input`` (string or list of message blocks) -> ``messages``
      - ``instructions`` -> system message (inserted first)
      - ``tools`` -> passed through
      - ``previous_response_id`` -> stored in options for context
      - ``stream``, ``temperature``, ``top_p``, ``max_output_tokens`` etc. -> options
    """
    messages: list[dict[str, Any]] = []

    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.insert(0, {"role": "system", "content": instructions})

    raw_input = body.get("input")
    if isinstance(raw_input, str) and raw_input.strip():
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                continue
            role = item.get("role", "user")
            if role not in {"user", "assistant", "system", "tool"}:
                role = "user"
            content = item.get("content", "")
            if isinstance(content, list):
                text_parts: list[str] = []
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        text_parts.append(block["text"])
                content = "\n".join(text_parts)
            messages.append({"role": role, "content": content})

    options: dict[str, Any] = {}
    for key in (
        "temperature", "top_p", "max_output_tokens", "max_tokens",
        "stop", "seed", "presence_penalty", "frequency_penalty",
    ):
        if body.get(key) is not None:
            options[key] = body[key]
    if body.get("previous_response_id"):
        options["previous_response_id"] = str(body["previous_response_id"])

    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        options["tools"] = tools

    stream = bool(body.get("stream"))

    return {
        "messages": messages,
        "prompt": "",
        "options": options,
        "stream": stream,
        "tools": tools if isinstance(tools, list) else [],
        "_protocol": "openai_responses",
    }


def openai_responses_from_internal(
    response: ProviderResponse, *, model: str, request_body: dict[str, Any]
) -> dict[str, Any]:
    """Translate an internal ProviderResponse into an OpenAI Responses API object."""
    response_id = f"resp_{uuid.uuid4().hex}"
    created = int(time.time())

    output: list[dict[str, Any]] = []
    message: dict[str, Any] = {"type": "message", "role": "assistant", "content": []}

    if response.text:
        message["content"].append({"type": "output_text", "text": response.text})

    for call in response.tool_calls or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        message["content"].append({
            "type": "function_call",
            "call_id": str(call.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
            "name": str(fn.get("name") or ""),
            "arguments": str(fn.get("arguments") or "{}"),
        })

    if message["content"]:
        output.append(message)

    return {
        "id": response_id,
        "object": "response",
        "created": created,
        "model": model,
        "output": output,
        "usage": response.usage or {},
    }


async def openai_responses_sse_events(
    response: ProviderResponse, *, model: str, request_body: dict[str, Any]
) -> AsyncIterator[str]:
    """Yield SSE events for an OpenAI Responses API streaming response.

    Emits: ``response.created``, ``response.output_text.delta`` (xN),
    ``response.completed``.
    """
    response_id = f"resp_{uuid.uuid4().hex}"
    created = int(time.time())

    yield _sse_event("response.created", {
        "id": response_id,
        "object": "response",
        "created": created,
        "model": model,
        "output": [],
        "usage": {},
    })

    text = response.text or ""
    total_chunks = max(1, response.streamed_chunks or 1)
    chunk_size = max(1, len(text) // total_chunks)
    pos = 0
    while pos < len(text):
        chunk = text[pos:pos + chunk_size]
        pos += chunk_size
        yield _sse_event("response.output_text.delta", {
            "id": response_id,
            "delta": chunk,
            "output_index": 0,
            "content_index": 0,
        })

    final = openai_responses_from_internal(response, model=model, request_body=request_body)
    yield _sse_event("response.completed", final)
    yield "data: [DONE]\n\n"


def _sse_event(event: str, data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


# ---------------------------------------------------------------------------
# Gemini Native <-> internal payload
# ---------------------------------------------------------------------------

def gemini_contents_to_messages(contents: Any) -> list[dict[str, Any]]:
    """Convert Gemini ``contents`` to internal OpenAI-style messages.

    Text parts are extracted; images/tool blocks are represented as text
    placeholders so the upstream provider decides what to do with them.
    """
    messages: list[dict[str, Any]] = []
    for content in contents if isinstance(contents, list) else []:
        if not isinstance(content, dict):
            continue
        role = str(content.get("role", "user"))
        if role == "model":
            role = "assistant"
        parts = content.get("parts", [])
        text_parts: list[str] = []
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            elif part.get("functionCall"):
                text_parts.append(f"[functionCall: {part['functionCall'].get('name', '')}]")
            elif part.get("functionResponse"):
                text_parts.append("[functionResponse]")
        if text_parts:
            messages.append({"role": role, "content": "\n".join(text_parts)})
    return messages


def gemini_native_to_internal(body: dict[str, Any]) -> dict[str, Any]:
    """Translate a Gemini native request body into the internal payload."""
    messages = gemini_contents_to_messages(body.get("contents"))
    options: dict[str, Any] = {}
    generation_config = body.get("generationConfig")
    if isinstance(generation_config, dict):
        options.update(generation_config)
    system_instruction = body.get("systemInstruction")
    if isinstance(system_instruction, dict):
        parts = system_instruction.get("parts", [])
        text_parts = [p.get("text", "") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
        if text_parts:
            messages.insert(0, {"role": "system", "content": "\n".join(text_parts)})
    elif isinstance(system_instruction, str):
        messages.insert(0, {"role": "system", "content": system_instruction})

    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        options["tools"] = tools

    stream = bool(body.get("stream"))

    return {
        "messages": messages or [{"role": "user", "content": body.get("contents", "")}],
        "prompt": "",
        "options": options,
        "stream": stream,
        "tools": tools if isinstance(tools, list) else [],
        "_protocol": "gemini_native",
    }


def gemini_native_from_internal(
    response: ProviderResponse, *, model: str
) -> dict[str, Any]:
    """Translate an internal ProviderResponse into a Gemini native response object."""
    parts: list[dict[str, Any]] = []
    if response.text:
        parts.append({"text": response.text})
    for call in response.tool_calls or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        parts.append({
            "functionCall": {
                "name": str(fn.get("name") or ""),
                "args": json.loads(str(fn.get("arguments") or "{}")) if isinstance(fn.get("arguments"), str) else (fn.get("arguments") or {}),
            }
        })
        if call.get("thought_signature"):
            parts[-1]["thoughtSignature"] = str(call["thought_signature"])

    return {
        "candidates": [{
            "content": {"role": "model", "parts": parts or [{"text": ""}]},
            "finishReason": "TOOL_CALLS" if response.tool_calls else "STOP",
            "index": 0,
        }],
        "usageMetadata": response.usage or {},
        "modelVersion": response.model_id or model,
    }


# ---------------------------------------------------------------------------
# Gemini Native path parsing
# ---------------------------------------------------------------------------

def parse_gemini_native_path(path: str) -> tuple[str, str] | None:
    """Parse a Gemini native path like ``gemini-4-helium:generateContent``.

    Returns ``(model_id, operation)`` or ``None`` if the path is not a valid
    Gemini native endpoint.
    """
    if ":" not in path:
        return None
    model_id, operation = path.rsplit(":", 1)
    model_id = model_id.strip()
    operation = operation.strip()
    if not model_id or operation not in {"generateContent", "streamGenerateContent"}:
        return None
    return model_id, operation
