"""Regression tests: tools/list must advertise flat, explicit argument schemas.

Strict MCP clients (Gemini function calling in particular) ignore a tool whose
``inputSchema`` has no ``properties``/``required``. The historical AgentMesh
behaviour advertised ``{"type": "object", "additionalProperties": true}`` for
every tool, so clients could only send ``{}`` and upstream rejected the call
with "missing required parameter: owner" (GitHub) or "invalid argument"
(Colab Sandbox).
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.services.integrations import BUILTIN_INTEGRATIONS
from app.services.tool_schemas import GENERIC_SCHEMA, input_schema

# Keywords that some MCP registries strip from function declarations.
_FLAT_FORBIDDEN = {"$ref", "anyOf", "oneOf", "allOf", "$defs", "definitions"}


def _all_registered_tools() -> list[tuple[str, str]]:
    return [
        (str(integration["key"]), str(item["name"]))
        for integration in BUILTIN_INTEGRATIONS
        for item in integration.get("tools", [])
        if isinstance(item, dict) and item.get("name")
    ]


def test_every_catalogued_tool_has_an_explicit_schema() -> None:
    missing: list[str] = []
    for integration_key, tool_name in _all_registered_tools():
        schema = input_schema(integration_key, tool_name)
        if schema == GENERIC_SCHEMA or "properties" not in schema:
            missing.append(f"{integration_key}/{tool_name}")
    assert not missing, f"tools without explicit inputSchema: {missing}"


def test_schemas_are_flat_objects_without_unions() -> None:
    offenders: list[str] = []
    for integration_key, tool_name in _all_registered_tools():
        schema = input_schema(integration_key, tool_name)

        def walk(node: Any, path: str) -> None:
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in _FLAT_FORBIDDEN:
                        offenders.append(f"{integration_key}/{tool_name}: {path}.{key}")
                    walk(value, f"{path}.{key}")
            elif isinstance(node, list):
                for index, value in enumerate(node):
                    walk(value, f"{path}[{index}]")

        walk(schema, "")
        assert schema.get("type") == "object", (integration_key, tool_name)
        assert isinstance(schema.get("properties"), dict), (integration_key, tool_name)
    assert not offenders, offenders


@pytest.mark.parametrize(
    "integration_key,tool_name,required",
    [
        ("github_mcp", "create_or_update_file", ["owner", "repo", "path", "content", "message", "branch"]),
        ("github_mcp", "push_files", ["owner", "repo", "branch", "files", "message"]),
        ("google_drive", "drive_create_file", ["title"]),
        ("google_drive", "drive_read_file_content", ["fileId"]),
    ],
)
def test_key_write_and_read_tools_have_required_fields(
    integration_key: str, tool_name: str, required: list[str]
) -> None:
    schema = input_schema(integration_key, tool_name)
    assert schema.get("required") == required
    assert set(required) <= set(schema["properties"])


def test_unknown_tool_falls_back_to_permissive_schema() -> None:
    assert input_schema("github_mcp", "not_a_real_tool") == GENERIC_SCHEMA


def test_tools_list_returns_explicit_schemas(client: TestClient) -> None:
    """End-to-end: every advertised tool in tools/list has declared properties."""
    for path in ("/GitHub/MCP", "/Drive/MCP", "/Collab/MCP", "/Sandbox/MCP", "/Package/MCP", "/MCP"):
        response = client.post(path, json={"jsonrpc": "2.0", "method": "tools/list", "id": 1})
        assert response.status_code == 200, path
        payload = response.json()
        if "error" in payload:
            # Disabled/not configured endpoints are gated; nothing to inspect.
            assert payload["error"]["code"] == -32001
            continue
        for tool in payload["result"]["tools"]:
            schema = tool.get("inputSchema", {})
            assert schema.get("type") == "object", (path, tool["name"])
            assert isinstance(schema.get("properties"), dict), (path, tool["name"])
            assert not (_FLAT_FORBIDDEN & _walk_keys(schema)), (path, tool["name"])


def _walk_keys(node: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            keys.add(key)
            keys |= _walk_keys(value)
    elif isinstance(node, list):
        for value in node:
            keys |= _walk_keys(value)
    return keys
