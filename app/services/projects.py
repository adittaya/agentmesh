"""Project workspace management and per-project seeding."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import AppError
from app.models import (
    AgentFile,
    ApiKey,
    Integration,
    OAuthClientConfig,
    PackagePlan,
    Project,
    ProviderConnection,
    SandboxProfile,
    TaskRun,
    ToolPermission,
    utcnow,
)
from app.project_context import DEFAULT_PROJECT_ID, get_project_id, set_project_id
from app.services.accounts import ensure_tool_permissions
from app.services.integrations import ensure_builtin_integrations

logger = logging.getLogger(__name__)

RESERVED_PROJECT_IDS = {
    "api",
    "static",
    "docs",
    "healthz",
    "auth",
    "dashboard",
    "signup",
    "login",
    "account",
    "mcp",
    "universal-mcp",
    "keys",
    "files",
    "integrations",
    "connections",
    "developer",
    "security",
    "colab",
    "agent-guide",
    "agent.md",
    "projects",
}


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return cleaned[:48] or uuid.uuid4().hex[:8]


async def list_projects(db: AsyncSession) -> list[Project]:
    result = await db.execute(
        select(Project).order_by(Project.is_default.desc(), Project.name)
    )
    return list(result.scalars().all())


async def get_project(db: AsyncSession, project_id: str) -> Project | None:
    return await db.get(Project, project_id)


async def ensure_default_project(db: AsyncSession) -> Project:
    project = await get_project(db, DEFAULT_PROJECT_ID)
    if project is not None:
        return project
    project = Project(
        id=DEFAULT_PROJECT_ID,
        name="Default",
        description="The original AgentMesh workspace.",
        is_default=True,
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project


async def seed_project_records(db: AsyncSession, project_id: str) -> None:
    """Create this project's integration registry and tool permission rows."""

    previous = get_project_id(db)
    try:
        set_project_id(db, project_id)
        await ensure_builtin_integrations(db)
        await ensure_tool_permissions(db)
    finally:
        set_project_id(db, previous)


async def create_project(db: AsyncSession, name: str, requested_id: str = "") -> Project:
    name = name.strip()
    if not name:
        raise AppError("Project name is required.", status_code=400, code="project_name_required")
    if len(name) > 120:
        raise AppError("Project name is too long.", status_code=400, code="project_name_too_long")

    base = _slugify(requested_id or name)
    if base in RESERVED_PROJECT_IDS:
        raise AppError("That project ID is reserved. Choose another one.", status_code=400, code="reserved_project_id")
    project_id = base
    suffix = 2
    while await get_project(db, project_id) is not None:
        tail = f"-{suffix}"
        project_id = f"{base[: 64 - len(tail)]}{tail}"
        suffix += 1

    project = Project(
        id=project_id,
        name=name,
        description="",
        is_default=False,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    await seed_project_records(db, project.id)
    return project


async def rename_project(db: AsyncSession, project_id: str, name: str) -> Project | None:
    project = await get_project(db, project_id)
    if project is None:
        return None
    name = name.strip()
    if not name or len(name) > 120:
        raise AppError("Enter a project name of 1-120 characters.", status_code=400, code="invalid_project_name")
    project.name = name
    project.updated_at = utcnow()
    await db.commit()
    await db.refresh(project)
    return project


async def delete_project(db: AsyncSession, project_id: str) -> bool:
    if project_id == DEFAULT_PROJECT_ID:
        raise AppError("The default project cannot be deleted.", status_code=400, code="default_project_locked")
    project = await get_project(db, project_id)
    if project is None:
        return False

    # Remove stored bytes first (S3/Supabase/local), then the remaining rows.
    # A plain SQL delete would orphan every uploaded file in object storage.
    # Delete bytes concurrently (bounded) and metadata with one bulk DELETE
    # instead of one round trip plus one ORM delete per file.
    from app.services.files import delete_stored_file

    stored_names = list(
        (
            await db.scalars(
                select(AgentFile.stored_name).where(AgentFile.project_id == project_id)
            )
        ).all()
    )
    if stored_names:
        semaphore = asyncio.Semaphore(10)

        async def _remove_stored(name: str) -> Any:
            async with semaphore:
                return await delete_stored_file(name)

        results = await asyncio.gather(
            *(_remove_stored(name) for name in stored_names),
            return_exceptions=True,
        )
        for name, result in zip(stored_names, results):
            if isinstance(result, Exception):
                logger.warning("Could not remove agent file %s: %s", name, result)

    for model in (
        AgentFile,
        TaskRun,
        ApiKey,
        SandboxProfile,
        ProviderConnection,
        ToolPermission,
        Integration,
        OAuthClientConfig,
        PackagePlan,
    ):
        await db.execute(delete(model).where(model.project_id == project_id))
    await db.delete(project)
    await db.commit()
    return True


def project_public(project: Project) -> dict[str, Any]:
    return {
        "id": project.id,
        "name": project.name,
        "description": project.description,
        "is_default": bool(project.is_default),
        "created_at": project.created_at.isoformat() if project.created_at else None,
    }
