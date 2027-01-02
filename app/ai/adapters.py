"""Unified model execution across provider protocols.

One normalized request/response shape is translated into each provider's
native API. An operation the adapter cannot perform raises
``ProviderCallError(code="capability_unsupported")`` instead of pretending to
support it. No SDKs are required: httpx is used directly, matching the rest of
the project.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator

import httpx

from app.ai.discovery import auth_headers
from app.ai.registry import ProviderSpec
from app.ai.timeouts import DEFAULT_TIMEOUT_POLICY, GenerationTimeoutPolicy

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 45.0
MAX_RESPONSE_CHARS = 100_000

# Connection pool limits shared by every httpx client. Keeps TCP/TLS connections
# warm across sequential calls to the same provider without a module-level
# singleton that would break test monkeypatching.
HTTPX_LIMITS = httpx.Limits(
    max_keepalive_connections=20,
    max_connections=50,
    keepalive_expiry=30.0,
)


def retry_after_ms_seconds(value: Any) -> float | None:
    """Parse a Retry-After-Ms style header (OpenAI/Azure send waits in ms)."""
    try:
        return max(0.0, float(value) / 1000.0)
    except (TypeError, ValueError):
        return None


def _normalize_max_tokens(body: dict[str, Any], spec: Any) -> dict[str, Any]:
    """Rename the output-cap field to the one this provider expects.

    Only acts when the registry declares a field for the provider and the
    client used the other spelling; unknown/custom providers pass through.
    """
    field = str(getattr(spec, "max_tokens_field", "") or "")
    if not field:
        return body
    other = "max_tokens" if field == "max_completion_tokens" else "max_completion_tokens"
    # Rename only when the client used exactly one spelling; when both are
    # present, forward verbatim and let the provider decide (passthrough
    # contract covered by test_ai_gateway_passthrough).
    if other in body and field not in body:
        body[field] = body.pop(other)
    return body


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
    response_headers: dict[str, str] = field(default_factory=dict)


def _base(spec: ProviderSpec, override: str) -> str:
    return (override or spec.base_url).rstrip("/")


def _model_id(value: str) -> str:
    text = str(value or "").strip()
    return text[len("models/") :] if text.startswith("models/") else text


def _response_error(response: httpx.Response) -> ProviderCallError:
    detail = ""
    retry_hint: float | None = None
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
                # Gemini puts the authoritative wait in a RetryInfo detail
                # (e.g. retryDelay "42s") rather than a Retry-After header.
                for det in error.get("details") or []:
                    if isinstance(det, dict) and "RetryInfo" in str(det.get("@type", "")) and det.get("retryDelay"):
                        match = re.match(r"^(\d+(?:\.\d+)?)s$", str(det["retryDelay"]))
                        if match:
                            retry_hint = float(match.group(1))
                        break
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
        # OpenAI's documented precedence: retry-after-ms, then Retry-After.
        retry_after = retry_after_ms_seconds(response.headers.get("retry-after-ms"))
        if retry_after is None:
            retry_after = retry_after_seconds(response.headers.get("retry-after"))
        if retry_after is None:
            retry_after = retry_hint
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
            retry_after=(
                retry_after_ms_seconds(response.headers.get("retry-after-ms"))
                or retry_after_seconds(response.headers.get("retry-after"))
            ),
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
    extra_headers: dict[str, str] | None = None,
) -> httpx.Response:
    headers = auth_headers(spec, api_key)
    if extra_headers:
        headers.update(extra_headers)
    if files is not None:
        headers.pop("Content-Type", None)
    try:
        async with httpx.AsyncClient(
            timeout=timeout, limits=HTTPX_LIMITS
        ) as client:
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
    spec: ProviderSpec, api_key: str, url: str, payload: dict[str, Any], timeout: float,
    *, extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    response = await _request(spec, api_key, url, payload, timeout=timeout, extra_headers=extra_headers)
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderCallError("Provider returned invalid JSON.", code="upstream_error") from exc
    return data if isinstance(data, dict) else {}


def _text_of(value: Any) -> str:
    """Flatten Anthropic-style text content (str or list of text blocks)."""

    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for block in value:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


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
            if kind == "tool_result":
                if converted:
                    result.append({"role": role, "content": converted})
                    converted = []
                result.append({
                    "role": "tool",
                    "tool_call_id": str(part.get("tool_use_id") or ""),
                    "content": _text_of(part.get("content")),
                })
            elif kind == "text":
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
        entry = {"role": role, "content": converted or ""}
        # Preserve multi-turn tool use verbatim for OpenAI-compatible providers.
        for extra_key in ("tool_calls", "tool_call_id", "name"):
            if message.get(extra_key) is not None:
                entry[extra_key] = message[extra_key]
        if entry["content"] or len(entry) > 2 or not result:
            result.append(entry)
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
    messages = _openai_messages(payload.get("messages") or [], str(payload.get("prompt") or ""))
    system = payload.get("system")
    if system and not any(item.get("role") == "system" for item in messages):
        messages.insert(0, {"role": "system", "content": str(system)})
    body: dict[str, Any] = {"model": _model_id(model), "messages": messages}
    body.update(_openai_options(payload.get("options") or {}))
    _normalize_max_tokens(body, spec)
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


def _extract_inline_media(part: dict[str, Any]) -> dict[str, str] | None:
    """Convert OpenAI/Anthropic/internal media parts to Gemini inline_data (in-memory only)."""
    kind = str(part.get("type") or "")
    if kind in {"image", "audio", "video"} and isinstance(part.get("data"), str) and part["data"]:
        return {
            "mime_type": str(part.get("mime") or "application/octet-stream"),
            "data": part["data"],
        }
    if kind == "image" and isinstance(part.get("source"), dict):
        src = part["source"]
        if src.get("type") == "base64" and isinstance(src.get("data"), str) and src["data"]:
            return {
                "mime_type": str(src.get("media_type") or "image/png"),
                "data": src["data"],
            }
    if kind in {"image_url", "input_image"}:
        raw_url = part.get("image_url")
        if isinstance(raw_url, dict):
            raw_url = raw_url.get("url")
        if isinstance(raw_url, str) and raw_url.startswith("data:"):
            header, sep, b64 = raw_url.partition(",")
            if sep and b64:
                mime = header[5:].split(";", 1)[0] or "image/png"
                return {"mime_type": mime, "data": b64}
    return None


def _gemini_parts(payload: dict[str, Any]) -> list[dict[str, Any]]:
    messages = payload.get("messages") or []
    parts: list[dict[str, Any]] = []
    for text in _text_of_messages(messages).splitlines():
        if text.strip():
            parts.append({"text": text})
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            media = _extract_inline_media(part)
            if media is not None:
                parts.append({"inline_data": media})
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
        "stop_sequences",
        "thinking",
        # Internal protocol marker — must never reach the provider.
        "_protocol",
        # OpenAI Chat streaming knob (stream_options.include_usage); Gemini's
        # generationConfig has no equivalent and rejects the field.
        "stream_options",
        # OpenAI tool_choice is translated to Gemini toolConfig (see
        # _gemini_tool_config); forwarding it raw is rejected by Gemini.
        "tool_choice",
    }
)


# JSON Schema / OpenAPI keywords Gemini's ``Schema`` does not accept in
# ``function_declarations.parameters``. OpenAI clients emit these in their tool
# schemas; drop only unsupported keywords during OpenAI -> Gemini translation
# so all supported schema fields still reach the provider verbatim. Native
# Gemini requests forwarded through /v1/bridge are never rewritten.
_GEMINI_UNSUPPORTED_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "$schema",
        "$id",
        "$ref",
        "$comment",
        "$defs",
        "definitions",
        "additionalProperties",
        "additionalItems",
        "unevaluatedProperties",
        "patternProperties",
        "dependencies",
        "dependentSchemas",
        "contains",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "const",
        "if",
        "then",
        "else",
        "uniqueItems",
        "multipleOf",
        "readOnly",
        "writeOnly",
        "deprecated",
        "examples",
        "contentEncoding",
        "contentMediaType",
        "discriminator",
        "xml",
        "externalDocs",
    }
)


def _gemini_tool_schema(schema: Any) -> Any:
    """Strip JSON Schema keywords absent from Gemini's ``Schema`` recursively."""

    if isinstance(schema, list):
        return [_gemini_tool_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    cleaned = {
        key: _gemini_tool_schema(value)
        for key, value in schema.items()
        if key not in _GEMINI_UNSUPPORTED_SCHEMA_KEYS
    }
    for nested in ("properties", "patternProperties"):
        if isinstance(cleaned.get(nested), dict):
            cleaned[nested] = {
                name: _gemini_tool_schema(value)
                for name, value in cleaned[nested].items()
            }
    for nested in ("items", "additionalProperties", "not", "if", "then", "else", "contains"):
        if nested in cleaned:
            cleaned[nested] = _gemini_tool_schema(cleaned[nested])
    for nested in ("anyOf", "oneOf", "allOf", "prefixItems"):
        if isinstance(cleaned.get(nested), list):
            cleaned[nested] = [_gemini_tool_schema(item) for item in cleaned[nested]]
    return cleaned


def _anthropic_thinking_level(options: dict[str, Any]) -> str | None:
    """Map Claude Code's thinking / effort knobs onto a Gemini thinking level."""

    output = options.get("output_config")
    effort = output.get("effort") if isinstance(output, dict) else None
    if isinstance(effort, str) and effort.strip():
        return effort.strip().upper()
    thinking = options.get("thinking")
    if isinstance(thinking, dict) and thinking.get("type") == "enabled":
        budget = thinking.get("budget_tokens")
        if isinstance(budget, (int, float)) and budget > 0:
            return "HIGH" if budget >= 8000 else "MEDIUM" if budget >= 3000 else "LOW"
        return "MEDIUM"
    return None


def _supports_thinking(capabilities: Any) -> bool:
    """Whether the serving model advertises reasoning/thinking capability.

    Capability-driven rather than keyed off the model name, so any Gemini model
    (Flash, Pro, thinking-capable, future versions) that reports ``text.reasoning``
    or ``language.adaptive_thinking`` gets thinking handling without hardcoding
    a model list.
    """

    # Tolerate every stored shape (list, {cap: state} mapping, JSON string)
    # so serialization drift can never silently disable thinking defaults.
    if isinstance(capabilities, dict):
        keys = set(capabilities)
    elif isinstance(capabilities, str):
        try:
            parsed = json.loads(capabilities)
            keys = set(parsed) if isinstance(parsed, (list, dict)) else set()
        except Exception:
            keys = {part.strip() for part in capabilities.split(",") if part.strip()}
    else:
        keys = set(capabilities or ())
    return "text.reasoning" in keys or "language.adaptive_thinking" in keys


def _gemini_generation_config(
    options: dict[str, Any], model: str = "", capabilities: Any = None
) -> dict[str, Any]:
    """Translate request options into native ``generationConfig`` fields.

    Known aliases are normalized (``thinking_level``, ``reasoning_effort``,
    ``thinking_summaries``, ``response_format``, etc.) and native
    ``generationConfig`` / ``thinkingConfig`` objects are preserved verbatim —
    including ``thinkingConfig.thinkingLevel: "XHIGH"``. Every other option is
    forwarded unchanged so the provider, not a platform allowlist or discovery
    metadata, decides validity.

    Thinking defaults (MEDIUM level, thought summaries on) are applied only when
    the serving model advertises reasoning/thinking capability — never inferred
    from the model name.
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

    stop_sequences = options.get("stop_sequences")
    if isinstance(stop_sequences, list) and stop_sequences:
        config["stopSequences"] = [str(value) for value in stop_sequences]

    thinking = dict(config.get("thinkingConfig") or {})
    effort = options.get("thinking_level") or options.get("reasoning_effort") or _anthropic_thinking_level(options)
    if isinstance(effort, str) and effort.strip():
        thinking["thinkingLevel"] = effort.strip().upper()
    if isinstance(options.get("thinking_summaries"), str):
        thinking["includeThoughts"] = options["thinking_summaries"].strip().lower() == "auto"
    elif isinstance(options.get("thinking"), dict) and options["thinking"].get("type") == "enabled":
        thinking.setdefault("includeThoughts", True)
    native_thinking = options.get("thinkingConfig")
    if isinstance(native_thinking, dict):
        thinking.update(native_thinking)
    # Default thinking level MEDIUM for thinking-capable models when the client
    # did not specify one: Gemini defaults to HIGH, whose silent pre-output
    # reasoning (often minutes) trips coding-agent stream watchdogs into
    # reconnect loops. Google recommends MEDIUM for interactive coding;
    # explicit client effort always wins above. Capability-driven: applies only
    # when the model advertises text.reasoning / language.adaptive_thinking,
    # never inferred from the model name.
    if not thinking.get("thinkingLevel") and _supports_thinking(capabilities):
        thinking["thinkingLevel"] = "MEDIUM"
    # Default thought summaries ON for thinking-capable models: Gemini otherwise
    # spends minutes silently reasoning at the default HIGH thinking level
    # while clients show a frozen spinner. Summaries stream as reasoning content
    # without changing the level itself. Explicit client settings above still win.
    if thinking.get("includeThoughts") is None and _supports_thinking(capabilities):
        thinking["includeThoughts"] = True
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


# Server-side thought-signature vault: some clients (Codex with fallback
# model metadata) drop reasoning items from replayed history, losing the
# signature Gemini requires on functionCall parts. Keyed by call ID,
# registered whenever a Gemini signature is first seen, consulted on replay.
_GEMINI_SIGNATURE_VAULT: dict[str, str] = {}


def register_gemini_signature(call_id: Any, signature: Any) -> None:
    if not call_id or not signature:
        return
    if len(_GEMINI_SIGNATURE_VAULT) > 1000:
        _GEMINI_SIGNATURE_VAULT.clear()
    _GEMINI_SIGNATURE_VAULT[str(call_id)] = str(signature)


def gemini_signature_for(call_id: Any) -> str | None:
    return _GEMINI_SIGNATURE_VAULT.get(str(call_id)) if call_id else None


async def persist_gemini_signature(call_id: Any, signature: Any, provider_key: str = "") -> None:
    """Write a newly seen signature to the durable Postgres vault."""

    if not call_id or not signature:
        return
    try:
        from app.ai.models import AIThoughtSignature
        from app.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            existing = await db.get(AIThoughtSignature, str(call_id))
            if existing is None:
                db.add(AIThoughtSignature(
                    call_id=str(call_id), signature=str(signature), provider_key=provider_key
                ))
                await db.commit()
    except Exception:
        logger.debug("thought signature persist failed", exc_info=True)


async def prime_gemini_signatures(messages: Any) -> None:
    """Load any missing signatures for history call ids from Postgres."""

    ids: list[str] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("id"):
                ids.append(str(call["id"]))
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "tool_result" and part.get("tool_use_id"):
                    ids.append(str(part["tool_use_id"]))
        if message.get("role") == "tool" and message.get("tool_call_id"):
            ids.append(str(message["tool_call_id"]))
    missing = [i for i in dict.fromkeys(ids) if i not in _GEMINI_SIGNATURE_VAULT]
    if not missing:
        return
    try:
        from sqlalchemy import select

        from app.ai.models import AIThoughtSignature
        from app.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            rows = (
                await db.scalars(
                    select(AIThoughtSignature).where(AIThoughtSignature.call_id.in_(missing))
                )
            ).all()
            for row in rows:
                _GEMINI_SIGNATURE_VAULT[row.call_id] = row.signature
    except Exception:
        logger.debug("thought signature prime failed", exc_info=True)


def _sanitize_gemini_function_name(name: Any) -> str:
    """Map a client tool name onto Gemini's function-name pattern.

    Gemini requires names to start with a letter or underscore and contain
    only alphanumerics, underscores, dots and dashes; Codex/MCP tool names
    frequently violate this (slashes, spaces, leading digits) and Gemini
    rejects the whole request with a 400. The mapping is deterministic and
    reversible via :func:`_gemini_tool_name_maps`.
    """

    original = str(name or "")
    cleaned = re.sub(r"[^A-Za-z0-9_.\-]", "_", original.strip())
    if not cleaned:
        cleaned = "tool"
    if not (cleaned[0] == "_" or cleaned[0].isalpha()):
        cleaned = "_" + cleaned
    if len(cleaned) > 64:
        digest = 0x811C9DC5
        for char in original:
            digest = ((digest ^ ord(char)) * 0x01000193) & 0xFFFFFFFF
        cleaned = f"{cleaned[:55]}_{digest:08x}"
    return cleaned


def _gemini_tool_name_maps(tools: Any) -> tuple[dict[str, str], dict[str, str]]:
    """Return (forward, reverse) sanitized-name maps for one request's tools."""

    forward: dict[str, str] = {}
    reverse: dict[str, str] = {}
    used: set[str] = set()
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        original = str(function.get("name") or "")
        if not original or original in forward:
            continue
        sanitized = _sanitize_gemini_function_name(original)
        candidate = sanitized
        counter = 2
        while candidate in used:
            suffix = f"_{counter}"
            candidate = sanitized[: max(0, 64 - len(suffix))] + suffix
            counter += 1
        used.add(candidate)
        forward[original] = candidate
        reverse[candidate] = original
    return forward, reverse


def _gemini_safe_function_name(name: Any, forward: dict[str, str] | None) -> str:
    key = str(name or "")
    if forward and key in forward:
        return forward[key]
    return _sanitize_gemini_function_name(key)


def _gemini_tools(
    tools: Any, maps: tuple[dict[str, str], dict[str, str]] | None = None
) -> list[dict[str, Any]]:
    forward = maps[0] if maps else None
    declarations: list[dict[str, Any]] = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else tool
        declarations.append(
            {
                "name": _gemini_safe_function_name(function.get("name") or "", forward),
                "description": str(function.get("description") or ""),
                "parameters": _gemini_tool_schema(
                    function.get("parameters") or function.get("input_schema") or {}
                ),
            }
        )
    return [{"function_declarations": declarations}] if declarations else []


def _gemini_contents(
    payload: dict[str, Any],
    maps: tuple[dict[str, str], dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    forward = maps[0] if maps else None
    """Build Gemini multi-turn ``contents``, including tool calls and results.

    Thought signatures are keyed by *call ID* (not function name), so that
    multi-turn conversations where the same function is called repeatedly keep
    the correct ``thoughtSignature`` on every tool call and tool result.
    """

    messages = payload.get("messages") or []
    tool_names: dict[str, str] = {}
    tool_signatures: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict):
                call_id = str(call.get("id") or "")
                fn = call.get("function") if isinstance(call.get("function"), dict) else call
                if call_id and fn.get("name"):
                    tool_names[call_id] = _gemini_safe_function_name(fn["name"], forward)
                    if call.get("thought_signature"):
                        _sig = call.get("thought_signature") or gemini_signature_for(call_id)
                        if _sig:
                            tool_signatures[call_id] = str(_sig)

    simple = len(messages) <= 1 and not any(
        isinstance(m, dict) and (m.get("tool_calls") or m.get("role") == "tool")
        for m in messages
    )
    if simple:
        return [{"role": "user", "parts": _gemini_parts(payload)}]

    contents: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = "model" if message.get("role") in {"assistant", "model"} else "user"
        parts: list[dict[str, Any]] = []
        content = message.get("content")

        def _add_text(text: str) -> None:
            parts.extend({"text": line} for line in text.splitlines() if line.strip())

        if isinstance(content, str):
            if message.get("role") != "tool":
                _add_text(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = str(part.get("type") or "text")
                if kind == "text" and isinstance(part.get("text"), str):
                    _add_text(part["text"])
                elif (media := _extract_inline_media(part)) is not None:
                    parts.append({"inline_data": media})
                elif kind == "tool_result":
                    tool_use_id = str(part.get("tool_use_id") or "")
                    name = (
                        _gemini_safe_function_name(part["name"], forward)
                        if part.get("name")
                        else (tool_names.get(tool_use_id) or "")
                    )
                    result = part.get("content")
                    text = _text_of(result)
                    response: dict[str, Any] = {"result": text or json.dumps(result or {})}
                    if part.get("is_error"):
                        response["error"] = True
                    fn_response: dict[str, Any] = {"name": name, "response": response}
                    result_part: dict[str, Any] = {"functionResponse": fn_response}
                    # Match by call ID, not function name, so repeated calls to
                    # the same function each get their own thought signature.
                    if tool_use_id and tool_signatures.get(tool_use_id):
                        result_part["thoughtSignature"] = tool_signatures[tool_use_id]
                    parts.append(result_part)
                    if isinstance(result, list):
                        for sub in result:
                            if isinstance(sub, dict):
                                sub_media = _extract_inline_media(sub)
                                if sub_media is not None:
                                    parts.append({"inline_data": sub_media})
        for call in message.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else call
            try:
                args = json.loads(str(fn.get("arguments") or "{}"))
            except ValueError:
                args = {}
            function_call: dict[str, Any] = {
                "name": _gemini_safe_function_name(fn.get("name") or "", forward),
                "args": args if isinstance(args, dict) else {},
            }
            call_part: dict[str, Any] = {"functionCall": function_call}
            _call_sig = (
                call.get("thought_signature")
                or tool_signatures.get(str(call.get("id") or ""))
                or gemini_signature_for(str(call.get("id") or ""))
            )
            if _call_sig:
                call_part["thoughtSignature"] = str(_call_sig)
            parts.append(call_part)
        if message.get("role") == "tool":
            tool_call_id = str(message.get("tool_call_id") or "")
            name = (
                _gemini_safe_function_name(message["name"], forward)
                if message.get("name")
                else (tool_names.get(tool_call_id) or "")
            )
            fn_response: dict[str, Any] = {
                "name": name,
                "response": {"result": content if isinstance(content, str) else json.dumps(content or {})},
            }
            result_part: dict[str, Any] = {"functionResponse": fn_response}
            if tool_call_id and tool_signatures.get(tool_call_id):
                result_part["thoughtSignature"] = tool_signatures[tool_call_id]
            parts.append(result_part)
        if parts:
            contents.append({"role": role, "parts": parts})
    if not contents and payload.get("prompt"):
        contents.append({"role": "user", "parts": [{"text": str(payload["prompt"])}]})
    return contents


def _gemini_tool_config(
    options: dict[str, Any], forward: dict[str, str] | None = None
) -> dict[str, Any] | None:
    """Translate OpenAI ``tool_choice`` to Gemini ``toolConfig``.

    Forwarding tool_choice raw inside generationConfig is rejected by
    Gemini as an unknown field; the supported shape is
    ``toolConfig.functionCallingConfig.{mode, allowedFunctionNames}``.
    Allowed names use the sanitized declaration names.
    """

    choice = (options or {}).get("tool_choice")
    if choice is None:
        return None
    mode: str | None = None
    allowed: list[str] | None = None
    if isinstance(choice, str):
        mode = {"auto": "AUTO", "none": "NONE", "required": "ANY"}.get(choice)
    elif isinstance(choice, dict):
        if choice.get("type") == "function" and choice.get("name"):
            mode = "ANY"
            allowed = [_gemini_safe_function_name(str(choice["name"]), forward)]
        elif choice.get("type") == "none":
            mode = "NONE"
        elif choice.get("type") == "required":
            mode = "ANY"
        elif choice.get("type") == "auto":
            mode = "AUTO"
    if not mode:
        return None
    config: dict[str, Any] = {"mode": mode}
    if allowed:
        config["allowedFunctionNames"] = allowed
    return {"functionCallingConfig": config}


def _gemini_chat_body(payload: dict[str, Any], model: str = "") -> dict[str, Any]:
    """Build the native Gemini generateContent request body."""

    maps = _gemini_tool_name_maps(payload.get("tools"))
    # Internal only (never sent upstream): lets response parsing restore the
    # client's original tool names from Gemini's sanitized declarations.
    payload["_gemini_tool_name_map"] = maps[1]
    body: dict[str, Any] = {"contents": _gemini_contents(payload, maps)}
    options = payload.get("options") or {}
    # Capability-driven thinking defaults: keyed off the serving model's
    # advertised capabilities, never the model name.
    generation_config = _gemini_generation_config(options, model, payload.get("_gemini_capabilities"))
    if generation_config:
        body["generationConfig"] = generation_config
    system_instruction = options.get("systemInstruction") or payload.get("system")
    if isinstance(system_instruction, str) and system_instruction:
        body["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    elif isinstance(system_instruction, dict):
        body["systemInstruction"] = system_instruction
    tools = _gemini_tools(payload.get("tools"), maps)
    if tools:
        body["tools"] = tools
    # Coding agents read the operator's own repos; Google's default MEDIUM
    # safety threshold false-positives on ordinary code. BLOCK_ONLY_HIGH
    # keeps severe blocks while letting development through. Explicit
    # client safetySettings always win.
    client_safety = options.get("safetySettings")
    body["safetySettings"] = (
        client_safety
        if isinstance(client_safety, list) and client_safety
        else [
            {"category": cat, "threshold": "BLOCK_ONLY_HIGH"}
            for cat in (
                "HARM_CATEGORY_HARASSMENT",
                "HARM_CATEGORY_HATE_SPEECH",
                "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                "HARM_CATEGORY_DANGEROUS_CONTENT",
                "HARM_CATEGORY_CIVIC_INTEGRITY",
            )
        ]
    )
    tool_config = _gemini_tool_config(options, maps[0])
    if tool_config:
        body["toolConfig"] = tool_config
    return body


async def _call_gemini(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    operation: str,
    payload: dict[str, Any],
    base_url: str,
    timeout: float,
) -> ProviderResponse:
    await prime_gemini_signatures(payload.get("messages"))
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
        endpoint = "streamGenerateContent?alt=sse" if payload.get("stream") else "generateContent"
        data = await _request_json(
            spec, api_key, f"{base}/models/{model_path}:{endpoint}",
            _gemini_chat_body(payload, model), timeout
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
            if isinstance(part.get("text"), str) and not part.get("thought"):
                text_parts.append(part["text"])
            call = part.get("functionCall")
            if isinstance(call, dict):
                reverse_names = payload.get("_gemini_tool_name_map") or {}
                normalized: dict[str, Any] = {
                    "id": f"call_{uuid.uuid4().hex[:16]}",
                    "type": "function",
                    "function": {
                        "name": reverse_names.get(str(call.get("name") or ""), str(call.get("name") or "")),
                        "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
                    },
                }
                signature = part.get("thoughtSignature") or call.get("thoughtSignature")
                if signature:
                    normalized["thought_signature"] = signature
                    register_gemini_signature(normalized.get("id"), signature)
                    await persist_gemini_signature(normalized.get("id"), signature, spec.key)
                tool_calls.append(normalized)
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


def _anthropic_chat_body(payload: dict[str, Any], model: str) -> dict[str, Any]:
    """Build the native Anthropic messages request body."""

    options = payload.get("options") or {}
    body: dict[str, Any] = {
        "model": _model_id(model),
        "max_tokens": int(options.get("max_tokens") or 1024),
        "messages": _anthropic_content(payload),
    }
    if payload.get("system"):
        body["system"] = str(payload["system"])
    # Forward unrecognized/future options verbatim; the provider decides validity.
    handled = {"max_tokens", "temperature", "messages", "model", "tools", "tool_choice"}
    for key, value in options.items():
        if key not in handled and value is not None:
            body[key] = value
    if options.get("temperature") is not None:
        body["temperature"] = float(options["temperature"])
    tool_choice = options.get("tool_choice")
    if isinstance(tool_choice, str):
        body["tool_choice"] = {"type": "any"} if tool_choice == "required" else {"type": "none"} if tool_choice == "none" else {"type": "auto"}
    elif isinstance(tool_choice, dict):
        if tool_choice.get("type") == "function" and tool_choice.get("name"):
            body["tool_choice"] = {"type": "tool", "name": str(tool_choice["name"])}
        elif tool_choice.get("type") in {"auto", "any", "none"}:
            body["tool_choice"] = {"type": tool_choice["type"]}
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
                    "input_schema": function.get("parameters") or function.get("input_schema") or {"type": "object", "properties": {}},
                }
            )
        body["tools"] = converted
    return body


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
    data = await _request_json(
        spec, api_key, f"{_base(spec, base_url)}/messages",
        _anthropic_chat_body(payload, model), timeout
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


@dataclass
class ChatStream:
    """An established upstream SSE response for one provider credential."""

    spec: ProviderSpec
    response: httpx.Response
    client: httpx.AsyncClient
    model: str
    requested_model: str
    raw: bool = False
    # Sanitized -> original Gemini tool names for this request, restored into
    # client-facing tool calls while streaming.
    tool_name_map: dict[str, str] | None = None
    # Set when the request was served by a different key than the session's
    # previous affinity, so the client can show a short "Key changed." note.
    affinity_rebound: bool = False

    async def aclose(self) -> None:
        try:
            await self.response.aclose()
        finally:
            await self.client.aclose()


_INTERNAL_KEYS: frozenset[str] = frozenset({"_protocol", "_gemini_capabilities"})


def _merge_stream_body(body: dict[str, Any], model: str) -> dict[str, Any]:
    """Merge ``extra_body`` over an OpenAI-shaped streaming request body.

    Internal protocol markers (``_protocol``) are stripped so they never reach
    an upstream provider as an unknown request field.
    """

    merged = {
        key: value
        for key, value in body.items()
        if key != "extra_body" and key not in _INTERNAL_KEYS and value is not None
    }
    options = body.get("options")
    if isinstance(options, dict):
        merged.update(
            {key: value for key, value in options.items() if key not in _INTERNAL_KEYS and value is not None}
        )
    extra = body.get("extra_body")
    if isinstance(extra, dict):
        merged.update({key: value for key, value in extra.items() if value is not None})
    merged["model"] = _model_id(model)
    merged["stream"] = True
    return merged


def _native_stream_body(
    spec: ProviderSpec, body: dict[str, Any], model: str, base_url: str
) -> tuple[str, dict[str, Any], dict[str, str] | None]:
    """Build the native URL and JSON body for a streaming chat request.

    Also returns the Gemini sanitized->original tool-name map (``None`` for
    other adapters) so streamed tool calls can restore client names.
    """

    base = _base(spec, base_url)
    merged = _merge_stream_body(body, model)
    if spec.adapter == "openai_compatible":
        return f"{base}/chat/completions", _normalize_max_tokens(merged, spec), None
    payload = {
        "messages": merged.get("messages") or [],
        "prompt": "",
        "system": merged.get("system"),
        "options": {
            key: value
            for key, value in merged.items()
            if key not in {"messages", "model", "stream", "tools", "system", "extra_body", "options"}
        },
        "stream": True,
        "tools": merged.get("tools") or [],
    }
    # Carry capability metadata explicitly (stripped from merged options
    # via _INTERNAL_KEYS): _gemini_chat_body keys thinking defaults off
    # it, and dropping it here silently disabled summaries on streaming.
    if body.get("_gemini_capabilities") is not None:
        payload["_gemini_capabilities"] = body["_gemini_capabilities"]
    if spec.adapter == "gemini":
        return (
            f"{base}/models/{_model_id(model)}:streamGenerateContent?alt=sse",
            _gemini_chat_body(payload, model),
            payload.get("_gemini_tool_name_map"),
        )
    if spec.adapter == "anthropic":
        return f"{base}/messages", _anthropic_chat_body(payload, model), None
    raise ProviderCallError(f"Unsupported adapter: {spec.adapter}", code="capability_unsupported")


async def open_chat_stream(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    body: dict[str, Any],
    *,
    base_url: str = "",
    timeout: float | GenerationTimeoutPolicy = DEFAULT_TIMEOUT_POLICY,
    requested_model: str = "",
) -> ChatStream:
    """Open an upstream streaming chat response before sending client bytes.

    Any provider rejection (including 429/5xx) is raised as a
    :class:`ProviderCallError` while no client bytes have been delivered, so the
    gateway can apply quota policy and rotate to another key. Once this returns,
    the stream belongs to the client and is never retried or rotated.

    Timeout policy is split into connect, headers and read so that a reasoning
    model can spend minutes producing no visible text without the gateway
    tearing the connection down.
    """

    await prime_gemini_signatures(body.get("messages"))
    url, payload, tool_name_map = _native_stream_body(spec, body, model, base_url)
    headers = auth_headers(spec, api_key)
    headers["Accept"] = "text/event-stream"
    policy = timeout if isinstance(timeout, GenerationTimeoutPolicy) else DEFAULT_TIMEOUT_POLICY
    # Connect and write use their own deadlines; read is deliberately long so
    # slow-thinking providers aren't aborted into key rotation. The SSE
    # iterator below enforces an additional inactivity deadline on top of the
    # transport read timeout.
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(
            connect=policy.connect,
            read=max(policy.headers, policy.inactivity),
            write=policy.connect,
            pool=policy.connect,
        ),
        limits=HTTPX_LIMITS,
    )
    try:
        request = httpx.Request("POST", url, headers=headers, json=payload)
        response = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise ProviderCallError(
            f"{spec.name} request failed: {exc.__class__.__name__}",
            code="provider_unavailable",
            retryable=True,
        ) from exc
    if response.status_code >= 400:
        try:
            await response.aread()
            error = _response_error(response)
        finally:
            await response.aclose()
            await client.aclose()
        raise error
    return ChatStream(
        spec=spec,
        response=response,
        client=client,
        model=model,
        requested_model=requested_model or model,
        tool_name_map=tool_name_map,
    )


def _raw_anthropic_body(body: dict[str, Any], model: str) -> dict[str, Any]:
    """Preserve an Anthropic Messages body verbatim, swapping only the model id."""

    raw = {key: value for key, value in body.items() if value is not None}
    raw["model"] = _model_id(model)
    return raw


async def call_raw_messages(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    body: dict[str, Any],
    *,
    base_url: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    extra_headers: dict[str, str] | None = None,
) -> ProviderResponse:
    """Call an Anthropic upstream with the client's Messages body verbatim."""

    response = await _request(
        spec,
        api_key,
        f"{_base(spec, base_url)}/messages",
        _raw_anthropic_body(body, model),
        timeout=timeout,
        extra_headers=extra_headers,
    )
    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderCallError("Provider returned invalid JSON.", code="upstream_error") from exc
    if not isinstance(data, dict):
        raise ProviderCallError("Provider returned invalid JSON.", code="upstream_error")
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            text_parts.append(block["text"])
        elif block.get("type") == "tool_use":
            tool_calls.append({
                "id": block.get("id"),
                "type": "function",
                "function": {
                    "name": block.get("name"),
                    "arguments": json.dumps(block.get("input") or {}),
                },
            })
    return ProviderResponse(
        provider_key=spec.key,
        model_id=model,
        operation="chat",
        text="".join(text_parts)[:MAX_RESPONSE_CHARS],
        tool_calls=tool_calls,
        usage=data.get("usage") if isinstance(data.get("usage"), dict) else {},
        raw=data,
        response_headers=dict(response.headers),
    )


async def open_raw_messages_stream(
    spec: ProviderSpec,
    api_key: str,
    model: str,
    body: dict[str, Any],
    *,
    base_url: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    extra_headers: dict[str, str] | None = None,
) -> ChatStream:
    """Open an Anthropic upstream SSE stream, preserving the client body verbatim."""

    headers = auth_headers(spec, api_key)
    if extra_headers:
        headers.update(extra_headers)
    headers["Accept"] = "text/event-stream"
    # Stream opens wait for upstream headers, which thinking models delay
    # until the first chunk (legitimately minutes): use a long read timeout
    # so slow-but-valid generations aren't aborted into key rotation.
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, read=max(timeout, 300.0)), limits=HTTPX_LIMITS
    )
    try:
        request = httpx.Request(
            "POST",
            f"{_base(spec, base_url)}/messages",
            headers=headers,
            json=_raw_anthropic_body(body, model),
        )
        response = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise ProviderCallError(
            f"{spec.name} request failed: {exc.__class__.__name__}",
            code="provider_unavailable",
            retryable=True,
        ) from exc
    if response.status_code >= 400:
        try:
            await response.aread()
            error = _response_error(response)
        finally:
            await response.aclose()
        raise error
    return ChatStream(
        spec=spec,
        response=response,
        client=client,
        model=model,
        requested_model=str(body.get("model") or model),
        raw=True,
    )


def _sse_frame(event: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n".encode("utf-8")


_DONE_FRAME = b"data: [DONE]\n\n"


def _openai_chunk(model: str, chunk_id: str, created: int, delta: dict[str, Any],
                  finish_reason: str | None = None, usage: dict[str, Any] | None = None) -> dict[str, Any]:
    chunk: dict[str, Any] = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage:
        chunk["usage"] = usage
    return chunk


async def _iter_sse_data(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Yield parsed JSON payloads from SSE ``data:`` frames."""

    data_lines: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data_lines:
                raw = "\n".join(data_lines)
                data_lines = []
                if raw != "[DONE]":
                    try:
                        payload = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(payload, dict):
                        yield payload
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    if data_lines:
        raw = "\n".join(data_lines)
        if raw != "[DONE]":
            try:
                payload = json.loads(raw)
            except ValueError:
                return
            if isinstance(payload, dict):
                yield payload


class StreamInactivityError(ProviderCallError):
    """Raised when the provider stops emitting valid events within the inactivity window.

    Carries ``timeout_reason`` so the gateway can record exactly why a
    long-running generation was terminated instead of fabricating a finish.
    """

    def __init__(self, timeout_reason: str, *, retryable: bool = True) -> None:
        super().__init__(
            f"Stream inactivity timeout: {timeout_reason}",
            code="stream_inactivity_timeout",
            status_code=None,
            retryable=retryable,
        )
        self.timeout_reason = timeout_reason


class _SSEActivityTracker:
    """Wrap an SSE event iterator with inactivity and timing tracking.

    Tracks time-to-first-event, time-to-first-visible-text, last-activity
    timestamp, total duration, continuation count and stream interruption
    count. Enforces an inactivity deadline on each event wait so a provider
    that goes silent is eventually terminated with a recorded reason rather
    than hanging forever.
    """

    def __init__(
        self,
        iterator: AsyncIterator[dict[str, Any]],
        *,
        inactivity_seconds: float,
        total_seconds: float,
        first_event_seconds: float,
    ) -> None:
        self._iterator = iterator
        self._inactivity = inactivity_seconds
        self._total = total_seconds
        self._first_event = first_event_seconds
        self._started = time.monotonic()
        self._last_activity = self._started
        self._first_event_at: float | None = None
        self._first_visible_text_at: float | None = None
        self._continuation_count = 0
        self._interruption_count = 0
        self._timed_out = False
        self._timeout_reason: str | None = None

    @property
    def duration(self) -> float:
        return time.monotonic() - self._started

    @property
    def time_to_first_event(self) -> float | None:
        return self._first_event_at

    @property
    def time_to_first_visible_text(self) -> float | None:
        return self._first_visible_text_at

    @property
    def continuation_count(self) -> int:
        return self._continuation_count

    @property
    def interruption_count(self) -> int:
        return self._interruption_count

    @property
    def timed_out(self) -> bool:
        return self._timed_out

    @property
    def timeout_reason(self) -> str | None:
        return self._timeout_reason

    def _check_total(self) -> None:
        if self._total and self.duration > self._total:
            self._timed_out = True
            self._timeout_reason = "total_generation_timeout"
            raise StreamInactivityError("total_generation_timeout", retryable=False)

    def _check_inactivity(self) -> None:
        if self._inactivity and (time.monotonic() - self._last_activity) > self._inactivity:
            self._timed_out = True
            self._timeout_reason = "stream_inactivity"
            raise StreamInactivityError("stream_inactivity", retryable=True)

    async def __anext__(self) -> dict[str, Any]:
        self._check_total()
        self._check_inactivity()
        try:
            event = await asyncio.wait_for(
                self._iterator.__anext__(), timeout=self._inactivity or None
            )
        except StopAsyncIteration:
            raise
        except asyncio.TimeoutError:
            self._timed_out = True
            self._timeout_reason = "stream_inactivity"
            raise StreamInactivityError("stream_inactivity", retryable=True) from None
        now = time.monotonic()
        self._last_activity = now
        if self._first_event_at is None:
            self._first_event_at = now - self._started
        # Count continuation events: Gemini sends multiple candidates/events
        # for a single generation when thinking or tool use is involved.
        if isinstance(event, dict) and event.get("candidates"):
            self._continuation_count += 1
        # Track first visible text (content or reasoning part).
        if isinstance(event, dict):
            candidates = event.get("candidates")
            if isinstance(candidates, list) and candidates:
                candidate = candidates[0]
                if isinstance(candidate, dict):
                    content = candidate.get("content")
                    if isinstance(content, dict):
                        parts = content.get("parts")
                        if isinstance(parts, list):
                            for part in parts:
                                if isinstance(part, dict) and isinstance(
                                    part.get("text"), str
                                ) and part.get("text"):
                                    if self._first_visible_text_at is None:
                                        self._first_visible_text_at = now - self._started
                                    break
        return event

    def __aiter__(self) -> "_SSEActivityTracker":
        return self


# Timeout error codes for routing and dashboard visibility.
GENERATION_TIMEOUT_CONNECT = "connect_timeout"
GENERATION_TIMEOUT_HEADERS = "headers_timeout"
GENERATION_TIMEOUT_FIRST_EVENT = "first_event_timeout"
GENERATION_TIMEOUT_INACTIVITY = "stream_inactivity_timeout"
GENERATION_TIMEOUT_TOTAL = "total_generation_timeout"
GENERATION_TIMEOUT_CLIENT_DISCONNECT = "client_disconnect"
GENERATION_TIMEOUT_TOOL_EXECUTION = "tool_execution_timeout"
GENERATION_TIMEOUT_CONTINUATION = "continuation_timeout"




_GEMINI_FINISH_REASONS = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "BLOCKLIST": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "SPII": "content_filter",
}


def _map_usage(usage: Any) -> dict[str, int]:
    """Best-effort mapping of provider usage onto OpenAI's token counts.

    Includes ``reasoning_tokens`` when the provider reports them (e.g.
    Gemini's ``thoughtsTokenCount``).
    """
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "reasoning_tokens": 0}
    prompt = (
        usage.get("prompt_tokens")
        or usage.get("input_tokens")
        or usage.get("promptTokenCount")
        or 0
    )
    completion = (
        usage.get("completion_tokens")
        or usage.get("output_tokens")
        or usage.get("candidatesTokenCount")
        or 0
    )
    reasoning = usage.get("thoughtsTokenCount") or usage.get("reasoning_tokens") or 0
    total = usage.get("total_tokens") or usage.get("totalTokenCount") or (int(prompt) + int(completion))
    mapped = {
        "prompt_tokens": int(prompt or 0),
        "completion_tokens": int(completion or 0),
        "total_tokens": int(total or 0),
        "reasoning_tokens": int(reasoning or 0),
    }
    # Only when the provider actually reported cache usage (absent = unknown,
    # distinct from a reported zero) — also keeps client-facing usage clean.
    for _key in ("cachedContentTokenCount", "cached_tokens", "cache_read_input_tokens"):
        if usage.get(_key) is not None:
            mapped["cached_tokens"] = int(usage[_key] or 0)
            break
    return mapped


async def _iter_gemini_chunks(stream: ChatStream, chunk_id: str, created: int) -> AsyncIterator[bytes]:
    finished = False
    usage: dict[str, Any] | None = None
    tool_index = 0
    async for event in _iter_sse_data(stream.response):
        if event.get("usageMetadata"):
            usage = _map_usage(event["usageMetadata"])
            try:
                stream.actual_total_tokens = usage.get("total_tokens")  # noqa: SLOTS000 - telemetry only
                # Present-vs-absent matters: absent = provider didn't say.
                if event["usageMetadata"].get("cachedContentTokenCount") is not None:
                    stream.cached_tokens = int(event["usageMetadata"]["cachedContentTokenCount"])  # noqa: SLOTS000
            except Exception:
                pass
        candidates = event.get("candidates")
        candidate = candidates[0] if isinstance(candidates, list) and candidates else {}
        if not isinstance(candidate, dict):
            continue
        content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
        parts = content.get("parts") if isinstance(content.get("parts"), list) else []
        delta: dict[str, Any] = {}
        for part in parts:
            if not isinstance(part, dict):
                continue
            text = part.get("text")
            if isinstance(text, str) and text:
                key = "reasoning_content" if part.get("thought") else "content"
                delta[key] = delta.get(key, "") + text
            call = part.get("functionCall")
            if isinstance(call, dict):
                calls = delta.setdefault("tool_calls", [])
                reverse_names = stream.tool_name_map or {}
                item: dict[str, Any] = {
                    "index": tool_index,
                    "id": f"call_{uuid.uuid4().hex[:16]}",
                    "type": "function",
                    "function": {
                        "name": reverse_names.get(str(call.get("name") or ""), str(call.get("name") or "")),
                        "arguments": json.dumps(call.get("args") or {}, ensure_ascii=False),
                    },
                }
                signature = part.get("thoughtSignature") or call.get("thoughtSignature")
                if signature:
                    item["thought_signature"] = signature
                    register_gemini_signature(item.get("id"), signature)
                    await persist_gemini_signature(item.get("id"), signature, stream.spec.key)
                calls.append(item)
                tool_index += 1
        finish = _GEMINI_FINISH_REASONS.get(str(candidate.get("finishReason") or ""))
        if delta or finish:
            yield _sse_frame(_openai_chunk(
                stream.requested_model, chunk_id, created, delta, finish,
                usage if finish else None,
            ))
        if finish:
            finished = True
            usage = None
    if not finished or usage:
        yield _sse_frame(_openai_chunk(
            stream.requested_model, chunk_id, created, {}, "stop" if not finished else None, usage
        ))
    yield _DONE_FRAME


async def _iter_anthropic_chunks(stream: ChatStream, chunk_id: str, created: int) -> AsyncIterator[bytes]:
    finished = False
    usage: dict[str, Any] | None = None
    tool_blocks: dict[int, dict[str, str]] = {}
    async for event in _iter_sse_data(stream.response):
        kind = event.get("type")
        if kind == "content_block_start":
            block = event.get("content_block") if isinstance(event.get("content_block"), dict) else {}
            if block.get("type") == "tool_use":
                index = int(event.get("index") or 0)
                tool_blocks[index] = {"id": str(block.get("id") or ""), "name": str(block.get("name") or "")}
        elif kind == "content_block_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                yield _sse_frame(_openai_chunk(
                    stream.requested_model, chunk_id, created, {"content": delta["text"]}
                ))
            elif delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
                yield _sse_frame(_openai_chunk(
                    stream.requested_model, chunk_id, created, {"reasoning_content": delta["thinking"]}
                ))
            elif delta.get("type") == "input_json_delta" and isinstance(delta.get("partial_json"), str):
                index = int(event.get("index") or 0)
                info = tool_blocks.setdefault(index, {"id": "", "name": ""})
                yield _sse_frame(_openai_chunk(
                    stream.requested_model, chunk_id, created,
                    {"tool_calls": [{
                        "index": index,
                        "id": info["id"],
                        "type": "function",
                        "function": {"name": info["name"], "arguments": delta["partial_json"]},
                    }]},
                ))
        elif kind == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            usage = _map_usage(event.get("usage"))
            try:
                stream.actual_total_tokens = usage.get("total_tokens")  # noqa: SLOTS000 - telemetry only
            except Exception:
                pass
            reason = {"end_turn": "stop", "max_tokens": "length", "stop_sequence": "stop"}.get(
                str(delta.get("stop_reason") or "")
            )
            if reason:
                finished = True
                yield _sse_frame(_openai_chunk(
                    stream.requested_model, chunk_id, created, {}, reason, usage
                ))
        elif kind == "message_stop":
            finished = True
    if not finished:
        yield _sse_frame(_openai_chunk(
            stream.requested_model, chunk_id, created, {}, "stop", usage
        ))
    yield _DONE_FRAME


async def iter_chat_sse(stream: ChatStream) -> AsyncIterator[bytes]:
    """Yield SSE bytes for the client, then always close the upstream stream."""

    chunk_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    _started = time.monotonic()
    _first_at: float | None = None
    _failed = False
    _cancelled = False
    _done_sent = False
    # Emit key-change notice before upstream bytes if the session was
    # rebound to a different credential.
    if getattr(stream, "affinity_rebound", False):
        yield _sse_frame({
            "choices": [{"index": 0, "delta": {"reasoning_content": "Key changed.\n"}, "finish_reason": None}],
            "id": chunk_id, "object": "chat.completion.chunk", "created": created,
        })
    try:
        if stream.raw:
            async for raw in stream.response.aiter_raw():
                if _first_at is None:
                    _first_at = time.monotonic()
                yield raw
        elif stream.spec.adapter == "openai_compatible":
            # OpenAI-compatible SSE is forwarded byte-for-byte, including
            # provider-specific chunk fields and [DONE] framing.
            async for raw in stream.response.aiter_raw():
                if _first_at is None:
                    _first_at = time.monotonic()
                yield raw
        elif stream.spec.adapter == "gemini":
            async for frame in _iter_gemini_chunks(stream, chunk_id, created):
                if _first_at is None:
                    _first_at = time.monotonic()
                yield frame
        elif stream.spec.adapter == "anthropic":
            async for frame in _iter_anthropic_chunks(stream, chunk_id, created):
                if _first_at is None:
                    _first_at = time.monotonic()
                yield frame
        else:
            raise ProviderCallError(f"Unsupported adapter: {stream.spec.adapter}", code="capability_unsupported")
    except ProviderCallError as exc:
        _failed = True
        # Mid-stream upstream failure: explicit error frame instead of a
        # silently truncated stream (clients report that as "ended without
        # finish_reason"). Never fabricate a successful finish.
        yield _sse_frame({"error": {"message": exc.message, "type": "server_error", "code": exc.code or "stream_error"}})
        yield _DONE_FRAME
        _done_sent = True
    except (GeneratorExit, asyncio.CancelledError):
        _cancelled = True
        raise
    except Exception as exc:  # noqa: BLE001 - surfaced to the client below
        _failed = True
        yield _sse_frame({"error": {"message": str(exc), "type": "server_error", "code": "stream_error"}})
        yield _DONE_FRAME
        _done_sent = True
    finally:
        try:
            _actual = getattr(stream, "actual_total_tokens", None)
            logger.info(json.dumps({
                "event": "gateway_stream",
                "model": getattr(stream, "requested_model", None),
                "provider": getattr(stream.spec, "key", None) or getattr(stream.spec, "adapter", None),
                "outcome": "cancelled" if _cancelled else "error" if _failed else "completed",
                "duration_ms": int((time.monotonic() - _started) * 1000),
                "first_chunk_ms": int((_first_at - _started) * 1000) if _first_at else None,
                "actual_tokens": _actual,
                "cached_tokens": getattr(stream, "cached_tokens", None),
                "tokens_source": "provider" if _actual is not None else "estimate",
            }, default=str))
        except Exception:
            pass
        if not _failed and not _cancelled and not _done_sent:
            yield _DONE_FRAME
        await stream.aclose()
