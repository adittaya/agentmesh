"""Gemini provider adapter contract implementation.

Implements the ProviderAdapterContract for Google Gemini models. All behavior
is capability-driven: thinking defaults, tool calling, streaming, and multimodal
support are keyed off the model's advertised capabilities, never the model name.
"""

from __future__ import annotations

from typing import Any

from app.ai.capabilities import build_capability_states
from app.ai.provider_contract import (
    ALL_CAPABILITY_KEYS,
    CONTEXT_CAPABILITIES,
    MODALITY_CAPABILITIES,
    STREAMING_CAPABILITIES,
    THINKING_CAPABILITIES,
    TOOL_CAPABILITIES,
    ProviderAdapterContract,
    ProviderCapability,
    capability_display_name,
)

# Gemini capability key -> internal capability key mapping.
# These keys are verified against the Gemini API documentation and the
# provider's actual /models metadata.
_GEMINI_CAPABILITY_MAP: dict[str, str] = {
    # Thinking/reasoning
    "text.reasoning": "thinking.reasoning",
    "language.adaptive_thinking": "thinking.continuation",
    # Tool calling
    "tool_calling.function": "tools.function_calling",
    "tool_calling.structured": "tools.multiple_calls",
    # Streaming
    "streaming.text": "streaming.text",
    # Modalities
    "vision.understanding": "input.image",
    "audio.understanding": "input.audio",
    "video.understanding": "input.video",
    "documents.pdf_understanding": "input.document",
    "output.text": "output.text",
    # Context
    "text.chat": "context.window_reported",
}


def _internal_capabilities_from_states(
    states: dict[str, dict[str, Any]],
    raw_capabilities: list[str] | None = None,
) -> dict[str, ProviderCapability]:
    """Build ProviderCapability entries from four-state capability states.

    Also checks the raw capabilities list directly so that capabilities
    explicitly listed by the catalog are honored even when the four-state
    detection engine hasn't classified them through its heuristics.
    """

    raw_keys = set(raw_capabilities or [])
    capabilities: dict[str, ProviderCapability] = {}
    for internal_key in ALL_CAPABILITY_KEYS:
        # Find which Gemini capability key maps to this internal key.
        gemini_keys = [k for k, v in _GEMINI_CAPABILITY_MAP.items() if v == internal_key]
        if not gemini_keys:
            # Internal capability not mapped from any Gemini key; check if
            # it appears directly in the raw capabilities list.
            if internal_key in raw_keys:
                capabilities[internal_key] = ProviderCapability(
                    key=internal_key,
                    label=capability_display_name(internal_key),
                    supported=True,
                    runtime_verified=False,
                    source="catalog",
                )
            continue
        gemini_key = gemini_keys[0]
        # A capability is supported if either the four-state engine says so
        # OR it appears directly in the raw capabilities list.
        entry = states.get(gemini_key)
        supported = False
        source = "inferred"
        if entry:
            state = entry.get("state", "unknown")
            supported = state in {"supported", "conditional"}
            evidence = entry.get("evidence", [])
            source = evidence[0].get("source", "inferred") if evidence else "inferred"
        if not supported and gemini_key in raw_keys:
            supported = True
            source = "catalog"
        if supported:
            capabilities[internal_key] = ProviderCapability(
                key=internal_key,
                label=capability_display_name(internal_key),
                supported=supported,
                runtime_verified=(source == "runtime_test"),
                source=source,
            )
    return capabilities


class GeminiProviderContract(ProviderAdapterContract):
    """Gemini-specific implementation of ProviderAdapterContract."""

    provider_key = "gemini"
    provider_name = "Google Gemini"

    def __init__(self, capabilities: list[str] | None = None) -> None:
        """Initialize with the model's effective capability list.

        ``capabilities`` comes from the catalog's effective_capabilities()
        for this specific model — not hardcoded.
        """

        states = build_capability_states("gemini", {"capabilities": capabilities or []})
        self._capabilities = _internal_capabilities_from_states(states, capabilities)
        self._thinking_models = {
            k for k, v in self._capabilities.items()
            if k in THINKING_CAPABILITIES and v.supported
        }
        self._tool_models = {
            k for k, v in self._capabilities.items()
            if k in TOOL_CAPABILITIES and v.supported
        }
        self._streaming_models = {
            k for k, v in self._capabilities.items()
            if k in STREAMING_CAPABILITIES and v.supported
        }
        self._modality_models = {
            k for k, v in self._capabilities.items()
            if k in MODALITY_CAPABILITIES and v.supported
        }
        self._context_models = {
            k for k, v in self._capabilities.items()
            if k in CONTEXT_CAPABILITIES and v.supported
        }

    def supports(self, capability_key: str) -> bool:
        cap = self._capabilities.get(capability_key)
        return bool(cap and cap.supported)

    def supported_capabilities(self) -> list[str]:
        return sorted(k for k, v in self._capabilities.items() if v.supported)

    def capability_config(self, capability_key: str) -> dict[str, Any]:
        cap = self._capabilities.get(capability_key)
        return dict(cap.config) if cap else {}

    def normalize_thinking_config(
        self, options: dict[str, Any], capabilities: list[str]
    ) -> dict[str, Any]:
        """Translate client thinking options into Gemini thinkingConfig.

        Only applies thinking defaults when the model advertises
        ``thinking.reasoning`` or ``thinking.continuation``. Explicit client
        settings always win.
        """

        options = options or {}
        caps = set(capabilities or [])
        supports_thinking = (
            "text.reasoning" in caps or "language.adaptive_thinking" in caps
        )
        if not supports_thinking:
            return {}

        thinking: dict[str, Any] = {}
        effort = (
            options.get("thinking_level")
            or options.get("reasoning_effort")
            or options.get("thinkingConfig", {}).get("thinkingLevel")
        )
        if isinstance(effort, str) and effort.strip():
            thinking["thinkingLevel"] = effort.strip().upper()
        if isinstance(options.get("includeThoughts"), bool):
            thinking["includeThoughts"] = options["includeThoughts"]
        elif isinstance(options.get("thinking_summaries"), str):
            thinking["includeThoughts"] = (
                options["thinking_summaries"].strip().lower() == "auto"
            )
        elif isinstance(options.get("thinking"), dict):
            if options["thinking"].get("type") == "enabled":
                thinking.setdefault("includeThoughts", True)
        native = options.get("thinkingConfig")
        if isinstance(native, dict):
            thinking.update(native)
        # Default thinking level MEDIUM for thinking-capable models when the
        # client did not specify one. Google recommends MEDIUM for interactive
        # coding; explicit client effort always wins.
        if not thinking.get("thinkingLevel"):
            thinking["thinkingLevel"] = "MEDIUM"
        # Default thought summaries ON for thinking-capable models only when
        # the client did not set thinkingLevel explicitly. If the client set
        # thinkingLevel, they can also set includeThoughts explicitly.
        if thinking.get("includeThoughts") is None and not effort:
            thinking["includeThoughts"] = True
        return {"thinkingConfig": thinking} if thinking else {}

    def extract_thinking_from_response(
        self, raw_response: dict[str, Any]
    ) -> dict[str, Any]:
        """Extract thinking data from a Gemini generateContent response."""

        reasoning_text = ""
        thinking_tokens = 0
        thought_signatures: list[tuple[str, str]] = []
        continuation_token = None

        candidates = raw_response.get("candidates") if isinstance(raw_response, dict) else None
        if isinstance(candidates, list) and candidates:
            candidate = candidates[0]
            if isinstance(candidate, dict):
                content = candidate.get("content")
                if isinstance(content, dict):
                    parts = content.get("parts")
                    if isinstance(parts, list):
                        for part in parts:
                            if not isinstance(part, dict):
                                continue
                            text = part.get("text")
                            if isinstance(text, str) and text and part.get("thought"):
                                reasoning_text += text
                            sig = part.get("thoughtSignature") or (
                                part.get("functionCall") or {}
                            ).get("thoughtSignature") if isinstance(part.get("functionCall"), dict) else None
                            if sig:
                                call_id = str(part.get("functionCall", {}).get("name", "") or "")
                                thought_signatures.append((call_id, str(sig)))
                # Gemini may return a continuation token in some contexts.
                continuation_token = candidate.get("continuationToken") or None

        usage = raw_response.get("usageMetadata") if isinstance(raw_response, dict) else None
        if isinstance(usage, dict):
            thinking_tokens = usage.get("thoughtsTokenCount") or 0

        return {
            "reasoning_text": reasoning_text,
            "thinking_tokens": thinking_tokens,
            "thought_signatures": thought_signatures,
            "continuation_token": continuation_token,
        }

    def extract_usage_from_response(
        self, raw_response: dict[str, Any]
    ) -> dict[str, int | None]:
        """Extract token usage from a Gemini response."""

        usage = raw_response.get("usageMetadata") if isinstance(raw_response, dict) else None
        if not isinstance(usage, dict):
            return {"prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "total_tokens": None}
        return {
            "prompt_tokens": usage.get("promptTokenCount"),
            "completion_tokens": usage.get("candidatesTokenCount"),
            "reasoning_tokens": usage.get("thoughtsTokenCount"),
            "total_tokens": usage.get("totalTokenCount"),
        }

    def classify_provider_error(
        self, status_code: int, message: str, code: str | None = None
    ) -> dict[str, Any]:
        """Classify a Gemini provider error."""

        message = message or ""
        msg_lower = message.lower()

        # Authentication errors
        if status_code in (401, 403):
            return {
                "category": "invalid",
                "scope": "key",
                "retryable": False,
                "rotate": True,
                "pause_seconds": None,
                "reset_at": None,
                "detail": "Google rejected this API key.",
            }

        # Quota / rate limiting
        if status_code == 429:
            if "billing" in msg_lower or "credit" in msg_lower or "spend" in msg_lower:
                return {
                    "category": "credits",
                    "scope": "key",
                    "retryable": True,
                    "rotate": True,
                    "pause_seconds": 21600,
                    "reset_at": None,
                    "detail": "Google credits/billing limit reached.",
                }
            if "daily" in msg_lower or "per day" in msg_lower:
                return {
                    "category": "daily",
                    "scope": "key",
                    "retryable": True,
                    "rotate": True,
                    "pause_seconds": 86400,
                    "reset_at": None,
                    "detail": "Google daily quota reached.",
                }
            if "token" in msg_lower or "tpm" in msg_lower:
                return {
                    "category": "tpm",
                    "scope": "key",
                    "retryable": True,
                    "rotate": True,
                    "pause_seconds": 60,
                    "reset_at": None,
                    "detail": "Google TPM quota reached.",
                }
            return {
                "category": "rpm",
                "scope": "key",
                "retryable": True,
                "rotate": True,
                "pause_seconds": 60,
                "reset_at": None,
                "detail": "Google RPM quota reached.",
            }

        # Server errors
        if status_code in (503, 529):
            return {
                "category": "overload",
                "scope": "key",
                "retryable": True,
                "rotate": False,
                "pause_seconds": None,
                "reset_at": None,
                "detail": "Google provider temporarily overloaded.",
            }
        if status_code and status_code >= 500:
            return {
                "category": "server",
                "scope": "key",
                "retryable": True,
                "rotate": False,
                "pause_seconds": None,
                "reset_at": None,
                "detail": "Google provider returned a server error.",
            }

        # Client errors
        if status_code in (400, 404, 413, 422):
            return {
                "category": "permanent",
                "scope": "key",
                "retryable": False,
                "rotate": False,
                "pause_seconds": None,
                "reset_at": None,
                "detail": "Google rejected the request as invalid.",
            }

        return {
            "category": "unknown",
            "scope": "key",
            "retryable": False,
            "rotate": False,
            "pause_seconds": None,
            "reset_at": None,
            "detail": f"Google error {status_code}: {message}",
        }


# Singleton cache: model_id -> GeminiProviderContract
_gemini_contracts: dict[str, GeminiProviderContract] = {}


def get_gemini_contract(
    model_id: str, capabilities: list[str] | None = None
) -> GeminiProviderContract:
    """Get or create a GeminiProviderContract for a model.

    Cached per model_id to avoid re-classifying capabilities on every request.
    """

    key = model_id
    if key not in _gemini_contracts:
        _gemini_contracts[key] = GeminiProviderContract(capabilities)
    return _gemini_contracts[key]
