"""Static, auditable registry of supported AI providers.

The registry describes *endpoints and protocol families*, not model names.
Model identities and capabilities come from live provider discovery, provider
metadata and administrator overrides (see ``capabilities.py``). Keeping this
data explicit is what makes provider isolation testable: a provider instance
can only ever resolve credentials and endpoints for its own registry entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ProviderSpec:
    key: str
    name: str
    adapter: str
    base_url: str
    models_path: str
    operations: tuple[str, ...]
    default_capabilities: tuple[str, ...]
    auth_header: str = "Authorization"
    auth_scheme: str = "Bearer"
    extra_headers: dict[str, str] = field(default_factory=dict)
    streaming: bool = True
    notes: str = ""
    # Body field this provider's chat endpoint expects for the output-token
    # cap ("max_tokens" vs "max_completion_tokens"); "" = adapter translates
    # natively (gemini/anthropic) or unknown/custom (pass client field as-is).
    max_tokens_field: str = ""


PROVIDERS: dict[str, ProviderSpec] = {
    "openrouter": ProviderSpec(
        key="openrouter",
        name="OpenRouter",
        adapter="openai_compatible",
        base_url="https://openrouter.ai/api/v1",
        models_path="/models",
        operations=("chat", "complete", "embed", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        # No max_tokens normalization: OpenRouter accepts both spellings,
        # so client fields pass through verbatim.
        notes="Model capabilities are read from OpenRouter's rich /models metadata.",
    ),
    "openai": ProviderSpec(
        key="openai",
        name="OpenAI",
        adapter="openai_compatible",
        base_url="https://api.openai.com/v1",
        models_path="/models",
        operations=("chat", "complete", "embed", "image", "speech", "transcribe", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        notes="Images, speech and transcription use the native OpenAI endpoints.",
        max_tokens_field="max_completion_tokens",
    ),
    "gemini": ProviderSpec(
        key="gemini",
        name="Google Gemini",
        adapter="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        models_path="/models",
        operations=("chat", "complete", "embed", "vision", "audio_understanding", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        auth_header="x-goog-api-key",
        auth_scheme="",
        notes="The API key is sent with x-goog-api-key; model discovery uses /models.",
    ),
    "groq": ProviderSpec(
        key="groq",
        name="Groq",
        adapter="openai_compatible",
        base_url="https://api.groq.com/openai/v1",
        models_path="/models",
        operations=("chat", "complete", "transcribe", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        notes="Fast OpenAI-compatible inference with a native transcription endpoint.",
        max_tokens_field="max_completion_tokens",
    ),
    "anthropic": ProviderSpec(
        key="anthropic",
        name="Anthropic",
        adapter="anthropic",
        base_url="https://api.anthropic.com/v1",
        models_path="/models",
        operations=("chat", "complete", "vision", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        extra_headers={"anthropic-version": "2023-06-01"},
        notes="Uses /v1/messages and the anthropic-version header.",
    ),
    "deepseek": ProviderSpec(
        key="deepseek",
        name="DeepSeek",
        adapter="openai_compatible",
        base_url="https://api.deepseek.com",
        models_path="/models",
        operations=("chat", "complete", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        max_tokens_field="max_tokens",
    ),
    "xai": ProviderSpec(
        key="xai",
        name="xAI Grok",
        adapter="openai_compatible",
        base_url="https://api.x.ai/v1",
        models_path="/models",
        operations=("chat", "complete", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        max_tokens_field="max_tokens",
    ),
    "mistral": ProviderSpec(
        key="mistral",
        name="Mistral AI",
        adapter="openai_compatible",
        base_url="https://api.mistral.ai/v1",
        models_path="/models",
        operations=("chat", "complete", "embed", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        notes="OpenAI-compatible; model entries carry capabilities and type fields.",
        max_tokens_field="max_tokens",
    ),
    "together": ProviderSpec(
        key="together",
        name="Together AI",
        adapter="openai_compatible",
        base_url="https://api.together.xyz/v1",
        models_path="/models",
        operations=("chat", "complete", "embed", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        notes="OpenAI-compatible inference and embedding endpoints.",
        max_tokens_field="max_tokens",
    ),
    "fireworks": ProviderSpec(
        key="fireworks",
        name="Fireworks AI",
        adapter="openai_compatible",
        base_url="https://api.fireworks.ai/inference/v1",
        models_path="/models",
        operations=("chat", "complete", "embed", "tool_call"),
        default_capabilities=("text.chat", "text.completion", "text.generation"),
        notes="OpenAI-compatible; serverless and on-demand deployments.",
        max_tokens_field="max_tokens",
    ),
}


def get_provider(key: str) -> ProviderSpec | None:
    return PROVIDERS.get(str(key or "").strip().lower())


def require_provider(key: str) -> ProviderSpec:
    spec = get_provider(key)
    if spec is None:
        raise KeyError(f"Unknown AI provider: {key}")
    return spec


def provider_options() -> list[dict[str, str]]:
    return [
        {
            "key": spec.key,
            "name": spec.name,
            "adapter": spec.adapter,
            "operations": ", ".join(spec.operations),
        }
        for spec in PROVIDERS.values()
    ]


def normalized_provider_key(value: str | None) -> str:
    return str(value or "").strip().lower()
