"""Provider-derived serving configuration for model profiles.

A profile serves what the provider actually declares for its model: every
detected capability, input/output modality, API operation, request parameter,
listed variant, reasoning setting and native context/output limit. Nothing is
invented and nothing is narrowed to a single use case — a use case is a label
for discovery, not a restriction on what the profile will serve.

The resolved configuration is stored in ``AIModelProfile.config_json`` (no
schema change). Fields the provider did not report are recorded as
``unreported`` so the UI can say "not reported" rather than guessing.
"""

from __future__ import annotations

from typing import Any

SERVING_MODES = ("provider_all", "custom")

# Human labels for the provider-reported fields surfaced on step 5 and on the
# profile detail page. Absence of a field means the provider said nothing.
SERVING_FIELDS: tuple[tuple[str, str], ...] = (
    ("capabilities", "Capabilities"),
    ("capability_states", "Capability evidence"),
    ("input_modalities", "Input modalities"),
    ("output_modalities", "Output modalities"),
    ("endpoints", "API operations"),
    ("parameters", "Supported parameters"),
    ("variants", "Model variants"),
    ("reasoning", "Reasoning"),
    ("context_window", "Context window"),
    ("max_output_tokens", "Max output tokens"),
    ("input_cost_per_million", "Input pricing"),
    ("output_cost_per_million", "Output pricing"),
    ("family", "Model family"),
)


def _reported_fields(config: dict[str, Any]) -> tuple[list[str], list[str]]:
    reported: list[str] = []
    unreported: list[str] = []
    for key, label in SERVING_FIELDS:
        value = config.get(key)
        present = bool(value) if isinstance(value, (list, dict, str)) else value is not None
        (reported if present else unreported).append(label)
    if config.get("documented"):
        reported.append("Official documentation")
    return reported, unreported


def provider_serving_config(model: dict[str, Any]) -> dict[str, Any]:
    """Build the full serving configuration from a provider-discovered model.

    ``mode="provider_all"`` means serve everything the provider reported, with
    flexible (native) context and no pinned output cap or artificial limit.
    """

    config: dict[str, Any] = {
        "mode": "provider_all",
        "capabilities": list(model.get("capabilities") or []),
        "capability_states": dict(model.get("capability_states") or {}),
        "input_modalities": list(model.get("input_modalities") or []),
        "output_modalities": list(model.get("output_modalities") or []),
        "endpoints": list(model.get("endpoints") or []),
        "parameters": list(model.get("parameters") or []),
        "variants": list(model.get("variants") or []),
        "reasoning": dict(model.get("reasoning") or {}),
        "context_window": model.get("context_window"),
        "max_output_tokens": model.get("max_output_tokens"),
        "input_cost_per_million": model.get("input_cost_per_million"),
        "output_cost_per_million": model.get("output_cost_per_million"),
        "family": model.get("family") or "",
        "routing_suffix": model.get("routing_suffix") or "",
        "source": model.get("source") or "",
        "discovered_at": model.get("discovered_at"),
        # Verbatim provider payload preserves every declared field — including
        # future provider fields our normalizer does not know about yet.
        "provider_data": dict(model.get("metadata") or {}),
        # Curated, source-tagged official documentation for details the
        # provider's /models payload does not expose (reasoning levels and
        # defaults, native parameter names, explicit unsupported capabilities,
        # modalities, pricing tiers, consumption options, long decode limits).
        "documented": dict(model.get("documented") or {}),
        "overrides": {},
    }
    config["reported"], config["unreported"] = _reported_fields(config)
    return config


def resolve_serving_config(
    model: dict[str, Any],
    *,
    mode: str = "provider_all",
    use_case: str = "",
    variant: str = "",
    context_mode: str = "flexible",
    context_window: int | None = None,
    max_output_tokens: int | None = None,
) -> dict[str, Any]:
    """Return the provider's full serving configuration with any overrides.

    Even in ``custom`` mode the provider-declared capabilities, modalities,
    operations and parameters stay intact; only the explicitly chosen fields
    are recorded under ``overrides``. This guarantees a profile never silently
    loses part of what the provider provides.
    """

    config = provider_serving_config(model)
    normalized_mode = mode if mode in SERVING_MODES else "provider_all"
    config["mode"] = normalized_mode
    if normalized_mode == "custom":
        overrides: dict[str, Any] = {}
        if use_case:
            overrides["use_case"] = use_case
        if variant:
            overrides["variant"] = variant
        if context_mode == "custom" and context_window:
            overrides["context_mode"] = "custom"
            overrides["context_window"] = int(context_window)
        else:
            overrides["context_mode"] = "flexible"
        if max_output_tokens and max_output_tokens > 0:
            overrides["max_output_tokens"] = int(max_output_tokens)
        config["overrides"] = overrides
    return config
