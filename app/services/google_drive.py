"""Google Drive MCP integration helpers.

This module provides server-side access to Google's official Drive MCP API
(``https://drivemcp.googleapis.com/mcp/v1``, Developer Preview) using the
project's active website-managed Google connection — the same encrypted
credential used by the Colab bridge — or legacy encrypted integration config.
No provider credentials are exposed to MCP clients.

Google requires the ``drive.readonly`` and ``drive.file`` OAuth scopes, the
Drive API and Drive MCP API enabled in the Google Cloud project, and an
agent-enabled OAuth client. See the Connected accounts setup instructions.
"""

from __future__ import annotations

from typing import Any

from app.exceptions import AppError
from app.models import Integration
from app.services.mcp_gateway import call_mcp_http, load_config, require_enabled

DRIVE_MCP_URL = "https://drivemcp.googleapis.com/mcp/v1"
DEFAULT_TIMEOUT = 60.0
FILE_TIMEOUT = 120.0

# Canonical tools currently exposed by the official Drive MCP endpoint.
CANONICAL_TOOLS = (
    "search_files",
    "list_recent_files",
    "get_file_metadata",
    "get_file_permissions",
    "read_file_content",
    "download_file_content",
    "create_file",
    "copy_file",
)

# Website-facing tool names are prefixed so they cannot collide with other
# integrations in the all-in-one /MCP router. They map 1:1 onto the canonical
# upstream names and are the names used by the per-tool permission controls.
DRIVE_TOOL_ALIASES = {f"drive_{name}": name for name in CANONICAL_TOOLS}

SUPPORTED_TOOLS = frozenset(CANONICAL_TOOLS) | frozenset(DRIVE_TOOL_ALIASES)

# Tools that transfer file content get the longer file-transfer timeout.
_FILE_TOOLS = frozenset(
    {"read_file_content", "download_file_content", "create_file", "copy_file"}
)


def drive_catalog_tools() -> list[dict[str, Any]]:
    """Tool catalog for the integration registry and public tools/list."""

    descriptions = {
        "search_files": "Search Drive files with a structured query (title, fullText, mimeType, owner, ...).",
        "list_recent_files": "List recent Drive files sorted by recency or last modification.",
        "get_file_metadata": "Get metadata for a Drive file by file ID.",
        "get_file_permissions": "List the sharing permissions of a Drive file.",
        "read_file_content": "Read a Drive file's content as text.",
        "download_file_content": "Download a Drive file's content.",
        "create_file": "Create a new file in Drive.",
        "copy_file": "Copy an existing Drive file.",
    }
    return [
        {"name": f"drive_{name}", "description": descriptions[name]}
        for name in CANONICAL_TOOLS
    ]


class DriveNotConfigured(AppError):
    status_code = 409
    code = "drive_not_configured"


def require_drive_ready(integration: Integration | None) -> dict[str, Any]:
    integration = require_enabled(integration, "Google Drive")
    config = load_config(integration)
    token = ""
    for key in ("access_token", "bearer_token"):
        value = config.get(key)
        if isinstance(value, str) and value.strip():
            token = value.strip()
            break
    if not token:
        raise DriveNotConfigured(
            "Google Drive integration is not authorized. Add a Google account in "
            "Connected accounts or configure server-side credentials in MCP Connections.",
            details={"required_config": ["access_token or bearer_token"]},
        )
    return config


async def call_drive_mcp(
    integration: Integration,
    tool_name: str,
    arguments: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Call a Drive MCP tool via the official MCP HTTP endpoint."""

    require_drive_ready(integration)
    return await call_mcp_http(
        integration,
        tool_name,
        arguments,
        default_endpoint=DRIVE_MCP_URL,
        timeout=timeout,
        accept_header="application/json, text/event-stream",
    )


async def call_google_drive_tool(
    integration: Integration, tool_name: str, arguments: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Dispatch a website/agent tool name to the official Drive MCP tool.

    Prefixed website names (``drive_search_files``) and canonical upstream
    names (``search_files``) are both accepted; the upstream call always uses
    the canonical name.
    """

    if tool_name not in SUPPORTED_TOOLS:
        raise AppError(f"Unknown Drive tool: {tool_name}", status_code=404, code="drive_tool_unknown")
    canonical = DRIVE_TOOL_ALIASES.get(tool_name, tool_name)
    timeout = FILE_TIMEOUT if canonical in _FILE_TOOLS else DEFAULT_TIMEOUT
    return await call_drive_mcp(integration, canonical, dict(arguments or {}), timeout=timeout)
