"""Provider capability registry.

The orchestration core uses this registry to look up provider contracts
without knowing which provider is serving. Contracts are capability-driven:
a feature is only advertised when the adapter can actually handle it.
"""

from __future__ import annotations

from typing import Any

from app.ai.anthropic_contract import AnthropicProviderContract, get_anthropic_contract
from app.ai.gemini_contract import GeminiProviderContract, get_gemini_contract
from app.ai.provider_contract import (
    ProviderAdapterContract,
    ProviderCapability,
)


class ProviderCapabilityRegistry:
    """Registry of provider contracts keyed by provider key."""

    def __init__(self) -> None:
        self._contracts: dict[str, ProviderAdapterContract] = {}
        self._model_capabilities: dict[str, dict[str, list[str]]] = {}

    def register_contract(self, provider_key: str, contract: ProviderAdapterContract) -> None:
        self._contracts[provider_key] = contract

    def get_contract(self, provider_key: str) -> ProviderAdapterContract | None:
        return self._contracts.get(provider_key)

    def set_model_capabilities(
        self, provider_key: str, model_id: str, capabilities: list[str]
    ) -> None:
        """Cache the effective capabilities for a specific model."""

        if provider_key not in self._model_capabilities:
            self._model_capabilities[provider_key] = {}
        self._model_capabilities[provider_key][model_id] = list(capabilities)

    def get_model_capabilities(
        self, provider_key: str, model_id: str
    ) -> list[str]:
        return self._model_capabilities.get(provider_key, {}).get(model_id, [])

    def get_contract_for_model(
        self, provider_key: str, model_id: str
    ) -> ProviderAdapterContract | None:
        """Get a contract for a specific model, creating one if needed.

        Contracts are cached per model_id to avoid re-classification.
        """

        contract = self.get_contract(provider_key)
        if contract is None:
            return None
        capabilities = self.get_model_capabilities(provider_key, model_id)

        # Create a model-specific contract instance.
        if provider_key == "gemini":
            from app.ai.gemini_contract import GeminiProviderContract
            return GeminiProviderContract(capabilities)
        if provider_key == "anthropic":
            from app.ai.anthropic_contract import AnthropicProviderContract
            return AnthropicProviderContract(capabilities)
        return contract

    def supports_capability(
        self, provider_key: str, model_id: str, capability_key: str
    ) -> bool:
        """Check if a provider+model supports a capability at runtime."""

        contract = self.get_contract_for_model(provider_key, model_id)
        if contract is None:
            return False
        return contract.supports(capability_key)

    def supported_capabilities(
        self, provider_key: str, model_id: str
    ) -> list[str]:
        """Return all capabilities supported by a provider+model."""

        contract = self.get_contract_for_model(provider_key, model_id)
        if contract is None:
            return []
        return contract.supported_capabilities()

    def normalize_thinking_config(
        self, provider_key: str, model_id: str,
        options: dict[str, Any], capabilities: list[str]
    ) -> dict[str, Any]:
        """Normalize client thinking options into provider-native format."""

        contract = self.get_contract_for_model(provider_key, model_id)
        if contract is None:
            return {}
        return contract.normalize_thinking_config(options, capabilities)

    def extract_thinking_from_response(
        self, provider_key: str, raw_response: dict[str, Any]
    ) -> dict[str, Any]:
        """Extract thinking data from a raw provider response."""

        contract = self.get_contract(provider_key)
        if contract is None:
            return {
                "reasoning_text": "",
                "thinking_tokens": 0,
                "thought_signatures": [],
                "continuation_token": None,
            }
        return contract.extract_thinking_from_response(raw_response)

    def extract_usage_from_response(
        self, provider_key: str, raw_response: dict[str, Any]
    ) -> dict[str, int | None]:
        """Extract token usage from a raw provider response."""

        contract = self.get_contract(provider_key)
        if contract is None:
            return {
                "prompt_tokens": None, "completion_tokens": None,
                "reasoning_tokens": None, "total_tokens": None,
            }
        return contract.extract_usage_from_response(raw_response)

    def classify_provider_error(
        self, provider_key: str, status_code: int,
        message: str, code: str | None = None
    ) -> dict[str, Any]:
        """Classify a provider error for routing decisions."""

        contract = self.get_contract(provider_key)
        if contract is None:
            return {
                "category": "unknown", "scope": "key", "retryable": False,
                "rotate": False, "pause_seconds": None, "reset_at": None,
                "detail": message or "Unknown provider error.",
            }
        return contract.classify_provider_error(status_code, message, code)

    def capability_matrix(self) -> dict[str, dict[str, Any]]:
        """Return a capability matrix for all registered providers.

        Used by the dashboard for observability.
        """

        matrix: dict[str, dict[str, Any]] = {}
        for provider_key, contract in self._contracts.items():
            matrix[provider_key] = {
                "provider_name": contract.provider_name,
                "supported_capabilities": contract.supported_capabilities(),
                "capabilities": {
                    key: {
                        "label": capability.label,
                        "supported": capability.supported,
                        "runtime_verified": capability.runtime_verified,
                        "source": capability.source,
                    }
                    for key, capability in (
                        contract.__dict__.get("_capabilities", {}).items()
                        if hasattr(contract, "_capabilities") else {}
                    )
                },
            }
        return matrix


# Global registry instance.
registry = ProviderCapabilityRegistry()

# Register built-in providers.
registry.register_contract("gemini", GeminiProviderContract([]))
registry.register_contract("anthropic", AnthropicProviderContract([]))

__all__ = [
    "ProviderCapabilityRegistry",
    "ProviderAdapterContract",
    "ProviderCapability",
    "registry",
    "get_gemini_contract",
    "get_anthropic_contract",
]
