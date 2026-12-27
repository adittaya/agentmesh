"""Provider capability interface and adapter contract.

Defines a standardized, provider-independent capability surface that every
provider adapter must implement. Capabilities are capability-driven rather
than name-driven: a feature is only advertised when the adapter can actually
handle it at runtime, verified through provider metadata or explicit
administrator overrides.

Used by the orchestration core to make routing, thinking-visibility, streaming
and continuation decisions without knowing which provider is serving.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ProviderCapability:
    """One capability of one provider adapter.

    ``runtime_verified`` means the adapter tested the provider API and
    confirmed support. ``source`` records where the capability claim came from
    (provider_api, provider_docs, admin_override, inferred). Never promote
    inferred to verified without a runtime test.
    """

    key: str
    label: str
    supported: bool = False
    runtime_verified: bool = False
    source: str = "inferred"
    notes: str = ""
    # Adapter-specific configuration hints for this capability.
    config: dict[str, Any] = field(default_factory=dict)


# Evidence source hierarchy (strongest first), matching capabilities.py.
EVIDENCE_SOURCES: tuple[str, ...] = (
    "provider_api",
    "provider_docs",
    "model_card",
    "runtime_test",
    "admin_override",
    "inferred",
)

# Capability keys that every provider adapter may implement. The orchestration
# core reads these to make decisions without knowing the provider.
THINKING_CAPABILITIES: frozenset[str] = frozenset({
    "thinking.summaries",      # Provider returns user-displayable thinking summaries
    "thinking.reasoning",      # Provider supports reasoning/thinking mode
    "thinking.tokens",         # Provider reports reasoning token counts
    "thinking.continuation",   # Provider supports continuation tokens across turns
})
TOOL_CAPABILITIES: frozenset[str] = frozenset({
    "tools.function_calling",   # Provider supports tool/function calls
    "tools.multiple_calls",     # Provider supports multiple tool calls per response
    "tools.parallel",           # Provider supports parallel tool execution
    "tools.thought_signature",  # Provider requires/uses thought signatures on calls
})
STREAMING_CAPABILITIES: frozenset[str] = frozenset({
    "streaming.text",           # Provider supports streaming text responses
    "streaming.thinking",       # Provider streams thinking/reasoning events
    "streaming.tool_calls",     # Provider streams tool call deltas
    "streaming.usage",          # Provider reports usage in stream events
})
MODALITY_CAPABILITIES: frozenset[str] = frozenset({
    "input.text",               # Provider accepts text input
    "input.image",              # Provider accepts image input
    "input.audio",              # Provider accepts audio input
    "input.video",              # Provider accepts video input
    "input.document",           # Provider accepts document/file input
    "output.text",              # Provider produces text output
    "output.image",             # Provider produces image output
    "output.audio",             # Provider produces audio output
})
CONTEXT_CAPABILITIES: frozenset[str] = frozenset({
    "context.window_reported",  # Provider reports context window size
    "context.tokens_reported",  # Provider reports token counts
    "context.continuation",     # Provider supports conversation continuation
})

ALL_CAPABILITY_KEYS = (
    THINKING_CAPABILITIES | TOOL_CAPABILITIES | STREAMING_CAPABILITIES
    | MODALITY_CAPABILITIES | CONTEXT_CAPABILITIES
)


def capability_display_name(key: str) -> str:
    """Human-readable label for a capability key."""

    labels = {
        "thinking.summaries": "Thinking summaries",
        "thinking.reasoning": "Reasoning/thinking mode",
        "thinking.tokens": "Reasoning token reporting",
        "thinking.continuation": "Thinking continuation tokens",
        "tools.function_calling": "Function calling",
        "tools.multiple_calls": "Multiple tool calls",
        "tools.parallel": "Parallel tool execution",
        "tools.thought_signature": "Thought signatures",
        "streaming.text": "Text streaming",
        "streaming.thinking": "Thinking event streaming",
        "streaming.tool_calls": "Tool call streaming",
        "streaming.usage": "Stream usage reporting",
        "input.text": "Text input",
        "input.image": "Image input",
        "input.audio": "Audio input",
        "input.video": "Video input",
        "input.document": "Document input",
        "output.text": "Text output",
        "output.image": "Image output",
        "output.audio": "Audio output",
        "context.window_reported": "Context window reporting",
        "context.tokens_reported": "Token count reporting",
        "context.continuation": "Conversation continuation",
    }
    return labels.get(key, key)


class ProviderAdapterContract:
    """Base contract that every provider adapter must satisfy.

    The orchestration core calls these methods to make provider-agnostic
    decisions. Each provider adapter (Gemini, Anthropic, OpenAI-compatible,
    etc.) implements this contract in its own module.
    """

    provider_key: str
    provider_name: str

    def supports(self, capability_key: str) -> bool:
        """Return True if this adapter can handle ``capability_key`` at runtime.

        Must be capability-driven: keyed off provider metadata or runtime
        tests, never off the model name.
        """
        raise NotImplementedError

    def supported_capabilities(self) -> list[str]:
        """Return all capability keys this adapter supports."""

        raise NotImplementedError

    def capability_config(self, capability_key: str) -> dict[str, Any]:
        """Return adapter-specific configuration hints for a capability."""

        return {}

    def normalize_thinking_config(
        self, options: dict[str, Any], capabilities: list[str]
    ) -> dict[str, Any]:
        """Translate client thinking options into provider-native format.

        Returns the provider-native thinking configuration dict. Must not
        fabricate thinking settings: if the model doesn't advertise
        ``thinking.reasoning``, return an empty dict (no thinking defaults).
        """
        return {}

    def extract_thinking_from_response(
        self, raw_response: dict[str, Any]
    ) -> dict[str, Any]:
        """Extract thinking-related data from a raw provider response.

        Returns a dict with keys:
          - ``reasoning_text``: visible thinking summary text (or "")
          - ``thinking_tokens``: reasoning token count (or 0)
          - ``thought_signatures``: list of (call_id, signature) pairs
          - ``continuation_token``: continuation token (or None)
        """
        return {
            "reasoning_text": "",
            "thinking_tokens": 0,
            "thought_signatures": [],
            "continuation_token": None,
        }

    def extract_usage_from_response(
        self, raw_response: dict[str, Any]
    ) -> dict[str, int | None]:
        """Extract token usage from a raw provider response.

        Returns keys: ``prompt_tokens``, ``completion_tokens``,
        ``reasoning_tokens``, ``total_tokens`` (each may be None).
        """
        return {
            "prompt_tokens": None,
            "completion_tokens": None,
            "reasoning_tokens": None,
            "total_tokens": None,
        }

    def classify_provider_error(
        self, status_code: int, message: str, code: str | None = None
    ) -> dict[str, Any]:
        """Classify a provider error for routing decisions.

        Returns keys: ``category``, ``scope``, ``retryable``, ``rotate``,
        ``pause_seconds``, ``reset_at``, ``detail``.
        """
        return {
            "category": "unknown",
            "scope": "key",
            "retryable": False,
            "rotate": False,
            "pause_seconds": None,
            "reset_at": None,
            "detail": message or "Unknown provider error.",
        }
