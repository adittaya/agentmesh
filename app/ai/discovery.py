"""Provider-independent model discovery: adapters, enrichment, normalization.

Every model entry comes from a provider's own ``/models`` response — nothing is
hard-coded and no capability is ever inferred from a model's name. Each
provider gets a discovery adapter implementing a common interface
(:class:`DiscoveryAdapter`): catalog retrieval, pagination, and raw-response
retention. Adapters never assume a provider exposes the same metadata; the
enrichment stage below reads only fields verified against each provider's real
API (OpenRouter fetched live; Anthropic, Gemini, OpenAI and Mistral from their
API references; xAI/Groq/DeepSeek/Together/Fireworks confirmed
OpenAI-compatible). Raw payloads are always preserved in ``metadata`` so the
catalog can be re-evaluated when providers add fields.

The five-stage pipeline (discovery → enrichment → capability normalization →
verification → synchronization) lives in :mod:`app.ai.scanner`; this module
provides the stages' building blocks.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

import httpx

from app.ai.capabilities import build_capability_states
from app.ai.registry import ProviderSpec, normalized_provider_key

logger = logging.getLogger(__name__)

DISCOVERY_TIMEOUT = 20.0
# Pagination guards: a runaway provider must never spin forever.
MAX_PAGES = 50
MAX_MODELS = 20_000


class DiscoveryError(RuntimeError):
    """A provider discovery request failed."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def auth_headers(spec: ProviderSpec, api_key: str) -> dict[str, str]:
    """Build provider-specific authentication headers.

    This helper is the single place where a credential is attached to an
    outbound request. Provider instances pass their own spec only, which is
    what prevents an OpenRouter key from reaching another provider.
    """

    headers = {"Accept": "application/json", "User-Agent": "AgentMesh-AI/1.0"}
    if spec.auth_header:
        prefix = f"{spec.auth_scheme} " if spec.auth_scheme else ""
        headers[spec.auth_header] = f"{prefix}{api_key}".strip()
    headers.update(spec.extra_headers)
    return headers


# ── Raw response helpers ────────────────────────────────────────────────────


def _model_list(payload: Any) -> list[dict[str, Any]]:
    # Together's /v1/models returns a bare top-level JSON array (verified
    # against its API reference / OpenAPI), so a list payload is a valid list.
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    # OpenAI/Anthropic/OpenRouter/Groq/DeepSeek/Together/Fireworks/Mistral use
    # "data", Gemini uses "models", xAI's ListModelsResponse uses "result",
    # AWS Bedrock ListFoundationModels uses "modelSummaries", IBM watsonx.ai
    # foundation_model_specs uses "resources", and Azure Foundry's ARM
    # AccountModelListResult uses "value".
    for key in ("data", "models", "result", "modelSummaries", "resources", "value"):
        items = payload.get(key)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _context_window(raw: dict[str, Any]) -> int | None:
    # Field names verified per provider: OpenRouter/Cohere use context_length,
    # Gemini inputTokenLimit, Anthropic max_input_tokens (0 means unknown),
    # xAI max_context_length, and IBM watsonx.ai nests its limits under
    # model_limits / limits.<tier>.
    for key in (
        "context_length",
        "inputTokenLimit",
        "context_window",
        "maxContextLength",
        "max_input_tokens",
        "max_context_length",
        "max_context",
    ):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    for path in (
        ("model_limits", "max_sequence_length"),
        ("limits", "standard", "max_input_tokens"),
        ("limits", "lite", "max_input_tokens"),
    ):
        node: Any = raw
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, (int, float)) and not isinstance(node, bool) and node > 0:
            return int(node)
    return None


def _output_limit(raw: dict[str, Any]) -> int | None:
    """Maximum output tokens, where the provider exposes one."""
    for key in (
        "max_completion_tokens",
        "max_output_tokens",
        "outputTokenLimit",
        "max_tokens",
        "max_output_length",
    ):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    top = raw.get("top_provider")
    if isinstance(top, dict):
        value = top.get("max_completion_tokens")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
    for path in (
        ("model_limits", "max_output_tokens"),
        ("limits", "standard", "max_output_tokens"),
        ("limits", "lite", "max_output_tokens"),
    ):
        node: Any = raw
        for part in path:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, (int, float)) and not isinstance(node, bool) and node > 0:
            return int(node)
    return None


def _price_per_million(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value) * 1_000_000
    if isinstance(value, str):
        try:
            return float(value) * 1_000_000
        except ValueError:
            return None
    return None


def _pricing(raw: dict[str, Any]) -> tuple[float | None, float | None]:
    pricing = raw.get("pricing")
    if not isinstance(pricing, dict):
        return None, None
    return (
        _price_per_million(pricing.get("prompt")),
        _price_per_million(pricing.get("completion")),
    )


def _xai_pricing(raw: dict[str, Any]) -> tuple[float | None, float | None]:
    """xAI prices are integers in USD *cents per 100M tokens* (verified against
    the API reference) — e.g. 12500 = $125/100M = $1.25/M. Converting them like
    OpenRouter's per-token floats would be off by orders of magnitude."""

    def per_million(value: Any) -> float | None:
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return round(float(value) / 10_000, 6)
        return None

    return (
        per_million(raw.get("prompt_text_token_price")),
        per_million(raw.get("completion_text_token_price")),
    )


def _model_pricing(provider_key: str, raw: dict[str, Any]) -> tuple[float | None, float | None]:
    if normalized_provider_key(provider_key) == "xai":
        return _xai_pricing(raw)
    return _pricing(raw)


def _display_name(raw: dict[str, Any], model_id: str) -> str:
    for key in ("displayName", "display_name", "modelName", "label", "name", "title"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip() and value.strip() != model_id:
            return value.strip()
    return model_id


# ── Enrichment extractors (verified provider fields only) ───────────────────


def _normalize_modality_list(value: Any) -> list[str]:
    """Coerce one modality field into a sorted list of lowercase tokens."""
    if isinstance(value, str):
        # OpenRouter's architecture.modality uses "text+image->text" strings.
        return sorted({part.strip().lower() for part in value.split("+") if part.strip()})
    if isinstance(value, (list, tuple, set)):
        return sorted({str(item).strip().lower() for item in value if str(item).strip()})
    return []


def extract_modalities(raw: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Split a model's declared input and output modalities.

    Input means *understand*, output means *produce* — the two are never
    merged. Verified against OpenRouter's live feed (architecture.
    input_modalities / output_modalities with tokens text, image, audio,
    video, file); the fallback parses its ``architecture.modality`` string.
    """

    architecture = raw.get("architecture") if isinstance(raw.get("architecture"), dict) else {}
    inputs = _normalize_modality_list(
        raw.get("input_modalities")
        or raw.get("inputModalities")
        or architecture.get("input_modalities")
        or raw.get("modalities")
    )
    outputs = _normalize_modality_list(
        raw.get("output_modalities") or raw.get("outputModalities") or architecture.get("output_modalities")
    )
    if not inputs or not outputs:
        modality = architecture.get("modality") or raw.get("modality")
        if isinstance(modality, str) and "->" in modality:
            in_part, _, out_part = modality.partition("->")
            inputs = inputs or _normalize_modality_list(in_part)
            outputs = outputs or _normalize_modality_list(out_part)
    return inputs, outputs


def _parameter_entry(name: Any, schema: Any, source: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": str(name), "source": source}
    if isinstance(schema, dict):
        for key in ("type", "allowed", "enum", "required", "default", "description"):
            if key in schema:
                entry[key] = schema[key]
    elif isinstance(schema, bool):
        entry["declared"] = schema
    elif isinstance(schema, (int, float, str)):
        entry["default"] = schema
    return entry


def extract_parameters(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Provider-declared request parameters, preserving unknown/future fields.

    OpenRouter's ``supported_parameters`` (verified live) is a list of names;
    dict-shaped declarations keep their schema. Unknown parameters are kept
    exactly as declared — never filtered — so a provider introducing a new
    parameter tomorrow shows up without a code change.
    """

    collected: list[dict[str, Any]] = []
    for source_key in ("supported_parameters", "supported_features", "parameters"):
        value = raw.get(source_key)
        if isinstance(value, dict):
            for name, schema in value.items():
                collected.append(_parameter_entry(name, schema, source_key))
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    collected.append({"name": item, "source": source_key})
                elif isinstance(item, dict) and item.get("name"):
                    collected.append(_parameter_entry(item["name"], item, source_key))
    # Cohere declares per-model sampling defaults under sampling_defaults
    # (verified against GET /v1/models); each key is a real default value.
    sampling = raw.get("sampling_defaults")
    if isinstance(sampling, dict):
        for name, value in sampling.items():
            collected.append(_parameter_entry(name, value, "sampling_defaults"))

    # Gemini's Model resource declares generation defaults and bounds directly
    # (verified against the Models API reference).
    for key in ("temperature", "topP", "topK"):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            collected.append({"name": key, "source": "gemini_model", "default": value})
    max_temp = raw.get("maxTemperature")
    if isinstance(max_temp, (int, float)) and not isinstance(max_temp, bool):
        collected.append({"name": "maxTemperature", "source": "gemini_model", "maximum": max_temp})

    # AWS Bedrock's ListFoundationModels reports serving flags on the model
    # summary itself (verified against FoundationModelSummary).
    if isinstance(raw.get("responseStreamingSupported"), bool):
        collected.append(
            {
                "name": "responseStreamingSupported",
                "source": "bedrock_foundation_model",
                "declared": raw["responseStreamingSupported"],
            }
        )
    inference_types = raw.get("inferenceTypesSupported")
    if isinstance(inference_types, list) and inference_types:
        collected.append(
            {
                "name": "inferenceTypesSupported",
                "source": "bedrock_foundation_model",
                "allowed": [str(item) for item in inference_types],
            }
        )

    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for entry in collected:
        name = entry["name"]
        if name in seen:
            continue
        seen.add(name)
        unique.append(entry)
    return unique


def extract_reasoning(raw: dict[str, Any]) -> dict[str, Any]:
    """Discovered reasoning configuration — provider metadata only, never invented.

    Covers the three real implementations seen in the wild:
    * effort-based (OpenRouter ``reasoning.supported_efforts``, Anthropic
      ``capabilities.effort.<level>.supported``),
    * token-budget (Gemini ``thinking`` flag; Anthropic thinking type
      ``enabled`` uses budget_tokens),
    * adaptive (Anthropic ``thinking.types.adaptive``, OpenRouter "adaptive"
      effort).
    Budget min/max/default are recorded only where a provider exposes them.
    """

    config: dict[str, Any] = {}

    reasoning = raw.get("reasoning")
    if isinstance(reasoning, dict):
        efforts = [
            str(item)
            for item in (reasoning.get("supported_efforts") or [])
            if isinstance(item, (str, int))
        ]
        if efforts:
            config["mode"] = "effort"
            config["efforts"] = efforts
        if reasoning.get("default_effort") is not None:
            config["default_effort"] = str(reasoning["default_effort"])
        if "mandatory" in reasoning:
            config["mandatory"] = bool(reasoning["mandatory"])
        if "default_enabled" in reasoning:
            config["default_enabled"] = bool(reasoning["default_enabled"])
        if "persistent" in reasoning:
            config["persistent"] = bool(reasoning["persistent"])
        if any(item.lower() in {"adaptive", "auto"} for item in efforts) or reasoning.get("adaptive"):
            config["adaptive"] = True
        config.setdefault("param_names", {})["effort"] = "reasoning_effort"

    caps = raw.get("capabilities")
    if isinstance(caps, dict):
        effort = caps.get("effort")
        if isinstance(effort, dict) and effort.get("supported"):
            levels = [
                level
                for level in ("low", "medium", "high", "xhigh", "max")
                if isinstance(effort.get(level), dict) and effort[level].get("supported")
            ]
            if levels:
                config.setdefault("mode", "effort")
                config.setdefault("efforts", levels)
        thinking = caps.get("thinking")
        if isinstance(thinking, dict) and thinking.get("supported"):
            types_value = thinking.get("types")
            types = (
                [
                    name
                    for name in ("enabled", "adaptive", "disabled", "between_tools")
                    if isinstance(types_value, dict)
                    and isinstance(types_value.get(name), dict)
                    and types_value[name].get("supported")
                ]
                if isinstance(types_value, dict)
                else []
            )
            if types:
                config["thinking_types"] = types
            if "enabled" in types:
                config.setdefault("mode", "budget")
                config.setdefault("param_names", {})["budget"] = "budget_tokens"
            if "adaptive" in types:
                config["adaptive"] = True
        for budget_key in ("min_thinking_budget", "max_thinking_budget", "default_thinking_budget"):
            if budget_key in caps and isinstance(caps[budget_key], (int, float)):
                config.setdefault("budget", {})[budget_key.removeprefix("min_").removeprefix("max_").removeprefix("default_")] = int(caps[budget_key])

    if raw.get("thinking") is True:
        # Gemini's boolean thinking flag (verified against the Models API
        # reference); Gemini controls the budget via thinkingConfig.
        config.setdefault("supported", True)
        config.setdefault("mode", "budget")
        config.setdefault("param_names", {})["budget"] = "thinkingConfig.thinkingBudget"

    # DeepSeek declares reasoning tiers at the top level:
    # {"effort": {"supported_levels": [...], "default_level": "..."}} whose
    # values are accepted by the request-time reasoning_effort parameter.
    deepseek_effort = raw.get("effort")
    if isinstance(deepseek_effort, dict):
        levels = [
            str(item)
            for item in (deepseek_effort.get("supported_levels") or [])
            if isinstance(item, (str, int))
        ]
        if levels:
            config.setdefault("mode", "effort")
            config.setdefault("efforts", levels)
        if deepseek_effort.get("default_level") is not None:
            config.setdefault("default_effort", str(deepseek_effort["default_level"]))
        config.setdefault("param_names", {})["effort"] = "reasoning_effort"

    # xAI declares reasoning tiers under capabilities.reasoning_effort:
    # {"capabilities": {"reasoning_effort": [...], "default_reasoning_effort": "..."}}.
    xai_caps = raw.get("capabilities")
    if isinstance(xai_caps, dict):
        efforts = [
            str(item)
            for item in (xai_caps.get("reasoning_effort") or [])
            if isinstance(item, (str, int))
        ]
        if efforts:
            config.setdefault("mode", "effort")
            config.setdefault("efforts", efforts)
        if xai_caps.get("default_reasoning_effort") is not None:
            config.setdefault("default_effort", str(xai_caps["default_reasoning_effort"]))
        if efforts:
            config.setdefault("param_names", {})["effort"] = "reasoning_effort"

    if config:
        config.setdefault("supported", True)
    return config


# Maps real OpenRouter endpoint paths (verified live) onto operation types.
_ENDPOINT_TYPE_MAP: tuple[tuple[str, str], ...] = (
    ("/api/v1/chat/completions", "chat_completion"),
    ("/api/v1/completions", "completion"),
    ("/api/v1/messages", "messages"),
    ("/api/v1/responses", "responses"),
    ("/api/v1/batches", "batch"),
    ("/api/v1/images/generations", "image_generation"),
    ("/api/v1/images/edits", "image_editing"),
    ("/api/v1/images", "image_generation"),
    ("/api/v1/videos", "video_generation"),
    ("/api/v1/embeddings", "embeddings"),
    ("/api/v1/audio/speech", "tts"),
    ("/api/v1/audio/transcriptions", "transcription"),
    ("/api/v1/audio/translations", "translation"),
    ("/api/v1/rerank", "rerank"),
    ("/api/v1/moderations", "moderation"),
)
_STREAMING_ENDPOINTS = {"chat_completion", "completion", "messages", "responses"}


def _endpoint_type(path: str) -> str:
    lowered = path.lower()
    for known, etype in _ENDPOINT_TYPE_MAP:
        if lowered.endswith(known):
            return etype
    return "custom"


def extract_endpoints(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalized API operations for this model.

    Model availability and endpoint availability are distinct: a model can be
    listed while only serving some operations. OpenRouter's ``endpoints`` list
    (verified live), Gemini's ``supportedGenerationMethods`` and Cohere's
    ``endpoints`` (chat/embed/rerank/...) are all provider-declared;
    unrecognized paths remain verbatim as type "custom", Gemini methods use
    type "generation_method", and named Cohere operations keep their own name
    so nothing is invented.
    """

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for source_key in ("endpoints", "supportedGenerationMethods"):
        value = raw.get(source_key)
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, str) or not item.strip():
                continue
            item = item.strip()
            etype = _endpoint_type(item)
            if etype == "custom":
                if source_key == "supportedGenerationMethods":
                    etype = "generation_method"
                elif "/" not in item:
                    # Cohere declares bare operation names (chat, embed, rerank,
                    # summarize, classify, generate, rate) rather than paths.
                    etype = item.lower()
            key = (etype, item)
            if key in seen:
                continue
            seen.add(key)
            streaming = etype in _STREAMING_ENDPOINTS or (
                source_key == "supportedGenerationMethods" and "stream" in item.lower()
            )
            out.append(
                {
                    "type": etype,
                    "method": "POST",
                    "path": item,
                    "streaming": streaming,
                }
            )
    return out


def extract_family(raw: dict[str, Any]) -> tuple[str, str]:
    """(family, routing_suffix) from the provider model id.

    OpenRouter exposes routing/serving variants as suffixed catalog entries
    (verified live: ``google/gemini-helium:batch``, ``qwen/...:tee``). The base
    id is the family; the suffix is a provider-listed variant — never invented.
    """

    model_id = str(
        raw.get("id") or raw.get("modelId") or raw.get("model_id") or raw.get("name") or ""
    )
    if ":" in model_id:
        base, suffix = model_id.rsplit(":", 1)
        return base.strip(), ":" + suffix.strip()
    return model_id.strip(), ""


# Provider-listed suffixes, classified by what they actually do. Anything not
# listed here is kept as kind "custom" — classification never guesses.
_ROUTING_SUFFIX_KINDS = {
    "batch": "serving",
    "realtime": "serving",
    "async": "serving",
    "free": "routing",
    "extended": "routing",
    "tee": "routing",
    "floor": "routing",
    "nitro": "routing",
    "online": "routing",
    "pricing": "routing",
    "standard": "routing",
    "priority": "routing",
    "fast": "routing",
    "stable": "routing",
}


def routing_suffix_kind(suffix: str) -> str:
    return _ROUTING_SUFFIX_KINDS.get(str(suffix).lstrip(":"), "custom")


# Keys whose array values look like a model's own named varieties. The names are
# never assumed: whatever the provider lists here is captured verbatim.
_VARIANT_LIST_KEYS = (
    "variants",
    "model_variants",
    "variant_options",
    "reasoning_effort",
    "reasoning_efforts",
    "effort_levels",
    "thinking_levels",
    "quality_levels",
)
# Boolean flags that indicate a named "thinking"/"reasoning" variety exists.
_VARIANT_FLAG_KEYS = ("thinking", "extended_thinking", "reasoning", "is_reasoning_model")
# Recognized reasoning-effort tier names. When a captured variety happens to use
# one of these names and the provider supplied no explicit option patch, we
# attach the provider-neutral effort parameter so the tier is functional. This
# never renames or filters a variety — it only supplies a sensible default patch.
# The names match what providers actually emit (OpenRouter's
# reasoning.supported_efforts uses minimal/low/medium/high/xhigh/max/none).
_REASONING_EFFORTS = {"minimal", "low", "medium", "high", "xhigh", "max", "none"}


def _coerce_variant_params(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def extract_variants(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Capture a model's own named varieties from structured provider metadata.

    A "variant" is any provider-declared named configuration of a model: an
    reasoning-effort tier (low/medium/high), a thinking mode, or any other name
    the provider chooses. Nothing is inferred from the model id or name, and no
    variant list is hardcoded — each entry is normalized to ``{id, label, kind,
    params}`` and stored exactly as captured. ``kind`` classifies the variety
    (reasoning, custom, ...); catalog and routing/serving variants come from
    suffixed sibling model ids and are resolved at sync time, never invented
    here. ``params`` is the free-form option patch applied when selected.
    """

    variants: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(vid: Any, label: Any = "", params: Any = None, kind: str = "custom") -> None:
        key = str(vid or "").strip()
        if not key or key.lower() in seen:
            return
        seen.add(key.lower())
        patch = _coerce_variant_params(params)
        # A variety named like a reasoning-effort tier gets the provider-neutral
        # effort patch so the tier is functional — regardless of its kind.
        if not patch and key.lower() in _REASONING_EFFORTS:
            patch = {"reasoning_effort": key}
        variants.append(
            {
                "id": key,
                "label": str(label or key).strip() or key,
                "kind": kind,
                "params": patch,
            }
        )

    for list_key in _VARIANT_LIST_KEYS:
        value = raw.get(list_key)
        if not isinstance(value, list):
            continue
        kind = "reasoning" if list_key in {"reasoning_effort", "reasoning_efforts", "effort_levels"} else "custom"
        for item in value:
            if isinstance(item, str):
                add(item, item, kind=kind)
            elif isinstance(item, dict):
                vid = item.get("id") or item.get("name") or item.get("slug") or item.get("value")
                label = item.get("label") or item.get("name") or vid
                params = item.get("params") or item.get("options") or item.get("patch") or {}
                if vid:
                    add(vid, label, params, kind=kind)

    for flag_key in _VARIANT_FLAG_KEYS:
        if raw.get(flag_key) is True:
            label = "Thinking" if flag_key in {"thinking", "extended_thinking"} else "Reasoning"
            add(
                "thinking" if flag_key != "reasoning" else "reasoning",
                label,
                {flag_key: True},
                kind="reasoning",
            )

    # OpenRouter nests a model's reasoning tiers under reasoning.supported_efforts
    # (verified against the live /models feed), e.g.
    # {"reasoning": {"supported_efforts": ["high","medium","low"], "default_effort": "medium"}}.
    # Each tier becomes a selectable variety carrying the neutral effort patch.
    reasoning = raw.get("reasoning")
    if isinstance(reasoning, dict):
        for effort in reasoning.get("supported_efforts") or []:
            add(effort, str(effort).capitalize(), kind="reasoning")

    # Anthropic returns effort levels and thinking support under capabilities
    # (verified against the Models API reference), e.g.
    # {"capabilities": {"effort": {"high": {"supported": true}, ...},
    #                   "thinking": {"supported": true, "types": {...}}}}.
    caps = raw.get("capabilities")
    if isinstance(caps, dict):
        effort = caps.get("effort")
        if isinstance(effort, dict):
            for level in ("low", "medium", "high", "xhigh", "max"):
                entry = effort.get(level)
                if isinstance(entry, dict) and entry.get("supported"):
                    add(level, level.capitalize(), kind="reasoning")
        thinking = caps.get("thinking")
        if isinstance(thinking, dict) and thinking.get("supported"):
            add("thinking", "Thinking", {"thinking": True}, kind="reasoning")

    return variants


# ── Normalization ───────────────────────────────────────────────────────────


_RATE_LIMIT_CONTAINERS = (
    "rate_limits",
    "rateLimits",
    "rate_limit",
    "rateLimit",
    "request_limits",
    "requestLimits",
    "quota_limits",
    "quotaLimits",
    "model_metadata",
    "modelMetadata",
    "metadata",
    "limits",
    "quota",
    "quotas",
)
_RPM_KEYS = (
    "rpm",
    "RPM",
    "rpm_limit",
    "rpmLimit",
    "requests_per_minute",
    "requestsPerMinute",
    "max_requests_per_minute",
    "maxRequestsPerMinute",
    "maximum_requests_per_minute",
    "maximumRequestsPerMinute",
    "request_limit_per_minute",
    "requestLimitPerMinute",
    "per_minute",
    "perMinute",
)
_RPD_KEYS = (
    "rpd",
    "RPD",
    "rpd_limit",
    "rpdLimit",
    "requests_per_day",
    "requestsPerDay",
    "max_requests_per_day",
    "maxRequestsPerDay",
    "maximum_requests_per_day",
    "maximumRequestsPerDay",
    "request_limit_per_day",
    "requestLimitPerDay",
    "per_day",
    "perDay",
)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if value > 0 and value.is_integer() else None
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if text.isdigit():
            number = int(text)
            return number if number > 0 else None
    return None


def extract_rate_limits(raw: dict[str, Any]) -> dict[str, int | None] | None:
    """Read explicitly declared model-level RPM/RPD from a provider payload.

    Only unambiguous numeric fields are extracted; tiered or ambiguous payloads
    stay unknown rather than guessing a tier. These values are rotation hints,
    never local rejections.
    """

    if not isinstance(raw, dict):
        return None
    rpm: int | None = None
    rpd: int | None = None

    def _read(mapping: dict[str, Any], *, nested: bool = False) -> None:
        nonlocal rpm, rpd
        for key in _RPM_KEYS:
            if key in mapping and rpm is None:
                rpm = _positive_int(mapping[key])
        for key in _RPD_KEYS:
            if key in mapping and rpd is None:
                rpd = _positive_int(mapping[key])
        # Custom providers often wrap request limits in a `requests` object.
        # Read one explicit level only; deeper or tiered shapes remain unknown
        # rather than risking a false quota hint.
        if not nested:
            for key in ("requests", "request", "request_limits", "requestLimits"):
                child = mapping.get(key)
                if isinstance(child, dict):
                    _read(child, nested=True)

    _read(raw)
    for container in _RATE_LIMIT_CONTAINERS:
        value = raw.get(container)
        if isinstance(value, dict):
            _read(value)
        elif isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
            _read(value[0])
    return {"rpm": rpm, "rpd": rpd} if (rpm is not None or rpd is not None) else None


def normalize_discovered_model(
    provider_key: str, raw: dict[str, Any], *, adapter: str = "generic"
) -> dict[str, Any] | None:
    """Convert one provider model record into our catalog shape.

    Runs the enrichment stage: modalities, parameters, reasoning, endpoints,
    variants, limits, pricing and family — plus the four-state capability
    states with evidence. Raw metadata is always retained verbatim.
    """

    # Provider id keys: OpenAI/Anthropic/Gemini use id/name, Bedrock modelId,
    # IBM watsonx.ai model_id, Azure Foundry ARM name.
    provider_model_id = str(
        raw.get("id")
        or raw.get("modelId")
        or raw.get("model_id")
        or raw.get("name")
        or ""
    ).strip()
    if not provider_model_id:
        return None
    # Gemini prefixes ids with "models/". Keep the provider's own id verbatim
    # in the catalog; adapters strip the prefix when building request URLs.
    input_cost, output_cost = _model_pricing(provider_key, raw)
    input_modalities, output_modalities = extract_modalities(raw)
    family, routing_suffix = extract_family(raw)
    from app.ai.capabilities import effective_capabilities
    from app.ai.provider_docs import apply_documented_spec, documented_spec

    spec = documented_spec(provider_key, provider_model_id)
    states = build_capability_states(provider_key, raw, documented=spec)
    normalized = {
        "provider_key": normalized_provider_key(provider_key),
        "provider_model_id": provider_model_id,
        "display_name": _display_name(raw, provider_model_id),
        "capabilities": effective_capabilities(states),
        "capability_states": states,
        "input_modalities": input_modalities,
        "output_modalities": output_modalities,
        "endpoints": extract_endpoints(raw),
        "reasoning": extract_reasoning(raw),
        "parameters": extract_parameters(raw),
        "variants": extract_variants(raw),
        "family": family,
        "routing_suffix": routing_suffix,
        "metadata": raw,
        "context_window": _context_window(raw),
        "max_output_tokens": _output_limit(raw),
        "rate_limits": extract_rate_limits(raw),
        "input_cost_per_million": input_cost,
        "output_cost_per_million": output_cost,
        "discovery_source": adapter,
    }
    return apply_documented_spec(normalized, spec)


# ── Discovery adapters ──────────────────────────────────────────────────────


class DiscoveryAdapter:
    """Common interface every provider discovery adapter implements.

    Subclasses override :meth:`fetch_raw_models` (pagination, envelopes) and
    :meth:`model_id_key` if needed. Adapters only *discover*: they never write
    to the catalog and never assume a provider exposes a field another one has.
    """

    key = "generic"
    #: Envelope keys to try when locating the model list.
    envelopes: tuple[str, ...] = ("data", "models", "result")
    #: Query parameters sent on every page (e.g. OpenRouter's modality filter).
    default_params: dict[str, Any] = {}
    #: The query key this provider uses for its pagination cursor.
    cursor_param: str = "after_id"

    def url(self, spec: ProviderSpec, base_url: str, discovery_url: str) -> str:
        base = (base_url or spec.base_url).rstrip("/")
        value = (discovery_url or f"{base}{spec.models_path}").strip()
        # A relative discovery URL (e.g. "/models" saved in a provider
        # override) must be resolved against the base URL; httpx rejects
        # schemeless URLs with UnsupportedProtocol.
        if value.startswith("/"):
            value = f"{base}{value}"
        return value

    async def fetch_raw_models(
        self,
        spec: ProviderSpec,
        api_key: str,
        *,
        base_url: str = "",
        discovery_url: str = "",
        client_factory: Any = None,
    ) -> list[dict[str, Any]]:
        """Fetch every raw model entry, following the provider's pagination."""

        if not api_key:
            raise DiscoveryError("An API key is required for model discovery.")
        url = self.url(spec, base_url, discovery_url)
        if not url.startswith(("http://", "https://")):
            raise DiscoveryError("Configured discovery URL must be an http(s) URL.")

        factory = client_factory or httpx.AsyncClient
        collected: list[dict[str, Any]] = []
        params: dict[str, Any] = dict(self.default_params)
        seen_tokens: set[str] = set()
        headers = auth_headers(spec, api_key)
        async with factory(timeout=DISCOVERY_TIMEOUT) as client:
            for _page in range(MAX_PAGES):
                payload = await _get_json(client, url, headers, params, spec.name)
                collected.extend(_model_list_enveloped(payload, self.envelopes))
                if len(collected) >= MAX_MODELS:
                    break
                next_params = _next_page_params(payload, params, self.cursor_param)
                if next_params is None:
                    break
                token = str(next_params.get("pageToken") or next_params.get(self.cursor_param) or "")
                if token and token in seen_tokens:
                    break  # provider echoed a token we already used
                if token:
                    seen_tokens.add(token)
                params = next_params
        return collected

    def model_id_key(self) -> str:
        return "id"


class OpenAICompatibleAdapter(DiscoveryAdapter):
    """OpenAI-shaped /models: one "data" list, no capability metadata.

    Covers OpenAI, Groq, DeepSeek, Fireworks and custom providers (Together is
    handled by :class:`TogetherAdapter` because of its array envelope). These
    endpoints return ids only; capabilities come from registry defaults and
    administrator overrides — the adapter does not invent the rest.
    """

    key = "openai_compatible"
    envelopes = ("data",)
    # OpenAI paginates with "after" (not Anthropic's "after_id").
    cursor_param = "after"


class OpenRouterAdapter(DiscoveryAdapter):
    """OpenRouter: one rich "data" list with context, modalities, pricing,
    supported_parameters, endpoints and reasoning metadata (verified live).

    The default listing only returns text-output models, so ``output_modalities=all``
    is appended to also capture embedding, rerank and image/video-output models
    (verified live: 48 embeddings + 14 rerank models are otherwise hidden).
    """

    key = "openrouter"
    envelopes = ("data",)
    default_params = {"output_modalities": "all"}


class TogetherAdapter(OpenAICompatibleAdapter):
    """Together AI returns a bare top-level JSON array from /v1/models (verified
    against its API reference / OpenAPI), not a ``{data:[...]}`` envelope. The
    base parser already accepts a list payload; this adapter just documents it."""

    key = "together"


class XaiAdapter(DiscoveryAdapter):
    """xAI: official OpenAPI shows a "data" envelope; a live "result" envelope
    has also been observed, so both are accepted (data first)."""

    key = "xai"
    envelopes = ("data", "result")


class GeminiAdapter(DiscoveryAdapter):
    """Gemini: "models" list with pageToken/pageSize pagination (verified
    against the Models API reference)."""

    key = "gemini"
    envelopes = ("models",)

    async def fetch_raw_models(
        self,
        spec: ProviderSpec,
        api_key: str,
        *,
        base_url: str = "",
        discovery_url: str = "",
        client_factory: Any = None,
    ) -> list[dict[str, Any]]:
        factory = client_factory or httpx.AsyncClient
        collected: list[dict[str, Any]] = []
        params: dict[str, Any] = {"pageSize": 1000}
        seen_tokens: set[str] = set()
        headers = auth_headers(spec, api_key)
        url = self.url(spec, base_url, discovery_url)
        async with factory(timeout=DISCOVERY_TIMEOUT) as client:
            for _page in range(MAX_PAGES):
                payload = await _get_json(client, url, headers, params, spec.name)
                collected.extend(_model_list_enveloped(payload, self.envelopes))
                token = payload.get("nextPageToken") if isinstance(payload, dict) else None
                if not token or str(token) in seen_tokens or len(collected) >= MAX_MODELS:
                    break
                seen_tokens.add(str(token))
                params = {**params, "pageToken": token}
        return collected


class AnthropicAdapter(DiscoveryAdapter):
    """Anthropic: "data" list with after_id/limit pagination and has_more
    (verified against the Models API reference). Entries carry the rich
    capabilities object used by the four-state engine."""

    key = "anthropic"
    envelopes = ("data",)

    async def fetch_raw_models(
        self,
        spec: ProviderSpec,
        api_key: str,
        *,
        base_url: str = "",
        discovery_url: str = "",
        client_factory: Any = None,
    ) -> list[dict[str, Any]]:
        factory = client_factory or httpx.AsyncClient
        collected: list[dict[str, Any]] = []
        params: dict[str, Any] = {"limit": 1000}
        seen_ids: set[str] = set()
        headers = auth_headers(spec, api_key)
        url = self.url(spec, base_url, discovery_url)
        async with factory(timeout=DISCOVERY_TIMEOUT) as client:
            for _page in range(MAX_PAGES):
                payload = await _get_json(client, url, headers, params, spec.name)
                items = _model_list_enveloped(payload, self.envelopes)
                collected.extend(items)
                if not (isinstance(payload, dict) and payload.get("has_more")):
                    break
                last_id = payload.get("last_id")
                if not last_id or str(last_id) in seen_ids or len(collected) >= MAX_MODELS:
                    break
                seen_ids.add(str(last_id))
                params = {**params, "after_id": last_id}
        return collected


class GenericAdapter(DiscoveryAdapter):
    """Custom providers: try every known envelope and follow whichever
    pagination token the response carries (pageToken / nextPageToken /
    next_page_token / after_id)."""

    key = "generic"
    # Includes enterprise catalog envelopes: AWS Bedrock "modelSummaries",
    # IBM watsonx.ai "resources", Azure Foundry ARM "value".
    envelopes = ("data", "models", "result", "modelSummaries", "resources", "value")


#: Adapter registry: provider key → adapter. Unknown/custom providers fall
#: back to :class:`GenericAdapter`, so a new provider works without code.
ADAPTERS: dict[str, DiscoveryAdapter] = {
    "openrouter": OpenRouterAdapter(),
    "openai": OpenAICompatibleAdapter(),
    "gemini": GeminiAdapter(),
    "anthropic": AnthropicAdapter(),
    "groq": OpenAICompatibleAdapter(),
    "deepseek": OpenAICompatibleAdapter(),
    "xai": XaiAdapter(),
    "mistral": OpenAICompatibleAdapter(),
    "together": TogetherAdapter(),
    "fireworks": OpenAICompatibleAdapter(),
}
GENERIC_ADAPTER = GenericAdapter()


def adapter_for(provider_key: str) -> DiscoveryAdapter:
    """Resolve the discovery adapter for a provider (generic fallback)."""

    return ADAPTERS.get(normalized_provider_key(provider_key), GENERIC_ADAPTER)


def _model_list_enveloped(payload: Any, envelopes: tuple[str, ...]) -> list[dict[str, Any]]:
    # A bare top-level array is a valid model list (Together AI).
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in envelopes:
        items = payload.get(key)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _next_page_params(
    payload: Any, current: dict[str, Any], cursor_param: str = "after_id"
) -> dict[str, Any] | None:
    """Generic pagination follow-up for adapters without bespoke loops.

    ``cursor_param`` is the query key this provider expects for its cursor
    (Anthropic uses ``after_id``, OpenAI uses ``after``); sending the wrong key
    would silently stop pagination at the first page.
    """
    if not isinstance(payload, dict):
        return None
    token = payload.get("next_page_token") or payload.get("nextPageToken") or payload.get("pageToken")
    if token:
        return {**current, "pageToken": token}
    if payload.get("has_more"):
        last_id = payload.get("last_id")
        if last_id:
            return {**current, cursor_param: last_id}
    return None


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    params: dict[str, Any],
    provider_name: str,
) -> Any:
    try:
        response = await client.get(url, headers=headers, params=params or None)
    except httpx.HTTPError as exc:
        raise DiscoveryError(f"Could not reach {provider_name}: {exc.__class__.__name__}") from exc
    if response.status_code in (401, 403):
        raise DiscoveryError(
            f"{provider_name} rejected the API key (HTTP {response.status_code}).",
            status_code=response.status_code,
        )
    if response.status_code >= 400:
        raise DiscoveryError(
            f"{provider_name} model discovery failed (HTTP {response.status_code}).",
            status_code=response.status_code,
        )
    try:
        return response.json()
    except ValueError as exc:
        raise DiscoveryError(f"{provider_name} returned a non-JSON model list.") from exc


async def discover_models(
    spec: ProviderSpec,
    api_key: str,
    *,
    base_url: str = "",
    discovery_url: str = "",
) -> list[dict[str, Any]]:
    """Fetch and normalize the model list for one provider.

    Convenience wrapper over stages 1–3 (discovery, enrichment, capability
    normalization). The scanner (:mod:`app.ai.scanner`) calls the stages
    individually so it can record a per-stage report; this wrapper keeps the
    simple call site used by the wizard and tests.
    """

    adapter = adapter_for(spec.key)
    raw_models = await adapter.fetch_raw_models(
        spec, api_key, base_url=base_url, discovery_url=discovery_url
    )
    models: list[dict[str, Any]] = []
    for raw in raw_models:
        item = normalize_discovered_model(spec.key, raw, adapter=adapter.key)
        if item is not None:
            models.append(item)
    if not models:
        logger.info("%s discovery returned no models", spec.key)
    return models


def suggest_alias_groups(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Suggest universal groups from *metadata*, never from model names.

    Two physical models are suggested as equivalents only when they advertise
    the same capability set and the same context window. Suggestions are
    advisory: the administrator decides whether to create the mapping.
    """

    buckets: dict[tuple[str, int | None], list[dict[str, Any]]] = {}
    for model in models:
        capabilities = tuple(model.get("capabilities") or [])
        if not capabilities:
            continue
        key = (capabilities, model.get("context_window"))
        buckets.setdefault(key, []).append(model)

    suggestions: list[dict[str, Any]] = []
    for (capabilities, context_window), members in buckets.items():
        providers = {member["provider_key"] for member in members}
        if len(providers) < 2:
            continue
        digest = hashlib.sha256(
            json.dumps(
                {"capabilities": capabilities, "context_window": context_window},
                sort_keys=True,
            ).encode()
        ).hexdigest()[:8]
        label = capabilities[0].split(".")[-1]
        suggestions.append(
            {
                "alias": f"universal-{label}-{digest}",
                "reason": (
                    "Same metadata-derived capabilities and context window "
                    "across multiple providers."
                ),
                "capabilities": list(capabilities),
                "context_window": context_window,
                "models": [
                    {
                        "provider_key": member["provider_key"],
                        "model_id": member.get("model_id") or member.get("provider_model_id") or member.get("id"),
                        "label": member.get("display_name", ""),
                    }
                    for member in members
                ],
            }
        )
    return suggestions
