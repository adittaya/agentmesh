"""Live model discovery against the real provider APIs.

No model list is hard-coded. Every entry returned here comes from a provider's
own ``/models`` response, and capability data comes from structured fields in
that response. Failures are reported to the caller so the admin UI can show a
clear error instead of silently serving a demo catalogue.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

import httpx

from app.ai.capabilities import classify_capabilities
from app.ai.registry import ProviderSpec, normalized_provider_key

logger = logging.getLogger(__name__)

DISCOVERY_TIMEOUT = 20.0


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


def _model_list(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    # OpenAI/Anthropic/OpenRouter/Groq/DeepSeek use "data", Gemini uses
    # "models", and xAI's ListModelsResponse uses "result".
    for key in ("data", "models", "result"):
        items = payload.get(key)
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _context_window(raw: dict[str, Any]) -> int | None:
    # Field names verified per provider: OpenRouter uses context_length,
    # Gemini inputTokenLimit, Anthropic max_input_tokens (0 means unknown),
    # and xAI max_context_length.
    for key in (
        "context_length",
        "inputTokenLimit",
        "context_window",
        "maxContextLength",
        "max_input_tokens",
        "max_context_length",
    ):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value)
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


def _display_name(raw: dict[str, Any], model_id: str) -> str:
    for key in ("displayName", "display_name", "name", "title"):
        value = raw.get(key)
        if isinstance(value, str) and value.strip() and value.strip() != model_id:
            return value.strip()
    return model_id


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
    variant list is hardcoded — each entry is normalized to ``{id, label,
    params}`` and stored exactly as captured. ``params`` is the free-form option
    patch applied when that variant is selected.
    """

    variants: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(vid: Any, label: Any = "", params: Any = None) -> None:
        key = str(vid or "").strip()
        if not key or key.lower() in seen:
            return
        seen.add(key.lower())
        patch = _coerce_variant_params(params)
        if not patch and key.lower() in _REASONING_EFFORTS:
            patch = {"reasoning_effort": key}
        variants.append(
            {
                "id": key,
                "label": str(label or key).strip() or key,
                "params": patch,
            }
        )

    for list_key in _VARIANT_LIST_KEYS:
        value = raw.get(list_key)
        if not isinstance(value, list):
            continue
        for item in value:
            if isinstance(item, str):
                add(item, item)
            elif isinstance(item, dict):
                vid = item.get("id") or item.get("name") or item.get("slug") or item.get("value")
                label = item.get("label") or item.get("name") or vid
                params = item.get("params") or item.get("options") or item.get("patch") or {}
                if vid:
                    add(vid, label, params)

    for flag_key in _VARIANT_FLAG_KEYS:
        if raw.get(flag_key) is True:
            label = "Thinking" if flag_key in {"thinking", "extended_thinking"} else "Reasoning"
            add("thinking" if flag_key != "reasoning" else "reasoning", label, {flag_key: True})

    # OpenRouter nests a model's reasoning tiers under reasoning.supported_efforts
    # (verified against the live /models feed), e.g.
    # {"reasoning": {"supported_efforts": ["high","medium","low"], "default_effort": "medium"}}.
    # Each tier becomes a selectable variety carrying the neutral effort patch.
    reasoning = raw.get("reasoning")
    if isinstance(reasoning, dict):
        for effort in reasoning.get("supported_efforts") or []:
            add(effort, str(effort).capitalize())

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
                    add(level, level.capitalize())
        thinking = caps.get("thinking")
        if isinstance(thinking, dict) and thinking.get("supported"):
            add("thinking", "Thinking", {"thinking": True})

    return variants


def normalize_discovered_model(
    provider_key: str, raw: dict[str, Any]
) -> dict[str, Any] | None:
    """Convert one provider model record into our catalog shape."""

    provider_model_id = str(raw.get("id") or raw.get("name") or "").strip()
    if not provider_model_id:
        return None
    # Gemini prefixes ids with "models/". Keep the provider's own id verbatim
    # in the catalog; adapters strip the prefix when building request URLs.
    input_cost, output_cost = _pricing(raw)
    return {
        "provider_key": normalized_provider_key(provider_key),
        "provider_model_id": provider_model_id,
        "display_name": _display_name(raw, provider_model_id),
        "capabilities": classify_capabilities(provider_key, raw),
        "variants": extract_variants(raw),
        "metadata": raw,
        "context_window": _context_window(raw),
        "input_cost_per_million": input_cost,
        "output_cost_per_million": output_cost,
    }


async def discover_models(
    spec: ProviderSpec,
    api_key: str,
    *,
    base_url: str = "",
    discovery_url: str = "",
) -> list[dict[str, Any]]:
    """Fetch and normalize the model list for one provider."""

    if not api_key:
        raise DiscoveryError("An API key is required for model discovery.")
    base = (base_url or spec.base_url).rstrip("/")
    url = (discovery_url or f"{base}{spec.models_path}").strip()
    if not url.startswith(("http://", "https://")):
        raise DiscoveryError("Configured discovery URL must be an http(s) URL.")
    try:
        async with httpx.AsyncClient(timeout=DISCOVERY_TIMEOUT) as client:
            response = await client.get(url, headers=auth_headers(spec, api_key))
    except httpx.HTTPError as exc:
        raise DiscoveryError(f"Could not reach {spec.name}: {exc.__class__.__name__}") from exc
    if response.status_code in (401, 403):
        raise DiscoveryError(
            f"{spec.name} rejected the API key (HTTP {response.status_code}).",
            status_code=response.status_code,
        )
    if response.status_code >= 400:
        raise DiscoveryError(
            f"{spec.name} model discovery failed (HTTP {response.status_code}).",
            status_code=response.status_code,
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise DiscoveryError(f"{spec.name} returned a non-JSON model list.") from exc
    models: list[dict[str, Any]] = []
    for raw in _model_list(payload):
        item = normalize_discovered_model(spec.key, raw)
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
