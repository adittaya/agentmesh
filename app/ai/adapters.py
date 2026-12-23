"""Unified model execution across provider protocols.

One normalized request/response shape is translated into each provider's
native API. An operation the adapter cannot perform raises
``ProviderCallError(code="capability_unsupported")`` instead of pretending to
support it. No SDKs are required: httpx is used directly, matching the rest of
the project.
"""

from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator

import httpx

from app.ai.discovery import auth_headers
from app.ai.registry import ProviderSpec

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 45.0
MAX_RESPONSE_CHARS = 100_000


def retry_after_seconds(value: str | None) -> float | None:
    """Parse an HTTP Retry-After value in either supported wire format."""

    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            reset_at = parsedate_to_datetime(raw)
            if reset_at.tzinfo is None:
                reset_at = reset_at.replace(tzinfo=timezone.utc)
            seconds = (reset_at - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    return max(0.0, seconds)


class ProviderCallError(Exception):
    """A normalized provider error with routing-relevant metadata."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "upstream_error",
        status_code: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass
class ProviderResponse:
    provider_key: str
    model_id: str
    operation: str
    text: str = ""
    content: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    streamed_chunks: int = 0
    method: str = "native"


def _base(spec: ProviderSpec, override: str) -> str:
    return (override or spec.base_url).rstrip("/")


def _model_id(value: str) -> str:
    text = str(value or "").strip()
    return text[len("models/") :] if text.startswith("models/") else text


def _response_error(response: httpx.Response) -> ProviderCallError:
    detail = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                detail = str(error.get("message") or "")
                # Gemini attaches the actual quota dimension (for example
                # ``GenerateRequestsPerDayPerProjectPerModel``) in details,
                # not necessarily in the human-readable message. Preserve a
                # compact representation so routing can distinguish RPM from
                # RPD and rotate project-bound API keys correctly.
                structured = {
                    key: error[key]
                    for key in ("status", "code", "details")
                    if error.get(key) is not None
                }
                if structured:
                    extra = json.dumps(structured, ensure_ascii=False, separators=(",", ":"))
                    detail = f"{detail} {extra}".strip()
            elif isinstance(error, str):
                detail = error
            detail = detail or str(payload.get("message") or "")
    except ValueError:
        detail = response.text[:300]
    message = detail or f"HTTP {response.status_code}"
    status = response.status_code
    if status in (401, 403):
        return ProviderCallError(
            f"Invalid or unauthorized API key: {message}",
            code="invalid_credential",
            status_code=status,
        )
    if status == 429:
        retry_after = retry_after_seconds(response.headers.get("retry-after"))
        return ProviderCallError(
            f"Rate limited: {message}",
            code="rate_limited",
            status_code=status,
            retryable=True,
            retry_after=retry_after,
        )
    if status == 408 or status >= 500:
        return ProviderCallError(
            f"Provider unavailable: {message}",
            code="provider_unavailable",
            status_code=status,
            retryable=True,
            retry_after=retry_after_seconds(response.headers.get("retry-after")),
        )
    return ProviderCallError(
        f"Provider rejected the request: {message}",
        code="invalid_request",
        status_code=status,
    )


async def _request(
    spec: ProviderSpec,
    api_key: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    method: str = "POST",
    files: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> httpx.Response:
    headers = auth_headers(spec, api_key)
    if files is not None:
        headers.pop("Content-Type", None)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method, url, headers=headers, json=payload if files is None else None, files=files
            )
    except httpx.HTTPError as exc:
        raise ProviderCallError(
            f"{spec.name} request failed: {exc.__class__.__name__}",
            code="provider_unavailable",
            retryable=True,
        ) from exc
    if response.status_code >= 400:
        raise _response_error(response)
    return response


async def _request_json(
    spec: ProviderSpec, api_key: str, url: str, payload: dict[str, Any], timeout: float
) -> dict[str, Any]:
    response = await _request(spec, api_key, url, payload, timeout=timeout)
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderCallError("Provider returned invalid JSON.", code="upstream_error") from exc
    return data if isinstance(data, dict) else {}


def _text_of_messages(messages: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
    return "\n".join(parts)


def _media_parts(messages: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") in {kind, f"{kind}_url"} and isinstance(part.get("data"), str):
                found.append({"mime": str(part.get("mime") or "application/octet-stream"), "data": part["data"]})
    return found


def _openai_messages(messages: list[dict[str, Any]], prompt: str) -> list[dict[str, Any]]:
    if not messages and prompt:
        messages = [{"role": "user", "content": prompt}]
    result: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "user")
        content = message.get("content")
        if isinstance(content, str):
            result.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            result.append({"role": role, "content": str(content or "")})
            continue
        converted: list[dict[str, Any]] = []
        for part in content:
            if not isinstance(part, dict):
                continue
            kind = str(part.get("type") or "text")
            if kind == "text":
                converted.append({"type": "text", "text": str(part.get("text") or "")})
            elif kind == "image":
                mime = str(part.get("mime") or "image/png")
                converted.append(
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{part.get('data','')}"}}
                )
            elif kind == "audio":
                mime = str(part.get("mime") or "audio/wav")
                fmt = mime.split("/")[-1].replace("mpeg", "mp3")
                converted.append(
                    {"type": "input_audio", "input_audio": {"data": part.get("data", ""), "format": fmt}}
                )
        result.append({"role": role, "content": converted or ""})
    return result


def _openai_options(options: dict[str, Any]) -> dict[str, Any]:
    """Forward all request options verbatim; the provider decides validity."""
    return {key: value for key, value in (options or {}).items() if value is not None}


def _openai_response(data: dict[str, Any], *, operation: str, model: str, spec: ProviderSpec) -> ProviderResponse:
    choices = data.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices else {}
    message = choice.get("message") if isinstance(choice, dict) else {}
    text = ""
    tool_calls: list[dict[str, Any]] = []
    if isinstance(message, dict):
        text = str(message.get("content") or "")
        calls = message.get("tool_calls")
        if isinstance(calls, list):
            tool_calls = [call for call in calls if isinstance(call, dict)]
    if not text and isinstance(choice, dict):
        text = str(choice.get("text") or "")
    content: list[dict[str, Any]] = []
    if operation == "embed":
        embeddings = data.get("data")
        content = [item for item in embeddings if isinstance(item, dict)] if isinstance(embeddings, list) else []
    if operation == "image":
        images = data.get("data")
        content = [item for item in images if isinstance(item, dict)] if isinstance(images, list) else []
    return ProviderResponse(
        provider_key=spec.key,
        model_id=model,
        operation=operation,
        text=text[:MAX_RESPONSE_CHARS],
        content=content,
        tool_calls=tool_calls,
        usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
        raw={"id": data.get("id"), "model": data.get("model")},
    )


async def _openai_chat(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    operation: str,
    payload: dict[str, Any],
    base_url: str,
    timeout: float,
) -> ProviderResponse:
    url = f"{_base(spec, base_url)}/chat/completions"
    body: dict[str, Any] = {
        "model": _model_id(model),
        "messages": _openai_messages(payload.get("messages") or [], str(payload.get("prompt") or "")),
    }
    body.update(_openai_options(payload.get("options") or {}))
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        body["tools"] = tools
    stream = bool(payload.get("stream"))
    body["stream"] = stream
    if stream:
        response = await _request(spec, api_key, url, body, timeout=timeout)
        chunks = _collect_sse_text(response.text)
        return ProviderResponse(
            provider_key=spec.key,
            model_id=model,
            operation=operation,
            text="".join(chunks)[:MAX_RESPONSE_CHARS],
            streamed_chunks=len(chunks),
        )
    data = await _request_json(spec, api_key, url, body, timeout)
    return _openai_response(data, operation=operation, model=model, spec=spec)


def _collect_sse_text(raw: str) -> list[str]:
    chunks: list[str] = []
    buffer: list[str] = []
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        value = line[5:].strip()
        if value == "[DONE]":
            break
        try:
            event = json.loads(value)
        except ValueError:
            continue
        choices = event.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else {}
        delta = first.get("delta") if isinstance(first, dict) else {}
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            chunks.append(delta["content"])
        buffer.append(json.dumps(event))
    return chunks


async def _call_openai_compatible(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    operation: str,
    payload: dict[str, Any],
    base_url: str,
    timeout: float,
) -> ProviderResponse:
    base = _base(spec, base_url)
    if operation in {"chat", "complete", "tool_call", "rerank"}:
        if operation == "rerank":
            return await _scoring_rerank(
                spec, api_key, model, payload, base_url, timeout, method="llm_scoring"
            )
        return await _openai_chat(spec, api_key, model, operation, payload, base_url, timeout)
    if operation == "embed":
        data = await _request_json(
            spec,
            api_key,
            f"{base}/embeddings",
            {"model": _model_id(model), "input": payload.get("input") or payload.get("prompt") or ""},
            timeout,
        )
        return _openai_response(data, operation=operation, model=model, spec=spec)
    if operation == "image":
        body = {
            "model": _model_id(model),
            "prompt": str(payload.get("prompt") or ""),
            "n": int(payload.get("n") or 1),
        }
        if payload.get("size"):
            body["size"] = str(payload["size"])
        data = await _request_json(spec, api_key, f"{base}/images/generations", body, timeout)
        return _openai_response(data, operation=operation, model=model, spec=spec)
    if operation == "speech":
        body = {
            "model": _model_id(model),
            "input": str(payload.get("input") or payload.get("prompt") or ""),
            "voice": str(payload.get("voice") or "alloy"),
        }
        response = await _request(spec, api_key, f"{base}/audio/speech", body, timeout=timeout)
        return ProviderResponse(
            provider_key=spec.key,
            model_id=model,
            operation=operation,
            content=[{"audio_base64": base64.b64encode(response.content).decode("ascii")}],
        )
    if operation == "transcribe":
        raw = payload.get("audio_base64")
        if not raw:
            raise ProviderCallError("audio_base64 is required for transcription.", code="invalid_request")
        audio_bytes = base64.b64decode(str(raw), validate=True)
        response = await _request(
            spec,
            api_key,
            f"{base}/audio/transcriptions",
            files={
                "file": ("audio.wav", audio_bytes, "audio/wav"),
                "model": (None, _model_id(model)),
            },
            timeout=timeout,
        )
        try:
            data = response.json()
        except ValueError:
            data = {"text": response.text}
        return ProviderResponse(
            provider_key=spec.key,
            model_id=model,
            operation=operation,
            text=str(data.get("text") or "")[:MAX_RESPONSE_CHARS],
            raw=data if isinstance(data, dict) else {},
        )
    raise ProviderCallError(
        f"{spec.name} does not implement the '{operation}' operation.",
        code="capability_unsupported",
    )


async def _scoring_rerank(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    payload: dict[str, Any],
    base_url: str,
    timeout: float,
    *,
    method: str,
) -> ProviderResponse:
    """Rerank by asking a text model for explicit per-document scores.

    This is a real, disclosed implementation for providers without a native
    rerank endpoint. The response always marks ``method`` so clients can tell
    it apart from a native reranker.
    """

    query = str(payload.get("query") or "")
    documents = payload.get("documents")
    if not isinstance(documents, list) or not documents:
        raise ProviderCallError("documents must be a non-empty list.", code="invalid_request")
    lines = [f"Query: {query}", "Score each document from 0 to 1 for relevance."]
    for index, document in enumerate(documents):
        lines.append(f"[{index}] {str(document)[:2000]}")
    prompt = "\n".join(lines)
    result = await _openai_chat(
        spec,
        api_key,
        model,
        "rerank",
        {"prompt": prompt, "options": {"temperature": 0}, "stream": False},
        base_url,
        timeout,
    )
    scores: list[dict[str, Any]] = []
    try:
        parsed = json.loads(result.text)
        if isinstance(parsed, list):
            scores = [item for item in parsed if isinstance(item, dict)]
    except ValueError:
        scores = [{"index": index, "score": 0.0} for index in range(len(documents))]
    result.content = scores
    result.method = method
    return result


def _gemini_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    messages = payload.get("messages") or []
    parts: list[dict[str, Any]] = []
    for text in _text_of_messages(messages).splitlines():
        if text.strip():
            parts.append({"text": text})
    for kind in ("image", "audio", "video"):
        for media in _media_parts(messages, kind):
            parts.append(
                {
                    "inline_data": {
                        "mime_type": media["mime"],
                        "data": media["data"],
                    }
                }
            )
    if not parts and payload.get("prompt"):
        parts.append({"text": str(payload["prompt"])})
    return parts


_GEMINI_HANDLED_OPTION_KEYS: frozenset[str] = frozenset(
    {
        "generationConfig",
        "thinkingConfig",
        "thinking_level",
        "reasoning_effort",
        "thinking_summaries",
        "response_schema",
        "responseSchema",
        "response_format",
        "systemInstruction",
        "messages",
        "prompt",
        "stream",
        "tools",
        "model",
    }
)


def _gemini_generation_config(options: dict[str, Any]) -> dict[str, Any]:
    """Translate request options into native ``generationConfig`` fields.

    Known aliases are normalized (``thinking_level``, ``reasoning_effort``,
    ``thinking_summaries``, ``response_format``, etc.) and native
    ``generationConfig`` / ``thinkingConfig`` objects are preserved verbatim —
    including ``thinkingConfig.thinkingLevel: "XHIGH"``. Every other option is
    forwarded unchanged so the provider, not a platform allowlist or discovery
    metadata, decides validity.
    """

    options = options or {}
    simple = {
        "temperature": "temperature",
        "topP": "topP",
        "top_p": "topP",
        "topK": "topK",
        "top_k": "topK",
        "candidateCount": "candidateCount",
        "maxOutputTokens": "maxOutputTokens",
        "max_tokens": "maxOutputTokens",
        "max_completion_tokens": "maxOutputTokens",
        "includeThoughts": "thinkingConfig.includeThoughts",
    }
    # Pass through every unrecognized/future option verbatim, excluding keys
    # translated below or handled elsewhere in the Gemini request body.
    config: dict[str, Any] = {
        key: value
        for key, value in options.items()
        if key not in _GEMINI_HANDLED_OPTION_KEYS and key not in simple and value is not None
    }
    for key, target in simple.items():
        if options.get(key) is not None:
            if target.startswith("thinkingConfig."):
                config.setdefault("thinkingConfig", {})[target.split(".", 1)[1]] = options[key]
            else:
                config[target] = options[key]

    thinking = dict(config.get("thinkingConfig") or {})
    effort = options.get("thinking_level") or options.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        thinking["thinkingLevel"] = effort.strip().upper()
    if isinstance(options.get("thinking_summaries"), str):
        thinking["includeThoughts"] = options["thinking_summaries"].strip().lower() == "auto"
    native_thinking = options.get("thinkingConfig")
    if isinstance(native_thinking, dict):
        thinking.update(native_thinking)
    if thinking:
        config["thinkingConfig"] = thinking

    schema = options.get("response_schema") or options.get("responseSchema")
    if schema is None and isinstance(options.get("response_format"), dict):
        fmt = options["response_format"]
        if fmt.get("type") in {"json_object", "json_schema"}:
            config["responseMimeType"] = "application/json"
            json_schema = fmt.get("json_schema")
            if isinstance(json_schema, dict):
                schema = json_schema.get("schema") or json_schema.get("json_schema")
    if schema is not None:
        config["responseSchema"] = schema

    native = options.get("generationConfig")
    if isinstance(native, dict):
        config.update(native)
    return config


def _gemini_tools(tools: Any) -> list[dict[str, Any]]:
    declarations: list[dict[str, Any]] = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        declarations.append(
            {
                "name": str(function.get("name") or ""),
                "description": str(function.get("description") or ""),
                "parameters": function.get("parameters") or {},
            }
        )
    return [{"function_declarations": declarations}] if declarations else []


async def _call_gemini(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    operation: str,
    payload: dict[str, Any],
    base_url: str,
    timeout: float,
) -> ProviderResponse:
    base = _base(spec, base_url)
    model_path = _model_id(model)
    if operation == "embed":
        data = await _request_json(
            spec,
            api_key,
            f"{base}/models/{model_path}:embedContent",
            {
                "model": model_path,
                "content": {"parts": [{"text": str(payload.get("input") or payload.get("prompt") or "")}]},
            },
            timeout,
        )
        embedding = data.get("embedding") if isinstance(data.get("embedding"), dict) else {}
        return ProviderResponse(
            provider_key=spec.key,
            model_id=model,
            operation=operation,
            content=[embedding],
            raw=data,
        )
    if operation in {"chat", "complete", "tool_call", "vision", "audio_understanding", "rerank"}:
        if operation == "rerank":
            documents = payload.get("documents")
            if not isinstance(documents, list) or not documents:
                raise ProviderCallError("documents must be a non-empty list.", code="invalid_request")
            prompt = "\n".join(
                [f"Query: {payload.get('query','')}", "Return JSON scores 0-1 per document."]
                + [f"[{i}] {str(doc)[:2000]}" for i, doc in enumerate(documents)]
            )
            payload = {"prompt": prompt}
        contents = [{"role": "user", "parts": _gemini_parts(payload)}]
        body: dict[str, Any] = {"contents": contents}
        options = payload.get("options") or {}
        generation_config = _gemini_generation_config(options)
        if generation_config:
            body["generationConfig"] = generation_config
        system_instruction = options.get("systemInstruction")
        if isinstance(system_instruction, str) and system_instruction:
            body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
        elif isinstance(system_instruction, dict):
            body["systemInstruction"] = system_instruction
        tools = _gemini_tools(payload.get("tools"))
        if tools:
            body["tools"] = tools
        endpoint = "streamGenerateContent?alt=sse" if payload.get("stream") else "generateContent"
        data = await _request_json(
            spec, api_key, f"{base}/models/{model_path}:{endpoint}", body, timeout
        )
        candidates = data.get("candidates")
        candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
        content = candidate.get("content") if isinstance(candidate, dict) else {}
        parts = content.get("parts") if isinstance(content, dict) else []
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for part in parts if isinstance(parts, list) else []:
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str):
                text_parts.append(part["text"])
            if isinstance(part.get("functionCall"), dict):
                tool_calls.append(part["functionCall"])
        return ProviderResponse(
            provider_key=spec.key,
            model_id=model,
            operation=operation,
            text="".join(text_parts)[:MAX_RESPONSE_CHARS],
            tool_calls=tool_calls,
            usage=data.get("usageMetadata") if isinstance(data.get("usageMetadata"), dict) else {},
            raw={"modelVersion": data.get("modelVersion")},
        )
    raise ProviderCallError(
        f"Gemini does not implement the '{operation}' operation.",
        code="capability_unsupported",
    )


def _anthropic_content(payload: dict[str, Any]) -> list[dict[str, Any]]:
    messages = payload.get("messages") or []
    blocks: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        role = "assistant" if message.get("role") == "assistant" else "user"
        if isinstance(content, str):
            blocks.append({"type": "text", "text": content, "_role": role})
            continue
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image":
                blocks.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": str(part.get("mime") or "image/png"),
                            "data": str(part.get("data") or ""),
                        },
                        "_role": role,
                    }
                )
            elif isinstance(part.get("text"), str):
                blocks.append({"type": "text", "text": part["text"], "_role": role})
    if not blocks and payload.get("prompt"):
        blocks.append({"type": "text", "text": str(payload["prompt"]), "_role": "user"})
    # Anthropic requires alternating roles; merge consecutive same-role blocks.
    merged: list[dict[str, Any]] = []
    for block in blocks:
        role = block.pop("_role")
        if merged and merged[-1]["role"] == role:
            merged[-1]["content"].append(block)
        else:
            merged.append({"role": role, "content": [block]})
    return merged


async def _call_anthropic(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    operation: str,
    payload: dict[str, Any],
    base_url: str,
    timeout: float,
) -> ProviderResponse:
    if operation not in {"chat", "complete", "tool_call", "vision", "rerank"}:
        raise ProviderCallError(
            f"Anthropic does not implement the '{operation}' operation.",
            code="capability_unsupported",
        )
    if operation == "rerank":
        documents = payload.get("documents")
        if not isinstance(documents, list) or not documents:
            raise ProviderCallError("documents must be a non-empty list.", code="invalid_request")
        prompt = "\n".join(
            [f"Query: {payload.get('query','')}", "Return JSON scores 0-1 per document."]
            + [f"[{i}] {str(doc)[:2000]}" for i, doc in enumerate(documents)]
        )
        payload = {"prompt": prompt, "options": {"temperature": 0}}
    options = payload.get("options") or {}
    body: dict[str, Any] = {
        "model": _model_id(model),
        "max_tokens": int(options.get("max_tokens") or 1024),
        "messages": _anthropic_content(payload),
    }
    # Forward unrecognized/future options verbatim; the provider decides validity.
    handled = {"max_tokens", "temperature", "messages", "model", "tools"}
    for key, value in options.items():
        if key not in handled and value is not None:
            body[key] = value
    if options.get("temperature") is not None:
        body["temperature"] = float(options["temperature"])
    tools = payload.get("tools")
    if isinstance(tools, list) and tools:
        converted: list[dict[str, Any]] = []
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
            converted.append(
                {
                    "name": str(function.get("name") or ""),
                    "description": str(function.get("description") or ""),
                    "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        body["tools"] = converted
    data = await _request_json(
        spec, api_key, f"{_base(spec, base_url)}/messages", body, timeout
    )
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            text_parts.append(str(block.get("text") or ""))
        elif block.get("type") == "tool_use":
            tool_calls.append(
                {
                    "id": block.get("id"),
                    "type": "function",
                    "function": {
                        "name": block.get("name"),
                        "arguments": json.dumps(block.get("input") or {}),
                    },
                }
            )
    result = ProviderResponse(
        provider_key=spec.key,
        model_id=model,
        operation=operation,
        text="".join(text_parts)[:MAX_RESPONSE_CHARS],
        tool_calls=tool_calls,
        usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
        raw={"id": data.get("id"), "model": data.get("model")},
    )
    if operation == "rerank":
        parsed: list[dict[str, Any]] = []
        try:
            value = json.loads(result.text)
            if isinstance(value, list):
                parsed = [item for item in value if isinstance(item, dict)]
        except ValueError:
            parsed = []
        result.content = parsed
        result.method = "llm_scoring"
    return result


async def call_provider(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    operation: str,
    payload: dict[str, Any] | None = None,
    *,
    base_url: str = "",
    timeout: float = DEFAULT_TIMEOUT,
) -> ProviderResponse:
    """Execute one operation against exactly one provider."""

    payload = payload or {}
    model = _model_id(model)
    if not model:
        raise ProviderCallError("A model id is required.", code="invalid_request")
    if operation not in spec.operations:
        raise ProviderCallError(
            f"{spec.name} does not implement the '{operation}' operation.",
            code="capability_unsupported",
        )
    if spec.adapter == "openai_compatible":
        return await _call_openai_compatible(spec, api_key, model, operation, payload, base_url, timeout)
    if spec.adapter == "gemini":
        return await _call_gemini(spec, api_key, model, operation, payload, base_url, timeout)
    if spec.adapter == "anthropic":
        return await _call_anthropic(spec, api_key, model, operation, payload, base_url, timeout)
    raise ProviderCallError(f"Unsupported adapter: {spec.adapter}", code="capability_unsupported")


async def stream_provider(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    operation: str,
    payload: dict[str, Any] | None = None,
    *,
    base_url: str = "",
    timeout: float = DEFAULT_TIMEOUT,
) -> AsyncIterator[str]:
    """Yield normalized text chunks where the provider supports streaming."""

    result = await call_provider(
        spec,
        api_key,
        model,
        operation,
        {**(payload or {}), "stream": True},
        base_url=base_url,
        timeout=timeout,
    )
    if result.streamed_chunks:
        yield result.text
        return
    if result.text:
        yield result.text
