"""GitHub MCP integration helper (server-side authorized)."""

from __future__ import annotations

from typing import Any

from app.models import Integration
from app.services.mcp_gateway import call_mcp_http, load_config, require_enabled

GITHUB_MCP_ENDPOINT = "https://api.githubcopilot.com/mcp/"


def require_github_ready(integration: Integration | None) -> Integration:
    integration = require_enabled(integration, "GitHub MCP")
    config = load_config(integration)
    token = ""
    for key in ("access_token", "token", "bearer_token"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip()
            break
    if not token:
        from app.services.mcp_gateway import IntegrationNotReady
        raise IntegrationNotReady(
            "GitHub MCP integration is not authorized. Configure a server-side GitHub token in MCP Connections.",
            details={"required_config": ["access_token (or token/bearer_token)", "optional endpoint override"]},
        )
    return integration


async def call_github_mcp(
    integration: Integration,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
) -> dict[str, Any]:
    require_github_ready(integration)
    return await call_mcp_http(
        integration,
        tool_name,
        arguments,
        default_endpoint=GITHUB_MCP_ENDPOINT,
        timeout=60.0,
        accept_header="application/json, text/event-stream",
        default_headers={"X-MCP-Toolsets": "all"},
    )
