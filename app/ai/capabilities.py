"""Structured capability catalog and metadata-driven classification.

Capabilities are a fixed taxonomy. Classification never inspects a model's
name or id: it uses only (a) provider protocol metadata from the registry,
(b) structured fields returned by the provider's model discovery endpoint,
and (c) explicit administrator overrides, which are authoritative.
"""

from __future__ import annotations

from typing import Any, Iterable

from app.ai.registry import get_provider

CAPABILITY_SECTIONS: dict[str, dict[str, Any]] = {
    "text": {
        "label": "Text Models",
        "description": "Chat, free-form generation, reasoning and completion.",
        "capabilities": {
            "text.chat": "Conversational chat completion",
            "text.generation": "Open-ended text generation",
            "text.reasoning": "Extended chain-of-thought reasoning",
            "text.completion": "Prompt completion",
        },
    },
    "vision": {
        "label": "Vision Models",
        "description": "Image understanding, analysis and visual question answering.",
        "capabilities": {
            "vision.understanding": "Image understanding",
            "vision.analysis": "Image analysis",
            "vision.vqa": "Visual question answering",
        },
    },
    "audio_generation": {
        "label": "Audio Generation Models",
        "description": "Text-to-speech and audio synthesis.",
        "capabilities": {
            "audio.generation": "Audio / speech generation",
            "audio.tts": "Text-to-speech",
        },
    },
    "audio_transcription": {
        "label": "Audio Transcription Models",
        "description": "Speech-to-text and multilingual transcription.",
        "capabilities": {
            "audio.transcription": "Speech-to-text",
            "audio.multilingual_transcription": "Multilingual transcription",
        },
    },
    "audio_understanding": {
        "label": "Audio Understanding Models",
        "description": "Audio input, speech understanding and analysis.",
        "capabilities": {
            "audio.understanding": "Audio input and understanding",
            "audio.speech_understanding": "Speech understanding",
        },
    },
    "image_generation": {
        "label": "Image Generation Models",
        "description": "Text-to-image and image editing.",
        "capabilities": {
            "image.generation": "Text-to-image generation",
            "image.editing": "Image editing",
        },
    },
    "video": {
        "label": "Video Models",
        "description": "Video understanding and generation.",
        "capabilities": {
            "video.understanding": "Video understanding",
            "video.generation": "Video generation",
        },
    },
    "embedding": {
        "label": "Embedding Models",
        "description": "Text and multimodal vector embeddings.",
        "capabilities": {
            "embedding.text": "Text embeddings",
            "embedding.multimodal": "Multimodal embeddings",
        },
    },
    "reranking": {
        "label": "Reranking Models",
        "description": "Document reranking and search relevance.",
        "capabilities": {
            "reranking.document": "Document reranking",
            "reranking.search": "Search relevance",
        },
    },
    "tool_calling": {
        "label": "Tool Calling Models",
        "description": "Function calling, structured execution and MCP compatibility.",
        "capabilities": {
            "tool_calling.function": "Function calling",
            "tool_calling.structured": "Structured tool execution",
            "tool_calling.mcp": "MCP tool compatibility",
        },
    },
}

CAPABILITIES: dict[str, str] = {
    key: description
    for section in CAPABILITY_SECTIONS.values()
    for key, description in section["capabilities"].items()
}
CAPABILITY_KEYS: tuple[str, ...] = tuple(CAPABILITIES)
SECTION_BY_CAPABILITY: dict[str, str] = {
    key: section_key
    for section_key, section in CAPABILITY_SECTIONS.items()
    for key in section["capabilities"]
}

# Operations are adapter-level actions. Each one declares the capabilities it
# requires; a tool is only advertised when an enabled implementation satisfies
# them, so unsupported features are never silently claimed.
OPERATION_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "chat": ("text.chat",),
    "complete": ("text.completion",),
    "tool_call": ("tool_calling.function",),
    "vision": ("vision.understanding",),
    "audio_understanding": ("audio.understanding",),
    "embed": ("embedding.text",),
    "rerank": ("reranking.document",),
    "image": ("image.generation",),
    "speech": ("audio.generation",),
    "transcribe": ("audio.transcription",),
    "video": ("video.generation",),
}

TEXT_OPERATIONS = {"chat", "complete", "tool_call", "rerank"}


def is_capability(value: str) -> bool:
    return value in CAPABILITIES


def normalize_capabilities(values: Iterable[Any]) -> list[str]:
    """Keep only known capability keys, de-duplicated and sorted."""

    result: set[str] = set()
    for value in values or ():
        key = str(value or "").strip()
        if key in CAPABILITIES:
            result.add(key)
    return sorted(result)


def _as_set(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value.strip().lower()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item).strip().lower() for item in value if str(item).strip()}
    return set()


def _nested(meta: dict[str, Any], *path: str) -> Any:
    node: Any = meta
    for key in path:
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def _capability_supported(value: Any) -> bool:
    """True for Anthropic-style ``{"supported": bool}`` entries or plain booleans.

    Anthropic's ``/v1/models`` returns a ``capabilities`` object where every
    entry is ``{"supported": bool}`` (verified against the Models API
    reference); this keeps that shape and a bare boolean interchangeable.
    """

    if isinstance(value, dict):
        return bool(value.get("supported"))
    return bool(value)


def classify_capabilities(
    provider_key: str,
    metadata: dict[str, Any] | None,
    overrides: dict[str, bool] | None = None,
) -> list[str]:
    """Derive capability keys from structured provider metadata.

    ``overrides`` maps a capability key to ``True`` (force on) or ``False``
    (force off) and always wins over inference and provider defaults.
    """

    meta = metadata if isinstance(metadata, dict) else {}
    spec = get_provider(provider_key)
    found: set[str] = set(spec.default_capabilities) if spec else set()

    # Gemini's real field is ``supportedGenerationMethods`` (PascalCase verbs
    # such as generateContent / embedContent, per the Models API reference);
    # the other keys cover OpenRouter's ``endpoints`` and custom providers.
    endpoints = _as_set(meta.get("supported_endpoints")) | _as_set(
        meta.get("supported_actions")
    ) | _as_set(meta.get("endpoints")) | _as_set(meta.get("supported_tasks")) | _as_set(
        meta.get("supportedGenerationMethods")
    )
    normalized_endpoints = {item.replace("_", "/") for item in endpoints}

    if any("embed" in item for item in normalized_endpoints):
        found.add("embedding.text")
    if any("/images" in item or item == "image" for item in normalized_endpoints):
        found.add("image.generation")
    # OpenRouter lists video-generation models under a /api/v1/videos endpoint
    # (verified live: google/gemini-omni-*), alongside an image/video output.
    if any("/videos" in item for item in normalized_endpoints):
        found.add("video.generation")
    if any("speech" in item or "tts" in item for item in normalized_endpoints):
        found.add("audio.generation")
        found.add("audio.tts")
    if any("transcri" in item or "stt" in item for item in normalized_endpoints):
        found.add("audio.transcription")
    if any("rerank" in item for item in normalized_endpoints):
        found.add("reranking.document")
        found.add("reranking.search")

    input_modalities = _as_set(meta.get("input_modalities")) | _as_set(
        _nested(meta, "architecture", "input_modalities")
    ) | _as_set(meta.get("inputModalities")) | _as_set(meta.get("modalities"))
    output_modalities = _as_set(meta.get("output_modalities")) | _as_set(
        _nested(meta, "architecture", "output_modalities")
    ) | _as_set(meta.get("outputModalities"))

    # Input modalities are what a model can *understand*; output modalities are
    # what it can *produce*. Verified against OpenRouter's live /models feed,
    # where architecture.input_modalities / output_modalities use the tokens
    # text, image, audio, video and file. An image OUTPUT is image generation,
    # not vision — conflating the two mislabels image models.
    if "image" in input_modalities:
        found.update({"vision.understanding", "vision.analysis", "vision.vqa"})
    if "image" in output_modalities:
        found.add("image.generation")
    if "audio" in input_modalities:
        found.update({"audio.understanding", "audio.speech_understanding"})
    if "audio" in output_modalities:
        found.update({"audio.generation", "audio.tts"})
    if "video" in input_modalities:
        found.add("video.understanding")
    if "video" in output_modalities:
        found.add("video.generation")
    if "text" in input_modalities and "text" in output_modalities:
        found.update({"text.chat", "text.generation", "text.completion"})

    params = _as_set(meta.get("supported_parameters")) | _as_set(meta.get("supported_features"))
    if params & {"tools", "tool_choice", "tool_calling", "function_calling", "functions"}:
        found.update({"tool_calling.function", "tool_calling.structured", "tool_calling.mcp"})
    if params & {"reasoning", "reasoning_effort", "extended_thinking"} or any(
        meta.get(key) is True for key in ("reasoning", "is_reasoning_model", "supports_reasoning")
    ):
        found.add("text.reasoning")
    if meta.get("multimodal") is True:
        found.add("embedding.multimodal")

    # Anthropic's /v1/models returns a structured `capabilities` object whose
    # entries are {"supported": bool} (verified against the Models API
    # reference): image_input, effort, thinking, structured_outputs, and more.
    anthropic_caps = meta.get("capabilities")
    if isinstance(anthropic_caps, dict):
        if _capability_supported(anthropic_caps.get("image_input")):
            found.update({"vision.understanding", "vision.analysis", "vision.vqa"})
        if _capability_supported(anthropic_caps.get("effort")) or _capability_supported(
            anthropic_caps.get("thinking")
        ):
            found.add("text.reasoning")
        if _capability_supported(anthropic_caps.get("structured_outputs")):
            found.add("tool_calling.structured")

    for key, enabled in (overrides or {}).items():
        if key not in CAPABILITIES:
            continue
        if enabled:
            found.add(key)
        else:
            found.discard(key)

    return sorted(found)


def capability_sections(capabilities: Iterable[str]) -> list[dict[str, Any]]:
    """Group capability keys into catalog sections for the admin UI."""

    selected = set(capabilities)
    sections: list[dict[str, Any]] = []
    for key, section in CAPABILITY_SECTIONS.items():
        items = [
            {"key": cap_key, "label": label, "enabled": cap_key in selected}
            for cap_key, label in section["capabilities"].items()
        ]
        sections.append(
            {
                "key": key,
                "label": section["label"],
                "description": section["description"],
                "items": items,
                "count": sum(1 for item in items if item["enabled"]),
            }
        )
    return sections


def required_for_operation(operation: str) -> tuple[str, ...]:
    return OPERATION_CAPABILITIES.get(operation, ())


# Use cases for the guided profile setup. Each maps to the capabilities a model
# must have to fit that job, so the wizard can suggest the right models after a
# scan. Labels and icons are presentation only; the capability list is what
# actually filters the catalog.
USE_CASES: dict[str, dict[str, Any]] = {
    "general": {
        "label": "General chat",
        "hint": "Everyday conversation and text generation.",
        "capabilities": ["text.chat", "text.generation"],
        "icon": "sparkles",
    },
    "coding": {
        "label": "Coding",
        "hint": "Code generation, review and tool-driven workflows.",
        "capabilities": ["text.chat", "text.reasoning", "tool_calling.function"],
        "icon": "code",
    },
    "reasoning": {
        "label": "Reasoning",
        "hint": "Extended chain-of-thought and analysis.",
        "capabilities": ["text.reasoning"],
        "icon": "book",
    },
    "vision": {
        "label": "Vision",
        "hint": "Image understanding and visual question answering.",
        "capabilities": ["vision.understanding", "vision.analysis"],
        "icon": "eye",
    },
    "image_generation": {
        "label": "Image generation",
        "hint": "Text-to-image and image editing.",
        "capabilities": ["image.generation"],
        "icon": "eye",
    },
    "audio": {
        "label": "Audio",
        "hint": "Speech generation and audio understanding.",
        "capabilities": ["audio.generation", "audio.understanding"],
        "icon": "activity",
    },
    "transcription": {
        "label": "Transcription",
        "hint": "Speech-to-text transcription.",
        "capabilities": ["audio.transcription"],
        "icon": "file",
    },
    "video_generation": {
        "label": "Video generation",
        "hint": "Text-to-video generation.",
        "capabilities": ["video.generation"],
        "icon": "play",
    },
    "embeddings": {
        "label": "Embeddings",
        "hint": "Text and multimodal vector embeddings.",
        "capabilities": ["embedding.text"],
        "icon": "database",
    },
    "reranking": {
        "label": "Reranking",
        "hint": "Document reranking and search relevance.",
        "capabilities": ["reranking.document"],
        "icon": "sort",
    },
}


def is_use_case(value: str) -> bool:
    return str(value or "").strip() in USE_CASES


def use_case_capabilities(use_case: str) -> tuple[str, ...]:
    entry = USE_CASES.get(str(use_case or "").strip())
    return tuple(entry["capabilities"]) if entry else ()


def use_case_label(use_case: str) -> str:
    entry = USE_CASES.get(str(use_case or "").strip())
    return entry["label"] if entry else "General"


# Ordered most-specific first. The first use case whose capabilities a model
# advertises wins, so a video model is recognised as video generation straight
# from the scan, without the administrator having to classify it by hand.
#
# The dedicated media/output capabilities (video, image, audio, transcription,
# embeddings, reranking) come first because they unambiguously state a model's
# purpose. Among the text-side signals, coding (tool calling) and reasoning are
# more deliberate vendor choices than image *input*, which is near-universal in
# 2026 flagships; vision therefore comes last so a multimodal reasoning model is
# not mislabelled "Vision" just because it can also see images.
_USE_CASE_INFERENCE: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("video_generation", ("video.generation",)),
    ("image_generation", ("image.generation",)),
    ("transcription", ("audio.transcription",)),
    ("audio", ("audio.generation", "audio.understanding")),
    ("embeddings", ("embedding.text", "embedding.multimodal")),
    ("reranking", ("reranking.document", "reranking.search")),
    ("coding", ("tool_calling.function", "tool_calling.structured")),
    ("reasoning", ("text.reasoning",)),
    ("vision", ("vision.understanding", "vision.analysis", "vision.vqa")),
)


def infer_use_case(capabilities: Iterable[str]) -> str:
    """Automatically pick the use case a model's capabilities imply."""

    found = set(capabilities or ())
    for use_case, required in _USE_CASE_INFERENCE:
        if found.intersection(required):
            return use_case
    return "general"
