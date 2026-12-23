"""Official provider-documentation specifications, merged with live discovery.

A provider's ``/models`` response is always authoritative and is never rewritten
(``AIModel.metadata_json`` stays verbatim). Many providers — Google Gemini in
particular — omit modalities, unsupported capabilities, reasoning effort levels,
pricing tiers, consumption options and guardrails from their ``/models``
payloads while publishing them in their official documentation. This module
carries those verified, source-URL-tagged facts as *data* keyed by
``(provider_key, provider_model_id)`` and merges them only into fields the API
left empty, with two guarantees:

* Provider API declarations win every conflict with documentation.
* Nothing is inferred from a model's name and unverified claims are never added.

Sources verified on 2026-12-23:
* https://ai.google.dev/gemini-api/docs/thinking
* https://ai.google.dev/gemini-api/docs/pricing
* https://ai.google.dev/gemini-api/docs/models/gemini-helium
* https://ai.google.dev/gemini-api/docs/models/gemini-4-hydrogen
* https://ai.google.dev/gemini-api/docs/models/gemini-4-neon
* https://ai.google.dev/gemini-api/docs/models/gemini-4-carbon
* https://docs.cloud.google.com/gemini/platform/models/guides/gemini-helium
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from app.ai.registry import normalized_provider_key

DOC_THINKING = "https://ai.google.dev/gemini-api/docs/thinking"
DOC_PRICING = "https://ai.google.dev/gemini-api/docs/pricing"
DOC_TOKENS = "https://ai.google.dev/gemini-api/docs/tokens"
DOC_LONG_DECODE = "https://ai.google.dev/gemini-api/docs/long-decode"
DOC_CLOUD_HELIUM = "https://docs.cloud.google.com/gemini/platform/models/guides/gemini-helium"
DOC_HELIUM_WHATSNEW = "https://aistudio.google.com/docs/whats-new-gemini-helium"
DOC_CLOUD_THINKING = "https://docs.cloud.google.com/gemini/platform/models/capabilities/thinking"

# ── Verified official thinking-level table (ai.google.dev/docs/thinking) ────
# model_id -> (default thinking, supported levels in lowercase)
GEMINI_THINKING_LEVELS: dict[str, tuple[str, tuple[str, ...]]] = {
    "gemini-4-carbon": ("medium", ("low", "medium", "high")),
    "gemini-4-neon": ("high", ("low", "medium", "high", "xhigh")),
    "gemini-helium": ("high", ("minimal", "low", "medium", "high", "xhigh")),
    "gemini-4-hydrogen": ("high", ("low", "medium", "high", "xhigh")),
    "gemini-3.8-flash": ("medium", ("low", "medium", "high")),
    "gemini-3.6-flash": ("medium", ("minimal", "low", "medium", "high")),
    "gemini-3.5-flash-lite": ("minimal", ("minimal", "low", "medium", "high")),
    "gemini-3.1-pro-preview": ("high", ("low", "medium", "high")),
    "gemini-3.1-flash-lite": ("minimal", ("minimal", "low", "medium", "high")),
    "gemini-nano-banana-3": ("medium", ("minimal", "medium", "high")),
    "gemini-nano-banana-2.1": ("medium", ("minimal", "medium", "high")),
    "gemini-3.1-flash-lite-image": ("minimal", ("minimal", "high")),
    "gemini-3-flash-preview": ("high", ("minimal", "low", "medium", "high")),
    "gemini-3-pro-preview": ("high", ("low", "high")),
    "gemini-2.5-flash-lite": ("off", ("low", "medium", "high")),
    "gemini-robotics-er-2-preview": ("high", ("minimal", "low", "medium", "high")),
}

LEVEL_DETAILS: dict[str, str] = {
    "minimal": "Near-off thinking, lowest latency (not supported on other Gemini 4 models or gemini-3.8-flash).",
    "low": "Few tokens, low latency; cost- and latency-sensitive workloads, fast chat and high-throughput processing.",
    "medium": "Lower token use, faster responses; interactive coding, live UI prototyping and responsive tool calls.",
    "high": "Balanced intelligence and speed; recommended default for complex coding, agents and multimodal work.",
    "xhigh": "Most tokens, deepest reasoning; hard multi-step coding and agentic problems (Gemini 4 Neon/Helium/Hydrogen).",
}

# ── Verified official pricing (ai.google.dev/docs/pricing, USD / 1M tokens) ─
# Each tier: {"input": ..., "output": ..., "cache": ...}. Output includes
# thinking tokens. Values are the published paid-tier rates.
GEMINI_PRICING: dict[str, dict[str, dict[str, float | None]]] = {
    "gemini-4-carbon": {
        "standard": {"input": 4.00, "output": 20.00, "cache": 0.20},
        "batch": {"input": 2.00, "output": 10.00, "cache": 0.10},
        "flex": {"input": 2.00, "output": 10.00, "cache": 0.10},
        "priority": {"input": 7.20, "output": 36.00, "cache": 0.36},
    },
    "gemini-4-neon": {
        "standard": {"input": 3.00, "output": 15.00, "cache": 0.15},
        "batch": {"input": 1.50, "output": 7.50, "cache": 0.075},
        "flex": {"input": 1.50, "output": 7.50, "cache": 0.075},
        "priority": {"input": 5.40, "output": 27.00, "cache": 0.27},
    },
    "gemini-helium": {
        "standard": {"input": 1.50, "output": 7.50, "cache": 0.075},
        "batch": {"input": 0.75, "output": 3.75, "cache": 0.0375},
        "flex": {"input": 0.75, "output": 3.75, "cache": 0.0375},
        "priority": {"input": 2.70, "output": 13.50, "cache": 0.135},
    },
    "gemini-4-hydrogen": {
        "standard": {"input": 1.50, "output": 7.50, "cache": 0.075},
        "batch": {"input": 0.75, "output": 3.75, "cache": 0.0375},
        "flex": {"input": 0.75, "output": 3.75, "cache": 0.0375},
        "priority": {"input": 2.70, "output": 13.50, "cache": 0.135},
    },
}

PRICING_NOTES: tuple[str, ...] = (
    "Output price includes thinking tokens; every processed token is billed.",
    "gemini-3.8-flash and gemini-3.6-flash standard rates are $0.75 in / $3.75 out through December 31, 2026, then $1.50 in / $7.50 out starting January 1, 2027.",
    "Grounding with Google Search and Google Maps: 5,000 free requests/month shared across Gemini 3 and newer models, then $14 per 1,000 requests (Search subject to a 1,500 RPD cap on the Developer API).",
    "Starting January 12, 2027, cache writes on Gemini 4 models cost 1.25x the service tier's base input rate, with a default 5-minute TTL for the 95% read discount.",
)

# ── Verified Gemini 4 model-page capability table ──────────────────────────
# Transcribed verbatim from the official model pages; state values use the
# four-state capability vocabulary and always carry provider_docs evidence.
_GEMINI4_SUPPORTED_CAPS: tuple[tuple[str, str], ...] = (
    ("text.chat", "Text input and output (generateContent / Interactions API)."),
    ("text.completion", "Text prompt completion."),
    ("text.generation", "Open-ended text generation."),
    ("text.reasoning", "Thinking — supported with configurable thinking levels."),
    ("language.adaptive_thinking", "Dynamic thinking by default; effort adjusts to request complexity."),
    ("language.structured_output", "Structured outputs (JSON Schema / Pydantic response_schema)."),
    ("vision.understanding", "Image input."),
    ("vision.analysis", "Image input."),
    ("vision.vqa", "Image input."),
    ("video.understanding", "Agentic video understanding."),
    ("audio.understanding", "Audio input."),
    ("audio.speech_understanding", "Audio input."),
    ("documents.pdf_understanding", "Documents: PDF, Microsoft Office (.docx/.doc/.dotx/.pptx/.ppt/.xlsx/.xls), OpenDocument (.odt/.odp/.ods)."),
    ("documents.extraction", "Document processing (PDF, Office, OpenDocument)."),
    ("documents.qa", "Document processing (PDF, Office, OpenDocument)."),
    ("tool_calling.function", "Function calling (official model card)."),
    ("agent.code_execution", "Code execution (sandboxed Python on Gemini platform)."),
    ("agent.computer_use", "Computer use (browser and UI automation in isolated sandboxes)."),
    ("agent.file_search", "File search."),
    ("agent.web_search", "Grounding with Google Search and Grounding with Google Maps."),
)

_GEMINI4_UNSUPPORTED_CAPS: tuple[tuple[str, str], ...] = (
    ("audio.generation", "Audio generation — not-supported on the official model card."),
    ("audio.tts", "Audio generation — not-supported on the official model card."),
    ("image.generation", "Image generation — not-supported on the official model card."),
    ("audio.realtime", "Live API — not-supported on the official model card."),
)

_GEMINI4_FEATURES: tuple[tuple[str, str, str], ...] = (
    ("Agentic video understanding", "supported", "Defaults to auto on gemini-helium; static on gemini-4-hydrogen / neon / carbon."),
    ("Audio generation", "not-supported", "Official model card."),
    ("Code execution", "supported", "Official model card."),
    ("Computer use", "supported", "Official model card."),
    ("Context caching", "implicit only", "Supported (Implicit only; 4,096-token minimum, 95% read discount). Explicit caching is not supported."),
    ("File search", "supported", "Official model card."),
    ("Function calling", "supported", "Official model card."),
    ("Grounding with Google Maps", "supported", "Official model card."),
    ("Grounding with Google Search", "supported", "Official model card."),
    ("Image generation", "not-supported", "Official model card."),
    ("Live API", "not-supported", "Official model card."),
    ("Structured outputs", "supported", "Official model card."),
    ("Thinking", "supported", "Configurable thinking levels via thinkingConfig.thinkingLevel / thinking_level."),
    ("Tool retrieval", "supported (Preview)", "Official model card."),
    ("URL context", "supported", "Official model card."),
)

_GEMINI4_CONSUMPTION: tuple[str, ...] = (
    "Batch API",
    "Flex inference",
    "Priority inference",
    "Standard PayGo",
)

_GEMINI4_GUARDRAILS: tuple[str, ...] = (
    "thinking_budget / thinkingConfig.thinkingBudget is deprecated; use thinkingConfig.thinkingLevel (GenerateContent) or thinking_level (Interactions API) instead.",
    "Remove sampling parameters: the server ignores in-range custom temperature and top_p values (out-of-range returns HTTP 400), and top_k is unsupported in the Interactions API (HTTP 400). Constrain JSON responses with structured outputs (response_schema).",
    "Explicit context caching (cached_content / cachedContents / caches.create) is unsupported; implicit caching runs automatically on prompts of at least 4,096 tokens with a 95% discount on cache hits.",
    "Declare tools natively with function calling or structured output schemas instead of prompting raw-text JSON tool calls with zero declared tools.",
    "Preserve conversation state and thought steps across turns: use previous_interaction_id in stateful mode, or resend thought, processing_call and processing_result steps unchanged in stateless mode.",
    "Use background execution (background=True) with max_output_tokens above 65,536 for responses longer than 64K tokens, or client-side continuation in the latest SDKs.",
)

_GEMINI4_MODEL_PAGES: dict[str, str] = {
    "gemini-helium": "https://ai.google.dev/gemini-api/docs/models/gemini-helium",
    "gemini-4-hydrogen": "https://ai.google.dev/gemini-api/docs/models/gemini-4-hydrogen",
    "gemini-4-neon": "https://ai.google.dev/gemini-api/docs/models/gemini-4-neon",
    "gemini-4-carbon": "https://ai.google.dev/gemini-api/docs/models/gemini-4-carbon",
}

_GEMINI4_LIFECYCLE: dict[str, dict[str, str]] = {
    "gemini-helium": {
        "stable": "gemini-helium",
        "latest_update": "December 2026",
        "model_card": "https://deepmind.google/models/model-cards/gemini-helium/",
    },
    "gemini-4-hydrogen": {
        "stable": "gemini-4-hydrogen",
        "latest_update": "November 2026",
        "model_card": "https://deepmind.google/models/model-cards/gemini-4-hydrogen/",
    },
    "gemini-4-neon": {
        "stable": "gemini-4-neon",
        "latest_update": "November 2026",
        "model_card": "https://deepmind.google/models/model-cards/gemini-4-neon/",
    },
    "gemini-4-carbon": {
        "stable": "gemini-4-carbon",
        "latest_update": "November 2026",
        "model_card": "https://deepmind.google/models/model-cards/gemini-4-carbon/",
    },
}


def _reasoning_spec(model_id: str, sources: list[str]) -> dict[str, Any]:
    default, levels = GEMINI_THINKING_LEVELS[model_id]
    uppercase = [level.upper() for level in levels]
    return {
        "supported": True,
        "mode": "effort",
        "efforts": list(levels),
        "default_effort": default,
        "adaptive": True,
        "source": "provider_docs",
        "param_names": {
            "effort": "generationConfig.thinkingConfig.thinkingLevel",
            "interactions": "generation_config.thinking_level",
            "summaries": "generationConfig.thinkingConfig.includeThoughts",
        },
        "native": {
            "generateContent": "generationConfig.thinkingConfig.thinkingLevel",
            "interactions": "generation_config.thinking_level",
            "enum": uppercase,
            "default_enum": default.upper() if default != "off" else "",
            "deprecated": "thinkingConfig.thinkingBudget",
        },
        "levels": [
            {"name": level, "enum": level.upper(), "description": LEVEL_DETAILS.get(level, "")}
            for level in levels
        ],
        "sources": sources,
    }


def _effort_variants(model_id: str) -> list[dict[str, Any]]:
    _, levels = GEMINI_THINKING_LEVELS[model_id]
    variants: list[dict[str, Any]] = []
    for level in levels:
        enum = level.upper()
        variants.append(
            {
                "id": level,
                "label": f"Thinking: {level}",
                "kind": "reasoning",
                "params": {
                    "generationConfig": {"thinkingConfig": {"thinkingLevel": enum}},
                    "thinking_level": enum,
                },
            }
        )
    return variants


def _documented_parameters(levels: tuple[str, ...], default: str) -> list[dict[str, Any]]:
    uppercase = [level.upper() for level in levels]
    return [
        {
            "name": "generationConfig.thinkingConfig.thinkingLevel",
            "source": "provider_docs",
            "allowed": uppercase,
            "default": default.upper() if default != "off" else None,
            "description": "GenerateContent / Interactions API thinking effort (request-level configuration, not a separate model ID or key).",
        },
        {
            "name": "generation_config.thinking_level",
            "source": "provider_docs",
            "allowed": list(levels),
            "default": default if default != "off" else None,
            "description": "Interactions API snake_case form of thinking effort.",
        },
        {
            "name": "thinkingConfig.includeThoughts",
            "source": "provider_docs",
            "type": "boolean",
            "description": "Return concise thought summaries alongside the response.",
        },
        {
            "name": "thinking_summaries",
            "source": "provider_docs",
            "allowed": ["auto", "none"],
            "description": "Interactions API thought-summary setting.",
        },
        {
            "name": "maxOutputTokens",
            "source": "provider_docs",
            "default": 65536,
            "maximum": 1048576,
            "description": "Default synchronous cap 65,536; >65,536 enables long decode up to 1,048,576 with google-genai >= 2.34.0 and SDK continuation or asynchronous background=True.",
        },
        {
            "name": "response_schema",
            "source": "provider_docs",
            "description": "JSON Schema / Pydantic structured output control (use instead of raw JSON prompting).",
        },
        {
            "name": "media_processing",
            "source": "provider_docs",
            "allowed": ["AUTO", "STATIC", "AGENTIC"],
            "default": "AUTO" if default == "high" else "STATIC",
            "description": "Per-video-part processing mode; defaults to AUTO only on gemini-helium (STATIC on other Gemini 4 models).",
        },
        {
            "name": "cached_content",
            "source": "provider_docs",
            "declared": False,
            "description": "Explicit context caching is not supported; implicit caching is automatic from 4,096 tokens.",
        },
        {
            "name": "frequency_penalty",
            "source": "provider_docs",
            "declared": False,
            "description": "Not declared by the provider; remove from requests to Gemini 4 models.",
        },
        {
            "name": "presence_penalty",
            "source": "provider_docs",
            "declared": False,
            "description": "Not declared by the provider; remove from requests to Gemini 4 models.",
        },
    ]


def _documented_endpoints() -> list[dict[str, Any]]:
    return [
        {
            "type": "generation_method",
            "method": "POST",
            "path": "streamGenerateContent",
            "streaming": True,
            "source": "provider_docs",
        },
        {
            "type": "interactions",
            "method": "POST",
            "path": "/v1beta/interactions",
            "streaming": True,
            "source": "provider_docs",
        },
    ]


def _gemini4_spec(model_id: str) -> dict[str, Any]:
    """Build the fully verified official-documentation spec for one Gemini 4 model."""

    page = _GEMINI4_MODEL_PAGES[model_id]
    sources = [
        page,
        DOC_THINKING,
        DOC_PRICING,
        DOC_TOKENS,
        DOC_LONG_DECODE,
        _GEMINI4_LIFECYCLE[model_id]["model_card"],
    ]
    if model_id == "gemini-helium":
        sources.append(DOC_HELIUM_WHATSNEW)
        sources.append(DOC_CLOUD_HELIUM)
        sources.append(DOC_CLOUD_THINKING)
    default_effort, levels = GEMINI_THINKING_LEVELS[model_id]
    states: dict[str, dict[str, Any]] = {}
    for key, note in _GEMINI4_SUPPORTED_CAPS:
        states[key] = {"state": "supported", "notes": note, "source_url": page}
    for key, note in _GEMINI4_UNSUPPORTED_CAPS:
        states[key] = {"state": "unsupported", "notes": note, "source_url": page}
    if model_id == "gemini-helium":
        states["video.understanding"]["notes"] = (
            "Agentic video understanding; defaults to auto (short videos STATIC, long videos AGENTIC) on gemini-helium."
        )
    else:
        states["video.understanding"]["notes"] = (
            "Agentic video understanding; defaults to static (opt-in agentic) on this model."
        )

    return {
        "source_urls": sources,
        "primary_source": page,
        "lifecycle": {
            **_GEMINI4_LIFECYCLE[model_id],
            "launch_stage": "General Availability (GA)",
        },
        "reasoning": _reasoning_spec(model_id, [DOC_THINKING, page]),
        "context_window": 1048576,
        "max_output_tokens": 65536,
        "output_limits": {
            "unified_context_window": 1048576,
            "default_synchronous_output": 65536,
            "long_decode_maximum_output": 1048576,
            "description": (
                "Input, thinking and output tokens share a unified 1,048,576-token window. "
                "A single foreground hop generates up to 65,536 tokens by default "
                "across streaming and non-streaming calls. Set max_output_tokens > 65,536 "
                "for long decode up to 1,048,576 tokens with automatic SDK continuation "
                "(google-genai >= 2.34.0) or background=True / client-side continuation; "
                "effective output is clamped to the remaining space in the context window."
            ),
        },
        "input_modalities": ["audio", "file", "image", "text", "video"],
        "output_modalities": ["text"],
        "modality_details": {
            "inputs": "Text, Image, Video, Audio, and Documents (PDF, Microsoft Office, OpenDocument).",
            "documents": "PDF, Microsoft Office (.docx, .doc, .dotx, .pptx, .ppt, .xlsx, .xls), OpenDocument (.odt, .odp, .ods).",
            "output": "Text only.",
        },
        "capability_states": states,
        "documented_features": [
            {"name": name, "status": status, "detail": detail}
            for name, status, detail in _GEMINI4_FEATURES
        ],
        "consumption_options": list(_GEMINI4_CONSUMPTION),
        "pricing": {
            **deepcopy(GEMINI_PRICING[model_id]),
            "notes": list(PRICING_NOTES),
            "source": DOC_PRICING,
        },
        "parameters": _documented_parameters(levels, default_effort),
        "endpoints": _documented_endpoints(),
        "variants": _effort_variants(model_id),
        "guardrails": list(_GEMINI4_GUARDRAILS),
    }


# Curated official-documentation specs, keyed by canonical model id.
GEMINI_DOCUMENTED_MODELS: dict[str, dict[str, Any]] = {
    model_id: _gemini4_spec(model_id) for model_id in _GEMINI4_MODEL_PAGES
}

DOCUMENTED_MODELS: dict[str, dict[str, dict[str, Any]]] = {
    "gemini": GEMINI_DOCUMENTED_MODELS,
}


def documented_spec(provider_key: str, provider_model_id: str) -> dict[str, Any] | None:
    """Return the official-documentation spec for a provider model, if curated.

    Accepts Gemini's ``models/`` prefix and strips it; does not guess or
    substring-match other model ids.
    """

    key = normalized_provider_key(provider_key)
    by_model = DOCUMENTED_MODELS.get(key)
    if not by_model:
        return None
    model_id = str(provider_model_id or "").strip()
    if model_id.startswith("models/"):
        model_id = model_id[len("models/") :]
    return by_model.get(model_id)


def _merge_unique(base: list[Any], extra: list[Any], key_fn: Any) -> list[Any]:
    """Append documented entries whose key is absent from the API list."""

    seen = {key_fn(item) for item in base if isinstance(item, dict)}
    result = list(base)
    for item in extra:
        if not isinstance(item, dict):
            continue
        key = key_fn(item)
        if key in seen:
            continue
        seen.add(key)
        result.append(deepcopy(item))
    return result


def _merge_reasoning(api: dict[str, Any], docs: dict[str, Any]) -> dict[str, Any]:
    """Fill documented reasoning gaps without overriding API declarations."""

    merged = dict(api)
    # API-declared efforts/defaults always win; docs fill only what the API
    # did not report (Gemini's /models payload has only "thinking": true).
    for field in ("efforts", "default_effort", "levels", "adaptive", "sources"):
        if merged.get(field) in (None, [], ""):
            value = docs.get(field)
            if value not in (None, [], ""):
                merged[field] = deepcopy(value)
    if not merged.get("mode") and docs.get("mode"):
        merged["mode"] = docs["mode"]
    else:
        # A boolean "thinking" flag implies a budget-style mode; the documented
        # effort levels refine it into an effort-based mode with native params.
        if merged.get("mode") == "budget" and docs.get("efforts") and not api.get("efforts"):
            merged["mode"] = "effort"
    merged["supported"] = bool(merged.get("supported") or docs.get("supported"))
    merged["native"] = deepcopy(docs.get("native") or {})
    param_names = dict(merged.get("param_names") or {})
    for key, value in (docs.get("param_names") or {}).items():
        param_names.setdefault(key, value)
    merged["param_names"] = param_names
    return merged


def apply_documented_spec(normalized: dict[str, Any], spec: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge a documented spec into a normalized provider-discovered model.

    Every field the provider's own API reported takes precedence; documentation
    only fills gaps and attaches provenance (source URLs, native parameter
    names, pricing tiers, consumption options and long-decode limits).
    """

    docs = spec if spec is not None else documented_spec(
        str(normalized.get("provider_key") or ""),
        str(normalized.get("provider_model_id") or ""),
    )
    if not docs:
        return normalized

    result = dict(normalized)
    if not result.get("input_modalities"):
        result["input_modalities"] = list(docs.get("input_modalities") or [])
    if not result.get("output_modalities"):
        result["output_modalities"] = list(docs.get("output_modalities") or [])

    result["endpoints"] = _merge_unique(
        result.get("endpoints") or [], docs.get("endpoints") or [], lambda item: (item.get("type"), item.get("path"))
    )
    result["parameters"] = _merge_unique(
        result.get("parameters") or [], docs.get("parameters") or [], lambda item: item.get("name")
    )
    result["variants"] = _merge_unique(
        result.get("variants") or [], docs.get("variants") or [], lambda item: str(item.get("id") or "").lower()
    )
    result["reasoning"] = _merge_reasoning(result.get("reasoning") or {}, docs.get("reasoning") or {})

    if result.get("context_window") is None and docs.get("context_window") is not None:
        result["context_window"] = docs["context_window"]
    if result.get("max_output_tokens") is None and docs.get("max_output_tokens") is not None:
        result["max_output_tokens"] = docs["max_output_tokens"]
    if not result.get("rate_limits") and docs.get("rate_limits"):
        result["rate_limits"] = deepcopy(docs["rate_limits"])
    standard = (docs.get("pricing") or {}).get("standard") or {}
    if result.get("input_cost_per_million") is None and standard.get("input") is not None:
        result["input_cost_per_million"] = standard["input"]
    if result.get("output_cost_per_million") is None and standard.get("output") is not None:
        result["output_cost_per_million"] = standard["output"]

    result["documented"] = deepcopy(docs)
    return result


def enrich_public_model(model: dict[str, Any]) -> dict[str, Any]:
    """Apply documentation to a stored/public model dict without altering evidence.

    Unlike :func:`apply_documented_spec` (used at discovery time), this preserves
    all stored four-state capability decisions — including administrator
    overrides — and only adds documented states for capabilities the stored map
    has no opinion about.
    """

    spec = documented_spec(model.get("provider_key", ""), model.get("model_id", ""))
    if not spec:
        return model
    result = apply_documented_spec(model, spec)
    states = dict(result.get("capability_states") or {})
    for cap, entry in (spec.get("capability_states") or {}).items():
        if cap in states or not isinstance(entry, dict):
            continue
        state = entry.get("state")
        if state not in {"supported", "unsupported", "conditional"}:
            continue
        notes = entry.get("notes") or ""
        if entry.get("source_url"):
            notes = f"{notes} ({entry['source_url']})" if notes else str(entry["source_url"])
        states[cap] = {
            "state": state,
            "evidence": [
                {
                    "source": "provider_docs",
                    "method": "official_documentation",
                    "confidence": "high",
                    "observed_at": "",
                    "notes": notes,
                }
            ],
        }
    result["capability_states"] = states
    # Effective capabilities stay the union of stored effective capabilities and
    # documented supported/conditional ones — never narrowed by documentation.
    caps = set(result.get("capabilities") or [])
    caps.update(cap for cap, entry in states.items() if entry.get("state") in {"supported", "conditional"})
    result["capabilities"] = sorted(caps)
    return result
