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

from app.ai.adapters import ProviderResponse, _map_usage, gemini_signature_for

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

    # Thought signatures ride Responses reasoning items as encrypted_content.
    # Queue them FIFO and attach each to the next function_call so multi-turn
    # Gemini tool use keeps its required thoughtSignature (mirrors the
    # Worker's responsesToInternal).
    pending_signatures: list[str] = []
    raw_input = body.get("input")
    if isinstance(raw_input, str) and raw_input.strip():
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "")
            if item_type == "reasoning":
                sig = item.get("encrypted_content") or item.get("signature")
                if isinstance(sig, str) and sig:
                    pending_signatures.append(sig)
                continue
            if item_type == "function_call":
                call: dict[str, Any] = {
                    "id": str(item.get("call_id") or item.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(item.get("name") or ""),
                        "arguments": item.get("arguments")
                        if isinstance(item.get("arguments"), str)
                        else json.dumps(item.get("arguments") or {}),
                    },
                }
                pending_sig = (
                    item.get("encrypted_content")
                    if isinstance(item.get("encrypted_content"), str) and item.get("encrypted_content")
                    else (pending_signatures.pop(0) if pending_signatures else gemini_signature_for(call.get("id")))
                )
                if pending_sig:
                    call["thought_signature"] = pending_sig
                messages.append({"role": "assistant", "content": "", "tool_calls": [call]})
                continue
            if item_type == "function_call_output":
                out = item.get("output")
                messages.append({
                    "role": "tool",
                    "tool_call_id": str(item.get("call_id") or ""),
                    "content": out if isinstance(out, str) else json.dumps(out or ""),
                })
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
            messages.append({"role": role, "content": str(content or "")})

    options: dict[str, Any] = {}
    for key in (
        "temperature", "top_p", "max_output_tokens", "max_tokens",
        "stop", "seed", "presence_penalty", "frequency_penalty", "tool_choice",
    ):
        if body.get(key) is not None:
            options[key] = body[key]
    if body.get("previous_response_id"):
        options["previous_response_id"] = str(body["previous_response_id"])
    reasoning_opt = body.get("reasoning") if isinstance(body.get("reasoning"), dict) else None
    if reasoning_opt and isinstance(reasoning_opt.get("effort"), str) and reasoning_opt["effort"]:
        options["thinking_level"] = reasoning_opt["effort"]
    text_block = body.get("text")
    text_format = text_block.get("format") if isinstance(text_block, dict) else None
    if isinstance(text_format, dict) and text_format.get("type") not in (None, "text"):
        options["response_format"] = dict(text_format)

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
    response: ProviderResponse, *, model: str, request_body: dict[str, Any], response_id: str | None = None
) -> dict[str, Any]:
    """Translate an internal ProviderResponse into an OpenAI Responses API object."""
    response_id = response_id or f"resp_{uuid.uuid4().hex}"
    created = int(time.time())

    output: list[dict[str, Any]] = []
    calls = [c for c in (response.tool_calls or []) if isinstance(c, dict)]

    # Reasoning items first, one per Gemini thought signature, carried as
    # encrypted_content so clients replaying output items (Codex) return the
    # signature with the next request's function_call history.
    for call in calls:
        if call.get("thought_signature"):
            output.append({
                "id": f"rs_{uuid.uuid4().hex[:24]}",
                "type": "reasoning",
                "encrypted_content": str(call["thought_signature"]),
                "summary": [],
            })

    if response.text:
        output.append({
            "type": "message",
            "id": f"msg_{uuid.uuid4().hex[:24]}",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": response.text, "annotations": []}],
        })

    for call in calls:
        fn = call.get("function") if isinstance(call.get("function"), dict) else call
        fc_item: dict[str, Any] = {
            "type": "function_call",
            "id": f"fc_{uuid.uuid4().hex[:24]}",
            "call_id": str(call.get("id") or f"call_{uuid.uuid4().hex[:16]}"),
            "name": str(fn.get("name") or ""),
            "arguments": str(fn.get("arguments") or "{}"),
            "status": "completed",
        }
        # Codex preserves encrypted_content on function_call items across
        # turns — a durable per-call signature carrier.
        if call.get("thought_signature"):
            fc_item["encrypted_content"] = str(call["thought_signature"])
        output.append(fc_item)

    return {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "model": model,
        "status": "completed",
        "output": output,
        # Responses usage uses input/output token keys (strict parsers
        # reject Chat-style prompt/completion keys here).
        "usage": {
            "input_tokens": _map_usage(response.usage)["prompt_tokens"],
            "output_tokens": _map_usage(response.usage)["completion_tokens"],
            "total_tokens": _map_usage(response.usage)["total_tokens"],
        },
    }


async def openai_responses_sse_events(
    response: Any, *, model: str, request_body: dict[str, Any], response_id: str | None = None
) -> AsyncIterator[str]:
    """Yield SSE events for an OpenAI Responses API streaming response.

    Streaming gateway calls hand us a ``ChatStream``; translate its
    normalized OpenAI chunks into Responses events (including reasoning
    items with thought signatures as ``encrypted_content``). A completed
    ``ProviderResponse`` (non-streaming-shaped) falls back to slicing text.
    Mid-stream upstream failures emit ``response.failed`` instead of a
    silently truncated stream.
    """
    response_id = response_id or f"resp_{uuid.uuid4().hex}"
    created = int(time.time())
    seq = 0

    def _ev(event: str, data: dict[str, Any]) -> str:
        nonlocal seq
        current = seq
        seq += 1
        return _sse_event(event, {"sequence_number": current, **data})

    yield _ev("response.created", {
        "response": {
            "id": response_id, "object": "response", "created_at": created,
            "model": model, "status": "in_progress", "output": [], "usage": {},
        },
    })
    yield _ev("response.in_progress", {
        "response": {
            "id": response_id, "object": "response", "created_at": created,
            "model": model, "status": "in_progress", "output": [], "usage": {},
        },
    })

    if hasattr(response, "spec"):
        from app.ai.adapters import iter_chat_sse

        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        usage: dict[str, Any] | None = None
        reasoning_id: str | None = None
        message_id: str | None = None
        message_output_index: int | None = None
        next_output_index = 0
        fc_items: dict[int, dict[str, Any]] = {}
        reasoning_text = ""
        reasoning_done = False

        def _close_reasoning_events() -> list[str]:
            nonlocal reasoning_done
            if not reasoning_id or reasoning_done:
                return []
            reasoning_done = True
            return [
                _ev("response.reasoning_summary_text.done", {
                    "id": response_id, "item_id": reasoning_id,
                    "output_index": 0, "summary_index": 0, "text": reasoning_text,
                }),
                _ev("response.reasoning_summary_part.done", {
                    "id": response_id, "item_id": reasoning_id,
                    "output_index": 0, "summary_index": 0,
                    "part": {"type": "summary_text", "text": reasoning_text},
                }),
                _ev("response.output_item.done", {
                    "id": response_id, "output_index": 0,
                    "item": {
                        "id": reasoning_id, "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": reasoning_text}],
                    },
                }),
            ]

        try:
            async for frame in iter_chat_sse(response):
                for line in frame.decode("utf-8", errors="replace").splitlines():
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
                    if isinstance(chunk.get("error"), dict):
                        raise RuntimeError(str(chunk["error"].get("message") or "Upstream stream failed."))
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    choices = chunk.get("choices")
                    choice = choices[0] if isinstance(choices, list) and choices else {}
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
                    reasoning = delta.get("reasoning_content")
                    if reasoning:
                        if not reasoning_id:
                            reasoning_id = f"rs_{uuid.uuid4().hex[:24]}"
                            next_output_index = 1
                            yield _ev("response.output_item.added", {
                                "id": response_id, "output_index": 0,
                                "item": {"id": reasoning_id, "type": "reasoning", "summary": []},
                            })
                            yield _ev("response.reasoning_summary_part.added", {
                                "id": response_id, "item_id": reasoning_id,
                                "output_index": 0, "summary_index": 0,
                                "part": {"type": "summary_text", "text": ""},
                            })
                        reasoning_text += str(reasoning)
                        yield _ev("response.reasoning_summary_text.delta", {
                            "id": response_id, "item_id": reasoning_id,
                            "output_index": 0, "summary_index": 0, "delta": str(reasoning),
                        })
                    content = delta.get("content")
                    if content:
                        for event in _close_reasoning_events():
                            yield event
                        if message_id is None:
                            message_id = f"msg_{uuid.uuid4().hex[:24]}"
                            message_output_index = next_output_index
                            next_output_index += 1
                            yield _ev("response.output_item.added", {
                                "id": response_id,
                                "output_index": message_output_index,
                                "item": {
                                    "id": message_id, "type": "message",
                                    "role": "assistant", "status": "in_progress", "content": [],
                                },
                            })
                        text_parts.append(str(content))
                        yield _ev("response.output_text.delta", {
                            "id": response_id,
                            "item_id": message_id,
                            "delta": str(content),
                            "output_index": message_output_index,
                            "content_index": 0,
                        })
                    for call in delta.get("tool_calls") or []:
                        if isinstance(call, dict):
                            for event in _close_reasoning_events():
                                yield event
                            tool_calls.append(call)
                            tool_index = int(call.get("index") or 0)
                            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                            if tool_index not in fc_items:
                                call_id = str(call.get("id") or f"call_{uuid.uuid4().hex[:16]}")
                                item_id = f"fc_{uuid.uuid4().hex[:24]}"
                                out_idx = next_output_index
                                next_output_index += 1
                                fc_items[tool_index] = {
                                    "item_id": item_id,
                                    "output_index": out_idx,
                                    "call_id": call_id,
                                    "name": str(fn.get("name") or ""),
                                    "args": "",
                                    "thought_signature": str(call["thought_signature"]) if call.get("thought_signature") else None,
                                }
                                yield _ev("response.output_item.added", {
                                    "id": response_id,
                                    "output_index": out_idx,
                                    "item": {
                                        "id": item_id, "type": "function_call",
                                        "call_id": call_id, "name": fc_items[tool_index]["name"],
                                        "arguments": "", "status": "in_progress",
                                    },
                                })
                            item = fc_items[tool_index]
                            if call.get("thought_signature"):
                                item["thought_signature"] = str(call["thought_signature"])
                            if fn.get("name") and not item["name"]:
                                item["name"] = str(fn["name"])
                            fragment = fn.get("arguments")
                            if isinstance(fragment, str) and fragment:
                                item["args"] += fragment
                                yield _ev("response.function_call_arguments.delta", {
                                    "id": response_id,
                                    "item_id": item["item_id"],
                                    "output_index": item["output_index"],
                                    "delta": fragment,
                                })
        except Exception as exc:  # noqa: BLE001 - surfaced as response.failed below
            yield _ev("response.failed", {
                "id": response_id,
                "type": "response.failed",
                "response": {
                    "id": response_id, "object": "response", "status": "failed",
                    "model": model,
                    "error": {"code": "stream_error", "message": str(exc)},
                },
            })
            yield "data: [DONE]\n\n"
            return

        for event in _close_reasoning_events():
            yield event
        for item in sorted(fc_items.values(), key=lambda x: x["output_index"]):
            done_item: dict[str, Any] = {
                "id": item["item_id"],
                "type": "function_call",
                "call_id": item["call_id"],
                "name": item["name"],
                "arguments": item["args"] or "{}",
                "status": "completed",
            }
            if item.get("thought_signature"):
                done_item["encrypted_content"] = item["thought_signature"]
            yield _ev("response.function_call_arguments.done", {
                "id": response_id,
                "item_id": item["item_id"],
                "output_index": item["output_index"],
                "name": item["name"],
                "arguments": item["args"] or "{}",
            })
            yield _ev("response.output_item.done", {
                "id": response_id,
                "output_index": item["output_index"],
                "item": done_item,
            })
        assembled_calls = [
            {
                "id": item["call_id"],
                "function": {
                    "name": item["name"],
                    "arguments": item["args"] or "{}",
                },
                **({"thought_signature": item["thought_signature"]} if item.get("thought_signature") else {}),
            }
            for _idx, item in sorted(fc_items.items(), key=lambda kv: kv[0])
        ]
        assembled = ProviderResponse(
            provider_key="",
            model_id=model,
            operation="chat",
            text="".join(text_parts),
            tool_calls=assembled_calls,
            usage=usage or {},
        )
        final = openai_responses_from_internal(assembled, model=model, request_body=request_body, response_id=response_id)
        for item in fc_items.values():
            for out_item in final["output"]:
                if out_item.get("type") == "function_call" and out_item.get("call_id") == item["call_id"]:
                    out_item["id"] = item["item_id"]
        if message_id:
            for item in final["output"]:
                if item.get("type") == "message":
                    item["id"] = message_id
        if reasoning_text:
            final["output"].insert(0, {
                "id": reasoning_id,
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": reasoning_text}],
            })
        yield _ev("response.completed", {"response": final})
        yield "data: [DONE]\n\n"
        return

    text = getattr(response, "text", "") or ""
    total_chunks = max(1, getattr(response, "streamed_chunks", 0) or 1)
    chunk_size = max(1, len(text) // total_chunks)
    pos = 0
    while pos < len(text):
        chunk = text[pos:pos + chunk_size]
        pos += chunk_size
        yield _ev("response.output_text.delta", {
            "id": response_id,
            "delta": chunk,
            "output_index": 0,
            "content_index": 0,
        })

    final = openai_responses_from_internal(response, model=model, request_body=request_body, response_id=response_id)
    yield _ev("response.completed", {"response": final})
    yield "data: [DONE]\n\n"


def _sse_event(event: str, data: Any) -> str:
    # Canonical Responses envelopes carry `type` inside the data payload
    # (strict clients like Codex reject events without it).
    if isinstance(data, dict):
        data = {"type": event, **data}
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


# ---------------------------------------------------------------------------
# Gemini Native <-> internal payload
# ---------------------------------------------------------------------------

def gemini_contents_to_messages(contents: Any) -> list[dict[str, Any]]:
    """Convert Gemini ``contents`` to internal OpenAI-style messages.

    FunctionCall/functionResponse parts are preserved structurally with
    their thought signatures (synthetic call ids link calls to responses by
    name, FIFO) instead of text placeholders, so histories replayed through
    translation keep the metadata Gemini requires.
    """
    messages: list[dict[str, Any]] = []
    counter = 0
    pending_by_name: dict[str, list[str]] = {}
    last_call: dict[str, Any] | None = None
    for content in contents if isinstance(contents, list) else []:
        if not isinstance(content, dict):
            continue
        role = str(content.get("role", "user"))
        if role == "model":
            role = "assistant"
        parts = content.get("parts", [])
        pending_text: list[str] = []
        pending_calls: list[dict[str, Any]] = []

        def _flush() -> None:
            nonlocal pending_text, pending_calls
            if pending_text or pending_calls:
                entry: dict[str, Any] = {"role": role, "content": "\n".join(pending_text)}
                if pending_calls:
                    entry["tool_calls"] = pending_calls
                messages.append(entry)
            pending_text = []
            pending_calls = []

        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            call = part.get("functionCall") if isinstance(part.get("functionCall"), dict) else None
            if call:
                call_obj: dict[str, Any] = {
                    "id": f"call_gemini_{counter}",
                    "type": "function",
                    "function": {
                        "name": str(call.get("name") or ""),
                        "arguments": json.dumps(call.get("args") or {}),
                    },
                }
                counter += 1
                signature = part.get("thoughtSignature") or call.get("thoughtSignature")
                if signature:
                    call_obj["thought_signature"] = str(signature)
                pending_calls.append(call_obj)
                last_call = call_obj
                pending_by_name.setdefault(call_obj["function"]["name"], []).append(call_obj["id"])
            elif isinstance(part.get("functionResponse"), dict):
                _flush()
                fr = part["functionResponse"]
                resp_name = str(fr.get("name") or "")
                queue = pending_by_name.get(resp_name) or []
                call_id = queue.pop(0) if queue else f"call_gemini_unknown_{counter}"
                if not queue and resp_name not in pending_by_name:
                    pass
                counter += 0 if queue else 1
                resp_obj = fr.get("response") if isinstance(fr.get("response"), dict) else {}
                result_val = resp_obj.get("result", fr.get("response"))
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": resp_name,
                    "content": result_val if isinstance(result_val, str) else json.dumps(result_val or ""),
                })
            elif isinstance(part.get("text"), str) and not part.get("thought"):
                pending_text.append(part["text"])
            if not call and part.get("thoughtSignature") and last_call is not None and not last_call.get("thought_signature"):
                last_call["thought_signature"] = str(part["thoughtSignature"])
        _flush()
    return messages


def gemini_native_to_internal(body: dict[str, Any]) -> dict[str, Any]:
    """Translate a Gemini native request body into the internal payload."""
    messages = gemini_contents_to_messages(body.get("contents"))
    options: dict[str, Any] = {}
    if isinstance(body.get("safetySettings"), list):
        options["safetySettings"] = body["safetySettings"]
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
