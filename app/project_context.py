"""Request-scoped project identity shared by database sessions and services.

A project is the isolation boundary for provider accounts, tool permissions and
integration settings. The current project id is stored on each SQLAlchemy
session's ``info`` mapping so existing service functions stay simple while every
query is automatically scoped to the selected project.
"""

from __future__ import annotations

from typing import Any

DEFAULT_PROJECT_ID = "default"

_PROJECT_INFO_KEY = "agentmesh_project_id"


def set_project_id(target: Any, project_id: str) -> str:
    """Attach a project id to a session or request-like object."""

    normalized = (project_id or DEFAULT_PROJECT_ID).strip() or DEFAULT_PROJECT_ID
    info = getattr(target, "info", None)
    if isinstance(info, dict):
        info[_PROJECT_INFO_KEY] = normalized
    else:
        target.agentmesh_project_id = normalized  # type: ignore[attr-defined]
    return normalized


def get_project_id(source: Any) -> str:
    """Return the project id attached to a session, or the default project."""

    info = getattr(source, "info", None)
    if isinstance(info, dict):
        value = info.get(_PROJECT_INFO_KEY)
        if value:
            return str(value)
    value = getattr(source, "agentmesh_project_id", None)
    return str(value) if value else DEFAULT_PROJECT_ID
