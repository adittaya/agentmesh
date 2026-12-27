"""Anthropic provider adapter contract implementation.

Implements the ProviderAdapterContract for Anthropic Claude models.
"""

from __future__ import annotations

from typing import Any

from app.ai.capabilities import build_capability_states
from app.ai.provider_contract import (
    ALL_CAPABILITY_KEYS,
    THINKING_CAPABILITIES,
    TOOL_CAPABILITIES,
    ProviderAdapterContract,
    ProviderCapability,
    capability_display_name,
)

# Anthropic capability key -> internal capability key mapping.
_ANTHROPIC_CAPABILITY_MAP: dict[str, str] = {
    "text.reasoning": "thinking.reasoning",
    "thinking": "thinking.reasoning",
    "tool_calling.function": "tools.function_calling",
    "function_calling": "tools.function_calling",
    "vision": "input.image",
    "audio": "input.audio",
    "streaming.text": "streaming.text",
    "streaming.thinking": "streaming.thinking",
    "text.chat": "context.window_reported",
}


def _internal_capabilities_from_states(
    states: dict[str, dict[str, Any]],
    raw_capabilities: list[str] | None = None,
) -> dict[str, ProviderCapability]:
    raw_keys = set(raw_capabilities or [])
    capabilities: dict[str, ProviderCapability] = {}
    for internal_key in ALL_CAPABILITY_KEYS:
        anthropic_keys = [k for k, v in _ANTHROPIC_CAPABILITY_MAP.items() if v == internal_key]
        if not anthropic_keys:
            if internal_key in raw_keys:
                capabilities[internal_key] = ProviderCapability(
                    key=internal_key,
                    label=capability_display_name(internal_key),
                    supported=True,
                    runtime_verified=False,
                    source="catalog",
                )
            continue
        anthropic_key = anthropic_keys[0]
        entry = states.get(anthropic_key)
        supported = False
        source = "inferred"
        if entry:
            state = entry.get("state", "unknown")
            supported = state in {"supported", "conditional"}
            evidence = entry.get("evidence", [])
            source = evidence[0].get("source", "inferred") if evidence else "inferred"
        if not supported and anthropic_key in raw_keys:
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


class AnthropicProviderContract(ProviderAdapterContract):
    provider_key = "anthropic"
    provider_name = "Anthropic"

    def __init__(self, capabilities: list[str] | None = None) -> None:
        states = build_capability_states("anthropic", {"capabilities": capabilities or []})
        self._capabilities = _internal_capabilities_from_states(states, capabilities)
        self._thinking_models = {
            k for k, v in self._capabilities.items()
            if k in THINKING_CAPABILITIES and v.supported
        }
        self._tool_models = {
            k for k, v in self._capabilities.items()
            if k in TOOL_CAPABILITIES and v.supported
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
        """Translate client thinking options into Anthropic thinking config.

        Anthropic uses ``thinking`` with ``type: "enabled"`` and
        ``budget_tokens``. Only applies when the model advertises thinking.
        """

        options = options or {}
        caps = set(capabilities or [])
        if "text.reasoning" not in caps and "thinking" not in caps:
            return {}

        thinking: dict[str, Any] = {}
        effort = options.get("thinking_level") or options.get("reasoning_effort")
        if isinstance(effort, str) and effort.strip():
            level = effort.strip().upper()
            budget_map = {"LOW": 1024, "MEDIUM": 4096, "HIGH": 8192, "MAX": 32000}
            thinking["budget_tokens"] = budget_map.get(level, 4096)
        budget = options.get("thinking_budget_tokens")
        if isinstance(budget, (int, float)) and budget > 0:
            thinking["budget_tokens"] = int(budget)
        if thinking:
            return {"thinking": {"type": "enabled", **thinking}}
        return {}

    def extract_thinking_from_response(
        self, raw_response: dict[str, Any]
    ) -> dict[str, Any]:
        """Extract thinking data from an Anthropic response."""

        reasoning_text = ""
        thinking_tokens = 0
        thought_signatures: list[tuple[str, str]] = []
        continuation_token = None

        content = raw_response.get("content") if isinstance(raw_response, dict) else None
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "thinking" and isinstance(block.get("thinking"), str):
                    reasoning_text += block["thinking"]
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    pass  # visible text, not thinking
        usage = raw_response.get("usage") if isinstance(raw_response, dict) else None
        if isinstance(usage, dict):
            thinking_tokens = usage.get("output_tokens") or 0

        return {
            "reasoning_text": reasoning_text,
            "thinking_tokens": thinking_tokens,
            "thought_signatures": thought_signatures,
            "continuation_token": continuation_token,
        }

    def extract_usage_from_response(
        self, raw_response: dict[str, Any]
    ) -> dict[str, int | None]:
        usage = raw_response.get("usage") if isinstance(raw_response, dict) else None
        if not isinstance(usage, dict):
            return {"prompt_tokens": None, "completion_tokens": None, "reasoning_tokens": None, "total_tokens": None}
        return {
            "prompt_tokens": usage.get("input_tokens"),
            "completion_tokens": usage.get("output_tokens"),
            "reasoning_tokens": None,
            "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
        }

    def classify_provider_error(
        self, status_code: int, message: str, code: str | None = None
    ) -> dict[str, Any]:
        message = message or ""
        if status_code in (401, 403):
            return {
                "category": "invalid", "scope": "key", "retryable": False,
                "rotate": True, "pause_seconds": None, "reset_at": None,
                "detail": "Anthropic rejected this API key.",
            }
        if status_code == 429:
            return {
                "category": "rpm", "scope": "key", "retryable": True,
                "rotate": True, "pause_seconds": 60, "reset_at": None,
                "detail": "Anthropic rate limit reached.",
            }
        if status_code in (503, 529):
            return {
                "category": "overload", "scope": "key", "retryable": True,
                "rotate": False, "pause_seconds": None, "reset_at": None,
                "detail": "Anthropic provider temporarily overloaded.",
            }
        if status_code and status_code >= 500:
            return {
                "category": "server", "scope": "key", "retryable": True,
                "rotate": False, "pause_seconds": None, "reset_at": None,
                "detail": "Anthropic provider returned a server error.",
            }
        if status_code in (400, 404, 413, 422):
            return {
                "category": "permanent", "scope": "key", "retryable": False,
                "rotate": False, "pause_seconds": None, "reset_at": None,
                "detail": "Anthropic rejected the request as invalid.",
            }
        return {
            "category": "unknown", "scope": "key", "retryable": False,
            "rotate": False, "pause_seconds": None, "reset_at": None,
            "detail": f"Anthropic error {status_code}: {message}",
        }


_anthropic_contracts: dict[str, AnthropicProviderContract] = {}


def get_anthropic_contract(
    model_id: str, capabilities: list[str] | None = None
) -> AnthropicProviderContract:
    key = model_id
    if key not in _anthropic_contracts:
        _anthropic_contracts[key] = AnthropicProviderContract(capabilities)
    return _anthropic_contracts[key]
