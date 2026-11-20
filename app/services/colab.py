"""Google Colab MCP integration helpers.

This module provides server-side access to Google's official Colab MCP API
(`https://colaboratory.googleapis.com/mcp`) using credentials stored in the
AgentMesh integration registry. No provider credentials are exposed to MCP
clients.

Note: Actual runtime availability, GPU capacity, and execution depend on the
configured Google/Colab account, subscription, quota, and Colab service state.
AgentMesh does not simulate Colab runtimes.
"""

from __future__ import annotations

from typing import Any

from app.exceptions import AppError
from app.models import Integration
from app.services.mcp_gateway import call_mcp_http, load_config, require_enabled

COLAB_MCP_URL = "https://colaboratory.googleapis.com/mcp"
DEFAULT_TIMEOUT = 60.0


class ColabNotConfigured(AppError):
    status_code = 409
    code = "colab_not_configured"


def require_colab_ready(integration: Integration | None) -> dict[str, Any]:
    integration = require_enabled(integration, "Google Colab")
    config = load_config(integration)
    token = ""
    for key in ("access_token", "bearer_token"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip()
            break
    if not token:
        raise ColabNotConfigured(
            "Google Colab integration is not authorized. Add server-side Colab/Google credentials in MCP Connections (Integration configuration).",
            details={"required_config": ["access_token or bearer_token"]},
        )
    return config


async def call_colab_mcp(
    integration: Integration,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Call a Colab MCP tool via the official MCP HTTP endpoint."""

    require_colab_ready(integration)
    return await call_mcp_http(
        integration,
        tool_name,
        arguments,
        default_endpoint=COLAB_MCP_URL,
        timeout=timeout,
    )
