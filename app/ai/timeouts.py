"""Configurable timeout policies for extended AI generation lifecycles.

Gemini (and other provider) models can spend several minutes reasoning before
producing visible text, tool calls, or completing a response. AgentMesh must
not treat the absence of visible text as failure, nor terminate long-running
generations with generic short timeouts.

All timeouts are configurable via environment variables with sane defaults for
long-running reasoning models:

* ``AI_CONNECT_TIMEOUT_SECONDS`` — TCP/TLS connection establishment.
* ``AI_HEADERS_TIMEOUT_SECONDS`` — wait for the first HTTP response headers.
* ``AI_FIRST_EVENT_TIMEOUT_SECONDS`` — wait for the first provider event after
  headers arrive (streaming). A reasoning model may take minutes here.
* ``AI_STREAM_INACTIVITY_TIMEOUT_SECONDS`` — max silence between valid
  provider events once streaming has started.
* ``AI_TOTAL_GENERATION_TIMEOUT_SECONDS`` — hard cap on the entire generation
  from dispatch to completion.
* ``AI_TOOL_EXECUTION_TIMEOUT_SECONDS`` — how long to wait for OpenCode to
  return a tool result before treating the cycle as interrupted.
* ``AI_CONTINUATION_TIMEOUT_SECONDS`` — how long to wait for a continuation
  request to produce its next segment.

None of these are "unlimited": every policy has a ceiling so orphaned streams
and hung connections are eventually cleaned up.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import settings


def _env_float(name: str, default: float) -> float:
    """Read a positive float from settings/env, falling back to ``default``."""

    raw = getattr(settings, name, None) or ""
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class GenerationTimeoutPolicy:
    """Timeout policy for one generation lifecycle.

    Every field is in seconds. ``None`` means "use the transport default" for
    that specific sub-policy; a positive number is a hard deadline.
    """

    connect: float = 30.0
    headers: float = 30.0
    first_event: float = 120.0
    inactivity: float = 300.0
    total: float = 900.0
    tool_execution: float = 300.0
    continuation: float = 300.0

    @classmethod
    def from_settings(cls) -> "GenerationTimeoutPolicy":
        return cls(
            connect=_env_float("AI_CONNECT_TIMEOUT_SECONDS", 30.0),
            headers=_env_float("AI_HEADERS_TIMEOUT_SECONDS", 30.0),
            first_event=_env_float("AI_FIRST_EVENT_TIMEOUT_SECONDS", 120.0),
            inactivity=_env_float("AI_STREAM_INACTIVITY_TIMEOUT_SECONDS", 300.0),
            total=_env_float("AI_TOTAL_GENERATION_TIMEOUT_SECONDS", 900.0),
            tool_execution=_env_float("AI_TOOL_EXECUTION_TIMEOUT_SECONDS", 300.0),
            continuation=_env_float("AI_CONTINUATION_TIMEOUT_SECONDS", 300.0),
        )


# Default policy used when no explicit override is supplied.
DEFAULT_TIMEOUT_POLICY = GenerationTimeoutPolicy.from_settings()

__all__ = ["GenerationTimeoutPolicy", "DEFAULT_TIMEOUT_POLICY"]
