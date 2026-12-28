"""Dynamic capability registry and four-state, evidence-backed classification.

The registry is *data*, not schema: capabilities live in ``CAPABILITY_CATEGORIES``
and new definitions can be registered at runtime (``register_capability``) or
restored from the ``ai_capability_definitions`` table at startup, without ever
touching the model database schema. Classification never inspects a model's
name or id: it uses only (a) provider protocol metadata from the registry,
(b) structured fields returned by the provider's model discovery endpoint,
(c) explicit administrator overrides, which are authoritative, and (d) any
custom capability metadata a provider contributed.

Every detection result is a four-state value — supported, unsupported, unknown
or conditional — backed by evidence records (source, method, confidence,
observation time). A capability the provider simply did not mention stays
*unknown*; it is never silently marked unsupported, and an inferred signal is
never promoted to provider-reported or runtime-verified.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Iterable

from app.ai.registry import get_provider

# ── Four-state detection vocabulary ─────────────────────────────────────────

CAPABILITY_STATES: tuple[str, ...] = ("supported", "unsupported", "unknown", "conditional")
# Evidence hierarchy, strongest first. Provider API metadata outranks
# documentation and model cards; runtime tests verify; administrator overrides
# are authoritative; inference is the weakest and can never self-promote.
EVIDENCE_SOURCES: tuple[str, ...] = (
    "provider_api",
    "provider_docs",
    "model_card",
    "runtime_test",
    "admin_override",
    "inferred",
)
EVIDENCE_CONFIDENCE: tuple[str, ...] = ("high", "medium", "low")
_CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}
# Source authority: a provider's own API always outranks its documentation,
# while administrator overrides are applied last and are always final.
_SOURCE_RANK = {
    "provider_api": 5,
    "provider_docs": 4,
    "model_card": 3,
    "runtime_test": 3,
    "inferred": 1,
}

# ── The dynamic category registry ───────────────────────────────────────────

CAPABILITY_CATEGORIES: dict[str, dict[str, Any]] = {
    "language": {
        "label": "Language",
        "description": "Text generation, chat, reasoning, thinking and structured output.",
        "capabilities": {
            "text.generation": "Open-ended text generation",
            "text.chat": "Conversational chat completion",
            "text.completion": "Prompt completion",
            "text.reasoning": "Extended chain-of-thought reasoning",
            "language.adaptive_thinking": "Model-decided (adaptive) thinking",
            "language.code_generation": "Code generation and review",
            "language.structured_output": "Structured output / JSON mode / strict schemas",
        },
    },
    "vision": {
        "label": "Vision",
        "description": "Image understanding, OCR and image generation workflows.",
        "capabilities": {
            "vision.understanding": "Image understanding",
            "vision.analysis": "Visual analysis",
            "vision.vqa": "Visual question answering",
            "vision.ocr": "Optical character recognition",
            "image.generation": "Text-to-image generation",
            "image.editing": "Image editing",
            "image.inpainting": "Inpainting",
            "image.outpainting": "Outpainting",
            "image.reference_generation": "Reference-image generation",
            "image.upsampling": "Image upscaling",
            "image.background_removal": "Background removal",
        },
    },
    "video": {
        "label": "Video",
        "description": "Video understanding and generation in every direction.",
        "capabilities": {
            "video.understanding": "Video understanding",
            "video.generation": "Video generation",
            "video.summarization": "Video summarization",
            "video.image_to_video": "Image-to-video",
            "video.video_to_video": "Video-to-video",
            "video.editing": "Video editing",
            "video.extension": "Video extension",
            "video.frame_interpolation": "Frame interpolation",
        },
    },
    "audio": {
        "label": "Audio",
        "description": "Speech, music, sound effects and real-time audio.",
        "capabilities": {
            "audio.understanding": "Audio input and understanding",
            "audio.speech_understanding": "Speech understanding",
            "audio.transcription": "Speech-to-text transcription",
            "audio.multilingual_transcription": "Multilingual transcription",
            "audio.translation": "Speech translation",
            "audio.speaker_diarization": "Speaker diarization",
            "audio.generation": "Audio / speech generation",
            "audio.tts": "Text-to-speech",
            "audio.voice_cloning": "Voice cloning",
            "audio.voice_design": "Voice design",
            "audio.speech_to_speech": "Speech-to-speech",
            "audio.music_generation": "Music generation",
            "audio.sound_effects": "Sound-effect generation",
            "audio.realtime": "Real-time (streaming) audio",
        },
    },
    "documents": {
        "label": "Documents",
        "description": "PDF and document understanding, extraction and QA.",
        "capabilities": {
            "documents.pdf_understanding": "PDF understanding",
            "documents.extraction": "Document data extraction",
            "documents.qa": "Document question answering",
        },
    },
    "retrieval": {
        "label": "Retrieval",
        "description": "Embeddings, reranking, classification, search and moderation.",
        "capabilities": {
            "embedding.text": "Text embeddings",
            "embedding.multimodal": "Multimodal embeddings",
            "reranking.document": "Document reranking",
            "reranking.search": "Search relevance",
            "retrieval.classification": "Text classification",
            "retrieval.semantic_search": "Semantic search",
            "retrieval.moderation": "Content moderation",
        },
    },
    "agent": {
        "label": "Agent",
        "description": "Tool calling, server tools and agent-style interactions.",
        "capabilities": {
            "tool_calling.function": "Function calling",
            "tool_calling.structured": "Structured tool execution",
            "tool_calling.mcp": "MCP tool compatibility",
            "agent.web_search": "Web search tool",
            "agent.code_execution": "Code execution tool",
            "agent.computer_use": "Computer use",
            "agent.browser_interaction": "Browser interaction",
            "agent.file_search": "File search",
        },
    },
    "advanced": {
        "label": "Advanced",
        "description": "Spatial reasoning, 3D, motion and robotics output.",
        "capabilities": {
            "advanced.spatial_reasoning": "Spatial reasoning",
            "advanced.three_d_generation": "3D generation",
            "advanced.motion_generation": "Motion generation",
            "advanced.robotics_output": "Robotics / action output",
        },
    },
}

# Backwards-compatible alias: older code and templates iterate "sections".
CAPABILITY_SECTIONS = CAPABILITY_CATEGORIES

_CAPABILITY_KEY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


def register_capability(
    category: str, key: str, label: str, description: str = ""
) -> bool:
    """Register a new capability at runtime — no schema change required.

    Returns False when the key or its category is malformed or the key already
    exists in another category (a capability belongs to exactly one category).
    """

    category_key = str(category or "").strip().lower()
    capability_key = str(key or "").strip().lower()
    if not category_key or not _CAPABILITY_KEY_RE.match(capability_key):
        return False
    if any(capability_key in entry["capabilities"] for entry in CAPABILITY_CATEGORIES.values()):
        return False
    entry = CAPABILITY_CATEGORIES.setdefault(
        category_key,
        {"label": category_key.replace("_", " ").title(), "description": "", "capabilities": {}},
    )
    entry["capabilities"][capability_key] = str(label or capability_key).strip()
    if description:
        # Custom definitions carry their own description alongside the label.
        entry.setdefault("capability_descriptions", {})[capability_key] = description
    _invalidate_capability_index()
    return True


def register_category(key: str, label: str, description: str = "") -> bool:
    """Register a brand-new capability category (future model families)."""

    category_key = str(key or "").strip().lower()
    if not category_key or category_key in CAPABILITY_CATEGORIES:
        return False
    CAPABILITY_CATEGORIES[category_key] = {
        "label": str(label or category_key).strip(),
        "description": description,
        "capabilities": {},
    }
    _invalidate_capability_index()
    return True


def is_registered_capability(key: Any) -> bool:
    """True for any key in the live registry, including custom registrations."""

    return str(key or "").strip() in _capability_index()


_capability_index_cache: dict[str, str] | None = None


def _capability_index() -> dict[str, str]:
    """Flat {capability_key: category_key} map, rebuilt when the registry changes."""

    global _capability_index_cache
    if _capability_index_cache is None:
        _capability_index_cache = {
            key: category
            for category, entry in CAPABILITY_CATEGORIES.items()
            for key in entry["capabilities"]
        }
    return _capability_index_cache


def _invalidate_capability_index() -> None:
    global _capability_index_cache
    _capability_index_cache = None
    _rebuild_derived()


# ── Derived lookup maps (rebuilt whenever the registry changes) ─────────────

CAPABILITIES: dict[str, str] = {}
CAPABILITY_KEYS: tuple[str, ...] = ()
SECTION_BY_CAPABILITY: dict[str, str] = {}
# Alias kept for code that thinks in "sections"; categories are the concept.
CATEGORY_BY_CAPABILITY = SECTION_BY_CAPABILITY


def _rebuild_derived() -> None:
    global CAPABILITIES, CAPABILITY_KEYS, SECTION_BY_CAPABILITY
    CAPABILITIES = {
        key: label
        for entry in CAPABILITY_CATEGORIES.values()
        for key, label in entry["capabilities"].items()
    }
    CAPABILITY_KEYS = tuple(CAPABILITIES)
    SECTION_BY_CAPABILITY = {
        key: category
        for category, entry in CAPABILITY_CATEGORIES.items()
        for key in entry["capabilities"]
    }


def capability_label(key: Any) -> str:
    """Human label for a capability key, live from the registry."""

    return CAPABILITIES.get(str(key or "").strip(), str(key or "").strip())


_rebuild_derived()


def make_evidence(
    source: str,
    method: str,
    confidence: str,
    notes: str = "",
    observed_at: datetime | None = None,
) -> dict[str, Any]:
    """Build one evidence record. ``observed_at`` defaults to now (UTC)."""

    if source not in EVIDENCE_SOURCES:
        source = "inferred"
    if confidence not in EVIDENCE_CONFIDENCE:
        confidence = "low"
    stamp = observed_at or datetime.now(timezone.utc)
    return {
        "source": source,
        "method": method,
        "confidence": confidence,
        "observed_at": stamp.isoformat(),
        "notes": notes,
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


# Maps the keys of provider "capabilities" objects (Anthropic's
# {"supported": bool} entries and Mistral's plain booleans) onto registry
# capability keys. Unknown keys are preserved in raw metadata and ignored here.
_CAPABILITIES_OBJECT_MAP: dict[str, tuple[str, ...]] = {
    # Anthropic /v1/models capabilities object (verified against docs).
    "image_input": ("vision.understanding", "vision.analysis", "vision.vqa"),
    "pdf_input": ("documents.pdf_understanding",),
    "effort": ("text.reasoning",),
    "thinking": ("text.reasoning",),
    "structured_outputs": ("language.structured_output", "tool_calling.structured"),
    # Mistral model.capabilities object — plain booleans, all keys always
    # present (verified against the BaseModelCard schema). The real key names
    # are completion_chat / completion_fim / embedding / moderation / ocr /
    # audio_speech / audio_transcription, not "chat"/"completion".
    "completion_chat": ("text.chat",),
    "completion_fim": ("text.completion",),
    "function_calling": ("tool_calling.function",),
    "vision": ("vision.understanding", "vision.analysis"),
    "audio": ("audio.understanding",),
    "audio_speech": ("audio.generation", "audio.tts"),
    "audio_transcription": ("audio.transcription",),
    "audio_transcription_realtime": ("audio.transcription", "audio.realtime"),
    "reasoning": ("text.reasoning",),
    "classification": ("retrieval.classification",),
    "embedding": ("embedding.text",),
    "moderation": ("retrieval.moderation",),
    "ocr": ("vision.ocr",),
    # xAI capabilities.reasoning_effort is a non-empty list of effort levels
    # (its presence means reasoning is supported); _capability_supported treats
    # a non-empty list as truthy and an empty list as unsupported.
    "reasoning_effort": ("text.reasoning",),
}


def build_capability_states(
    provider_key: str,
    metadata: dict[str, Any] | None,
    overrides: dict[str, bool] | None = None,
    documented: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{capability_key: {"state": ..., "evidence": [...]}}`` for a model.

    Only capabilities with a non-unknown state appear in the result: a
    capability the provider never mentioned is simply absent (unknown), and is
    never reported as unsupported. Every state carries evidence records
    (source, method, confidence, observation time) so the catalog can always
    explain *why* something was detected.

    ``documented`` is an optional curated official-documentation spec (see
    :mod:`app.ai.provider_docs`). It seeds states with ``provider_docs``
    evidence; live provider API signals always outrank it on conflict.

    ``overrides`` maps a capability key to ``True`` (force on) or ``False``
    (force off); administrator overrides are applied last and always win.
    """

    meta = metadata if isinstance(metadata, dict) else {}
    found: dict[str, dict[str, Any]] = {}

    def mark(
        key: str,
        state: str,
        source: str,
        method: str,
        confidence: str,
        notes: str = "",
        specificity: int = 0,
    ) -> None:
        if not is_capability(key):
            return
        entry = found.setdefault(key, {"state": "unknown", "_rank": (0, 0, 0), "evidence": []})
        entry["evidence"].append(make_evidence(source, method, confidence, notes))
        # Precedence is (source authority, confidence, specificity): provider
        # API metadata always outranks documentation, a structured provider
        # object (specificity 2) beats a generic parameter list (1), and a
        # high-confidence statement beats a weaker one.
        precedence = (
            _SOURCE_RANK.get(source, 1),
            _CONFIDENCE_RANK[confidence],
            specificity,
        )
        if precedence > entry["_rank"]:
            entry["_rank"] = precedence
            entry["state"] = state

    # 0. Official provider documentation (curated, source-tagged). Seeded
    # first so live provider API declarations always win any disagreement.
    if isinstance(documented, dict):
        for cap_key, entry in (documented.get("capability_states") or {}).items():
            if not isinstance(entry, dict):
                continue
            state = entry.get("state")
            if state in CAPABILITY_STATES and state != "unknown":
                notes = str(entry.get("notes") or "")
                if entry.get("source_url"):
                    notes = f"{notes} ({entry['source_url']})" if notes else str(entry["source_url"])
                mark(
                    str(cap_key),
                    state,
                    "provider_docs",
                    "official_documentation",
                    "high",
                    notes,
                    specificity=3,
                )

    # 1. Provider protocol defaults from the registry — the weakest signal.
    spec = get_provider(provider_key)
    for key in spec.default_capabilities if spec else ():
        mark(key, "supported", "provider_api", "provider_default", "medium", f"{provider_key} protocol default")

    # 2. Declared endpoints / generation methods. Gemini's real field is
    # ``supportedGenerationMethods`` (PascalCase verbs such as generateContent /
    # embedContent); OpenRouter lists API paths under ``endpoints``.
    endpoints = _as_set(meta.get("supported_endpoints")) | _as_set(
        meta.get("supported_actions")
    ) | _as_set(meta.get("endpoints")) | _as_set(meta.get("supported_tasks")) | _as_set(
        meta.get("supportedGenerationMethods")
    )
    normalized_endpoints = {item.replace("_", "/") for item in endpoints}

    if any("embed" in item for item in normalized_endpoints):
        mark("embedding.text", "supported", "provider_api", "endpoint_mapping", "high", "embed endpoint/method declared", specificity=1)
    if any("/images" in item or item == "image" for item in normalized_endpoints):
        mark("image.generation", "supported", "provider_api", "endpoint_mapping", "high", "image endpoint declared", specificity=1)
    # OpenRouter lists video-generation models under a /api/v1/videos endpoint
    # (verified live: google/gemini-omni-*), alongside an image/video output.
    if any("/videos" in item for item in normalized_endpoints):
        mark("video.generation", "supported", "provider_api", "endpoint_mapping", "high", "video endpoint declared", specificity=1)
    if any("speech" in item or "tts" in item for item in normalized_endpoints):
        mark("audio.generation", "supported", "provider_api", "endpoint_mapping", "high", specificity=1)
        mark("audio.tts", "supported", "provider_api", "endpoint_mapping", "high", specificity=1)
    if any("transcri" in item or "stt" in item for item in normalized_endpoints):
        mark("audio.transcription", "supported", "provider_api", "endpoint_mapping", "high", specificity=1)
    if any("rerank" in item for item in normalized_endpoints):
        mark("reranking.document", "supported", "provider_api", "endpoint_mapping", "high", specificity=1)
        mark("reranking.search", "supported", "provider_api", "endpoint_mapping", "high", specificity=1)

    # 3. Modalities — input means *understand*, output means *produce*. Image
    # input does not imply image editing; audio output does not imply
    # transcription. Verified against OpenRouter's live feed (tokens: text,
    # image, audio, video, file).
    input_modalities = _as_set(meta.get("input_modalities")) | _as_set(
        _nested(meta, "architecture", "input_modalities")
    ) | _as_set(meta.get("inputModalities")) | _as_set(meta.get("modalities"))
    output_modalities = _as_set(meta.get("output_modalities")) | _as_set(
        _nested(meta, "architecture", "output_modalities")
    ) | _as_set(meta.get("outputModalities"))

    if "image" in input_modalities:
        for key in ("vision.understanding", "vision.analysis", "vision.vqa"):
            mark(key, "supported", "provider_api", "modality_mapping", "medium", "image input modality", specificity=1)
    if "image" in output_modalities:
        mark("image.generation", "supported", "provider_api", "modality_mapping", "medium", "image output modality", specificity=1)
    if "audio" in input_modalities:
        mark("audio.understanding", "supported", "provider_api", "modality_mapping", "medium", "audio input modality", specificity=1)
        mark("audio.speech_understanding", "supported", "provider_api", "modality_mapping", "medium", "audio input modality", specificity=1)
    if "audio" in output_modalities:
        mark("audio.generation", "supported", "provider_api", "modality_mapping", "medium", "audio output modality", specificity=1)
        mark("audio.tts", "supported", "provider_api", "modality_mapping", "medium", "audio output modality", specificity=1)
    if "video" in input_modalities:
        mark("video.understanding", "supported", "provider_api", "modality_mapping", "medium", "video input modality", specificity=1)
    if "video" in output_modalities:
        mark("video.generation", "supported", "provider_api", "modality_mapping", "medium", "video output modality", specificity=1)
    if "text" in input_modalities and "text" in output_modalities:
        for key in ("text.chat", "text.generation", "text.completion"):
            mark(key, "supported", "provider_api", "modality_mapping", "medium", "text in/out modalities", specificity=1)

    # 3b. Text-out scope guard: AgentMesh serves text generation (vision
    # input allowed). Provider defaults mark every model text-capable,
    # which leaks embedding/image/audio-only models into chat routing.
    # When the provider itself declares only non-generation endpoints, or
    # declares output modalities with no text, the defaults lose.
    # Administrator overrides still win (applied last, section 9).
    _declared = {str(item).lower() for item in normalized_endpoints}
    _has_generation_ep = any(
        any(tok in item for tok in ("chat", "generate", "completion", "messages", "responses"))
        for item in _declared
    )
    _has_non_text_ep = any(
        any(tok in item for tok in ("embed", "/images", "/videos", "speech", "tts", "transcri", "rerank", "audio"))
        for item in _declared
    )
    if _declared and _has_non_text_ep and not _has_generation_ep:
        for key in ("text.chat", "text.generation", "text.completion"):
            mark(key, "unsupported", "provider_api", "endpoint_mapping", "high",
                 "provider declares only non-generation endpoints", specificity=2)
    if output_modalities and "text" not in output_modalities:
        for key in ("text.chat", "text.generation", "text.completion"):
            mark(key, "unsupported", "provider_api", "modality_mapping", "high",
                 "declared output modalities contain no text", specificity=2)

    # 4. Supported parameters / features (OpenRouter's supported_parameters is
    # the richest verified source; custom providers may use either key).
    params = (
        _as_set(meta.get("supported_parameters"))
        | _as_set(meta.get("supported_features"))
        # Cohere's /v1/models declares a free-form "features" list (e.g. tools).
        | {item.replace("-", "_") for item in _as_set(meta.get("features"))}
    )
    if params & {"tools", "tool_choice", "tool_calling", "function_calling", "functions"}:
        for key in ("tool_calling.function", "tool_calling.structured", "tool_calling.mcp"):
            mark(key, "supported", "provider_api", "supported_parameters", "high", "tool parameter declared", specificity=1)
    if params & {"reasoning", "reasoning_effort", "extended_thinking"} or any(
        meta.get(key) is True for key in ("reasoning", "is_reasoning_model", "supports_reasoning")
    ):
        mark("text.reasoning", "supported", "provider_api", "supported_parameters", "high", "reasoning parameter declared", specificity=1)
    if params & {"structured_outputs", "structured_output", "json_mode", "strict_tool_schemas", "response_format"}:
        mark("language.structured_output", "supported", "provider_api", "supported_parameters", "medium", "structured-output parameter declared", specificity=1)
    if params & {"web_search", "web_search_options"}:
        mark("agent.web_search", "supported", "provider_api", "supported_parameters", "high", "web search parameter declared", specificity=1)
    if params & {"code_execution", "code_interpreter"}:
        mark("agent.code_execution", "supported", "provider_api", "supported_parameters", "high", "code execution parameter declared", specificity=1)

    # 5. OpenRouter's reasoning object: effort tiers, mandatory flag and
    # adaptive options. A non-mandatory reasoner is *conditional* — whether it
    # reasons depends on the request — which is exactly what the four-state
    # model exists to express.
    reasoning = meta.get("reasoning")
    if isinstance(reasoning, dict):
        efforts = reasoning.get("supported_efforts")
        effort_list = [str(item) for item in efforts if isinstance(efforts, list)] if isinstance(efforts, list) else []
        if effort_list or reasoning.get("mandatory") or reasoning.get("default_enabled"):
            mandatory = bool(reasoning.get("mandatory"))
            mark(
                "text.reasoning",
                "supported" if mandatory else "conditional",
                "provider_api",
                "reasoning_object",
                "high",
                f"efforts={effort_list or 'n/a'} mandatory={mandatory}",
                specificity=2,
            )
        if any(item.lower() in {"adaptive", "auto"} for item in effort_list) or reasoning.get("adaptive"):
            mark("language.adaptive_thinking", "supported", "provider_api", "reasoning_object", "high", "adaptive effort declared", specificity=2)

    # 6. Provider capabilities objects: Anthropic's {"supported": bool} entries
    # (keys are always present, so an explicit false is a real *unsupported*
    # signal) and Mistral's plain booleans. Unknown keys stay in raw metadata.
    caps_object = meta.get("capabilities")
    if isinstance(caps_object, dict):
        for cap_key, capabilities in _CAPABILITIES_OBJECT_MAP.items():
            if cap_key not in caps_object:
                continue
            supported = _capability_supported(caps_object.get(cap_key))
            for key in capabilities:
                mark(
                    key,
                    "supported" if supported else "unsupported",
                    "provider_api",
                    "capabilities_object",
                    "high",
                    f"provider capabilities.{cap_key}={'true' if supported else 'false'}",
                    specificity=2,
                )
        # Anthropic nests thinking *types* and server tools; handle those.
        thinking = caps_object.get("thinking")
        if isinstance(thinking, dict):
            types = thinking.get("types")
            if isinstance(types, dict) and _capability_supported(types.get("adaptive")):
                mark("language.adaptive_thinking", "supported", "provider_api", "capabilities_object", "high", "thinking.types.adaptive supported", specificity=2)
        server_tools = caps_object.get("server_tools")
        if isinstance(server_tools, dict):
            if _capability_supported(server_tools.get("web_search")):
                mark("agent.web_search", "supported", "provider_api", "capabilities_object", "high", specificity=2)
            if _capability_supported(server_tools.get("code_execution")):
                mark("agent.code_execution", "supported", "provider_api", "capabilities_object", "high", specificity=2)

    # 7. Model "type" discriminators (Mistral uses base/embedder/classifier/
    # moderator-style types; the raw value is preserved either way).
    model_type = str(meta.get("type") or "").strip().lower()
    if model_type == "embedder":
        mark("embedding.text", "supported", "provider_api", "model_type", "high", f"type={model_type}", specificity=2)
    elif model_type == "classifier":
        mark("retrieval.classification", "supported", "provider_api", "model_type", "high", f"type={model_type}", specificity=2)
    elif model_type == "moderator":
        mark("retrieval.moderation", "supported", "provider_api", "model_type", "high", f"type={model_type}", specificity=2)

    # 8. Explicit multimodal flag.
    if meta.get("multimodal") is True:
        mark("embedding.multimodal", "supported", "provider_api", "multimodal_flag", "medium")

    # 9. Administrator overrides — applied last, always authoritative.
    apply_overrides(found, overrides)
    for entry in found.values():
        entry.pop("_rank", None)
    return found


def apply_overrides(
    states: dict[str, dict[str, Any]], overrides: dict[str, bool] | None
) -> dict[str, dict[str, Any]]:
    """Apply administrator overrides to a four-state map, in place.

    Overrides are authoritative: they replace whatever the provider metadata
    said, and the rescan re-applies them every time so an administrator
    decision can never be erased. Entries without an internal ``_rank`` (states
    loaded from storage) are handled transparently.
    """

    for key, enabled in (overrides or {}).items():
        if not is_capability(key):
            continue
        entry = states.setdefault(key, {"state": "unknown", "evidence": []})
        entry.setdefault("evidence", []).append(
            make_evidence("admin_override", "administrator", "high", "Forced by administrator")
        )
        entry["state"] = "supported" if enabled else "unsupported"
    return states


def effective_capabilities(states: dict[str, dict[str, Any]]) -> list[str]:
    """Capability keys usable for routing: those supported or conditional."""

    return sorted(
        key
        for key, entry in states.items()
        if isinstance(entry, dict) and entry.get("state") in {"supported", "conditional"}
    )


def classify_capabilities(
    provider_key: str,
    metadata: dict[str, Any] | None,
    overrides: dict[str, bool] | None = None,
) -> list[str]:
    """Effective capability list — the four-state engine's supported subset.

    Kept as the stable public API for routing and older callers; use
    :func:`build_capability_states` when you need states and evidence.
    """

    return effective_capabilities(build_capability_states(provider_key, metadata, overrides))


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
