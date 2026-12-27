"""Context-aware request management for the AI gateway.

Tracks estimated input tokens and provider-reported usage against each model's
configured context window, detects requests approaching configurable warning
thresholds, and surfaces context/token consumption to the dashboard.

OpenCode remains responsible for its own conversation compaction. AgentMesh
only observes and warns — it never silently discards conversation history or
rewrites user prompts/tool results.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.ai import limits
from app.ai.models import AIModel

# Default fraction of the context window at which to warn. Configurable per
# deployment via settings if desired.
DEFAULT_WARNING_THRESHOLD = 0.80
DEFAULT_CRITICAL_THRESHOLD = 0.95


@dataclass(frozen=True)
class ContextAssessment:
    """Result of assessing a request against its model's context window."""

    model_id: str
    context_window: int | None
    estimated_input_tokens: int
    estimated_output_tokens: int
    estimated_total_tokens: int
    remaining_tokens: int | None
    usage_fraction: float | None
    warning_threshold: float
    critical_threshold: float
    approaching_limit: bool
    at_critical: bool
    exceeds_window: bool


def estimate_context(
    model: AIModel | None,
    payload: dict[str, Any] | None,
    *,
    warning_threshold: float = DEFAULT_WARNING_THRESHOLD,
    critical_threshold: float = DEFAULT_CRITICAL_THRESHOLD,
    max_output_tokens: int | None = None,
) -> ContextAssessment:
    """Assess a request's estimated token usage against the model's context.

    ``max_output_tokens``, when provided, reserves room for the expected
    generation so the assessment reflects total (input + output) pressure
    rather than input alone.
    """

    payload = payload or {}
    estimated_input = limits.estimate_tokens(payload)
    estimated_output = max(0, int(max_output_tokens or 0))
    estimated_total = estimated_input + estimated_output

    context_window = model.context_window if model else None
    warning_threshold = max(0.0, min(1.0, float(warning_threshold)))
    critical_threshold = max(0.0, min(1.0, float(critical_threshold)))

    if context_window is None or context_window <= 0:
        return ContextAssessment(
            model_id=model.provider_model_id if model else "",
            context_window=None,
            estimated_input_tokens=estimated_input,
            estimated_output_tokens=estimated_output,
            estimated_total_tokens=estimated_total,
            remaining_tokens=None,
            usage_fraction=None,
            warning_threshold=warning_threshold,
            critical_threshold=critical_threshold,
            approaching_limit=False,
            at_critical=False,
            exceeds_window=False,
        )

    remaining = max(0, context_window - estimated_total)
    fraction = estimated_total / context_window
    approaching = fraction >= warning_threshold
    critical = fraction >= critical_threshold
    exceeds = estimated_total > context_window

    return ContextAssessment(
        model_id=model.provider_model_id if model else "",
        context_window=context_window,
        estimated_input_tokens=estimated_input,
        estimated_output_tokens=estimated_output,
        estimated_total_tokens=estimated_total,
        remaining_tokens=remaining,
        usage_fraction=fraction,
        warning_threshold=warning_threshold,
        critical_threshold=critical_threshold,
        approaching_limit=approaching,
        at_critical=critical,
        exceeds_window=exceeds,
    )


def context_view(model: AIModel | None, assessment: ContextAssessment) -> dict[str, Any]:
    """A JSON-serializable view for dashboard/API exposure. Never exposes keys."""

    return {
        "model_id": assessment.model_id,
        "context_window": assessment.context_window,
        "estimated_input_tokens": assessment.estimated_input_tokens,
        "estimated_output_tokens": assessment.estimated_output_tokens,
        "estimated_total_tokens": assessment.estimated_total_tokens,
        "remaining_tokens": assessment.remaining_tokens,
        "usage_fraction": (
            round(assessment.usage_fraction, 4) if assessment.usage_fraction is not None else None
        ),
        "approaching_limit": assessment.approaching_limit,
        "at_critical": assessment.at_critical,
        "exceeds_window": assessment.exceeds_window,
        "warning_threshold": assessment.warning_threshold,
        "critical_threshold": assessment.critical_threshold,
        "has_reported_context": model is not None and model.context_window is not None,
    }
