"""Infer provider configuration from a base URL or provider name.

Encoded from ``docs/ai_provider_research.md`` §4 (the host → configuration
table, verified against each provider's official API reference). The custom
provider form uses this to auto-fill the protocol adapter, auth header/scheme,
model-list path, operations and streaming default, so the administrator is not
asked for technical details the system can work out itself. Unknown hosts fall
back to OpenAI-compatible defaults and are flagged for confirmation rather than
guessed at.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from app.ai.registry import PROVIDERS


def _hostname(value: str) -> str:
    """Lowercase hostname (port dropped) of a URL, or "" when unparseable."""

    try:
        parsed = urlparse(str(value or "").strip())
    except ValueError:
        return ""
    return (parsed.hostname or "").lower()


def _from_registry(provider_key: str) -> dict[str, Any] | None:
    spec = PROVIDERS.get(str(provider_key or "").strip().lower())
    if spec is None:
        return None
    return {
        "adapter": spec.adapter,
        "auth_header": spec.auth_header,
        "auth_scheme": spec.auth_scheme,
        "extra_headers": dict(spec.extra_headers),
        "models_path": spec.models_path,
        "operations": list(spec.operations),
        "streaming": spec.streaming,
        "max_tokens_field": spec.max_tokens_field,
        "known": True,
        "source": f"registry:{spec.key}",
        "message": "",
    }


# Hostname → configuration. Mirrors the research table; adapters/auth/paths are
# the values each provider actually uses (see docs/ai_provider_research.md §4.2).
_HOST_DEFAULTS: dict[str, dict[str, Any]] = {
    "openrouter.ai": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "embed", "tool_call"],
        "streaming": True,
        "max_tokens_field": "",
    },
    "api.openai.com": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "embed", "image", "speech", "transcribe", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_completion_tokens",
    },
    "generativelanguage.googleapis.com": {
        "adapter": "gemini",
        "auth_header": "x-goog-api-key",
        "auth_scheme": "",
        "models_path": "/models",
        "operations": ["chat", "complete", "embed", "tool_call"],
        "streaming": True,
        "max_tokens_field": "",
    },
    "api.anthropic.com": {
        "adapter": "anthropic",
        "auth_header": "x-api-key",
        "auth_scheme": "",
        "extra_headers": {"anthropic-version": "2023-06-01"},
        "models_path": "/models",
        "operations": ["chat", "complete", "vision", "tool_call"],
        "streaming": True,
        "max_tokens_field": "",
    },
    "api.groq.com": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "transcribe", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_completion_tokens",
    },
    "api.deepseek.com": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_tokens",
    },
    "api.mistral.ai": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "embed", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_tokens",
    },
    "api.x.ai": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_tokens",
    },
    "api.grok.com": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_tokens",
    },
    "api.together.ai": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "embed", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_tokens",
    },
    "api.together.xyz": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "embed", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_tokens",
    },
    "api.fireworks.ai": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "tool_call"],
        "streaming": True,
        "max_tokens_field": "max_tokens",
    },
    "ollama.com": {
        "adapter": "openai_compatible",
        "auth_header": "Authorization",
        "auth_scheme": "Bearer",
        "models_path": "/models",
        "operations": ["chat", "complete", "tool_call"],
        "streaming": True,
        "max_tokens_field": "",
    },
}

_GENERIC_DEFAULTS: dict[str, Any] = {
    "adapter": "openai_compatible",
    "auth_header": "Authorization",
    "auth_scheme": "Bearer",
    "models_path": "/models",
    "operations": ["chat", "complete", "tool_call"],
    "streaming": True,
    "max_tokens_field": "",
}


def infer_provider_config(base_url: str, provider_name: str = "") -> dict[str, Any]:
    """Return the configuration to pre-fill for a provider.

    Resolution order: an exact registry provider name, then a well-known
    hostname, then generic OpenAI-compatible defaults (flagged ``known=False``
    so the UI asks the administrator to confirm instead of silently guessing).
    Azure OpenAI is deliberately *not* auto-configured — it is deployment-scoped
    and uses an ``api-key`` header, so it is flagged for manual setup.
    """

    by_name = _from_registry(provider_name)
    if by_name is not None:
        return by_name

    host = _hostname(base_url)
    if host.startswith("api.") is False and host.endswith(".openai.azure.com"):
        return {
            **_GENERIC_DEFAULTS,
            "auth_header": "api-key",
            "auth_scheme": "",
            "known": False,
            "source": "azure",
            "message": "Azure OpenAI is deployment-scoped; confirm the path and API version.",
        }
    if host in _HOST_DEFAULTS:
        return {
            **_HOST_DEFAULTS[host],
            "extra_headers": dict(_HOST_DEFAULTS[host].get("extra_headers", {})),
            "known": True,
            "source": f"host:{host}",
            "message": "",
        }
    # localhost / LAN servers (Ollama, vLLM, LM Studio) and unknown hosts.
    local = host in {"localhost", "127.0.0.1", "0.0.0.0"} or host.endswith(".local")
    return {
        **_GENERIC_DEFAULTS,
        "extra_headers": {},
        "known": False,
        "source": "localhost" if local else "unknown",
        "message": (
            "Local server detected — OpenAI-compatible defaults applied; "
            "adjust below if this endpoint differs."
            if local
            else "This host is not recognized; defaults are OpenAI-compatible. "
            "Review the connection settings below."
        ),
    }