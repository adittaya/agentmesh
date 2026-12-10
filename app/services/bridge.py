"""Retired CodeSandbox bridge stub.

The Node bridge that held long-lived CodeSandbox SDK sessions was removed
after CodeSandbox ended free VM credits (Sep 2026) and Google Colab MCP
became the sandbox system. This stub keeps the ``BridgeClient`` interface
so legacy REST/dashboard/package code paths fail with a clear, actionable
error instead of connection failures. New sandbox MCP tools are backed by
Colab (see ``app/routers/mcp_public.py``); use the ``colab_*`` tools.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from app.exceptions import BridgeRetiredError

RETIRED_MESSAGE = (
    "CodeSandbox bridge retired: AgentMesh sandboxes now run on Google Colab. "
    "Use the colab_* tools on /Collab/MCP (colab_start_runtime, "
    "colab_create_session, colab_execute_code, colab_upload_file, "
    "colab_download_file) instead of sandbox_* tools."
)


def _retired(*_args: Any, **_kwargs: Any) -> Any:
    raise BridgeRetiredError(RETIRED_MESSAGE)


class BridgeClient:
    """No-op stand-in for the removed Node bridge client."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> BridgeClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        return None

    async def health(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "retired",
            "mock": False,
            "active_sessions": 0,
            "max_sessions": 0,
            "version": "retired",
            "uptime_seconds": 0,
        }

    # Legacy bridge operations used by REST/dashboard/package code paths.
    run = _retired
    write_file = _retired
    read_file = _retired
    specs = _retired
    status = _retired
    resume = _retired
    hibernate = _retired
    create_sandbox = _retired
    list_sandboxes = _retired

    def __getattr__(self, name: str) -> Any:
        async def _unknown(*_args: Any, **_kwargs: Any) -> Any:
            raise BridgeRetiredError(RETIRED_MESSAGE)

        return _unknown


def get_bridge_client(request: Request) -> BridgeClient:
    """FastAPI dependency returning the lifespan-managed bridge client."""

    return request.app.state.bridge
