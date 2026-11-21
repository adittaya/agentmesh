"""Session-authenticated management pages for advanced workspaces."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features.packages import service as package_service
from app.models import SandboxProfile, TaskRun
from app.project_context import get_project_id
from app.security import require_site_auth
from app.services.accounts import list_connections, list_tool_permissions
from app.services.github_catalog import GITHUB_TOOLSETS, github_catalog_tools
from app.services.integrations import (
    get_integration,
    integration_public,
    list_integrations,
    mask_config,
)
from app.services.mcp_gateway import load_config
from app.templating import render

router = APIRouter(
    include_in_schema=False,
    dependencies=[Depends(require_site_auth)],
)
DbDep = Annotated[AsyncSession, Depends(get_db)]


async def _profiles(db: AsyncSession) -> list[SandboxProfile]:
    return list(
        (
            await db.scalars(
                select(SandboxProfile)
                .where(SandboxProfile.project_id == get_project_id(db))
                .order_by(SandboxProfile.name)
            )
        ).all()
    )


async def _task_counts(db: AsyncSession) -> dict[str, int]:
    rows = (
        await db.execute(
            select(TaskRun.sandbox_id, func.count(TaskRun.id))
            .where(
                TaskRun.project_id == get_project_id(db),
                TaskRun.status.in_(["queued", "running"]),
            )
            .group_by(TaskRun.sandbox_id)
        )
    ).all()
    return {row[0]: int(row[1]) for row in rows}


async def _integration_map(db: AsyncSession) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in [integration_public(row) for row in await list_integrations(db)]}


@router.get("/sandboxes")
async def sandboxes_page(request: Request, db: DbDep) -> Any:
    profiles = await _profiles(db)
    recent = list(
        (
            await db.scalars(
                select(TaskRun)
                .where(TaskRun.project_id == get_project_id(db))
                .order_by(desc(TaskRun.created_at))
                .limit(8)
            )
        ).all()
    )
    return render(
        request,
        "sandboxes.html",
        profiles=profiles,
        active_counts=await _task_counts(db),
        recent_tasks=recent,
        integrations=await _integration_map(db),
        current_page="sandboxes",
    )


@router.get("/orchestration")
async def orchestration_page(request: Request, db: DbDep) -> Any:
    return render(
        request,
        "orchestration.html",
        profiles=await _profiles(db),
        active_counts=await _task_counts(db),
        integrations=await _integration_map(db),
        current_page="orchestration",
    )


@router.get("/github")
async def github_page(request: Request, db: DbDep) -> Any:
    permissions = (await list_tool_permissions(db)).get("github_mcp", {})
    catalog = github_catalog_tools()
    toolsets = {item["key"]: dict(item, label=item["label"]) for item in GITHUB_TOOLSETS}
    toolsets.setdefault("legacy", {"key": "legacy", "label": "Legacy aliases", "tools": {}})
    toolsets.setdefault("files_and_packages", {"key": "files_and_packages", "label": "Files & packages", "tools": {}})

    by_toolset: dict[str, list[dict[str, Any]]] = {}
    for item in catalog:
        category = str(item.get("toolset") or "other")
        by_toolset.setdefault(category, []).append(
            {
                "name": item["name"],
                "description": item.get("description", ""),
                "toolset": category,
                "label": toolsets.get(category, {}).get("label", category.replace("_", " ").title()),
                "enabled": permissions.get(item["name"], True),
            }
        )
    groups = [
        {
            "key": key,
            "label": toolsets.get(key, {}).get("label", key.replace("_", " ").title()),
            "tools": by_toolset.get(key, []),
        }
        for key in list(toolsets) + [key for key in by_toolset if key not in toolsets]
        if by_toolset.get(key)
    ]
    integration = await get_integration(db, "github_mcp")
    return render(
        request,
        "github.html",
        integration=integration_public(integration) if integration else None,
        groups=groups,
        tool_count=len(catalog),
        connections=await list_connections(db),
        current_page="github",
    )


@router.get("/universal-api")
async def universal_api_page(request: Request, db: DbDep) -> Any:
    integration = await get_integration(db, "universal_api")
    data = integration_public(integration) if integration else None
    permissions = (await list_tool_permissions(db)).get("universal_api", {})
    endpoints: list[dict[str, Any]] = []
    if integration:
        config = load_config(integration)
        raw = config.get("endpoints") or []
        if isinstance(raw, dict):
            endpoints = [{"name": key, **(value if isinstance(value, dict) else {})} for key, value in raw.items()]
        elif isinstance(raw, list):
            endpoints = [item for item in raw if isinstance(item, dict)]
        endpoints = [mask_config(item) for item in endpoints]
    return render(
        request,
        "universal_api.html",
        integration=data,
        endpoints=endpoints,
        base_url=mask_config({"base_url": load_config(integration).get("base_url")}).get("base_url") if integration else None,
        permissions=permissions,
        current_page="universal-api",
    )


@router.get("/packages")
async def packages_page(request: Request, db: DbDep) -> Any:
    integration = await get_integration(db, "package_downloader")
    permissions = (await list_tool_permissions(db)).get("package_downloader", {})
    plans = await package_service.list_plans(db)
    return render(
        request,
        "packages.html",
        integration=integration_public(integration) if integration else None,
        profiles=await _profiles(db),
        plans=plans.get("plans", []),
        permissions=permissions,
        managers=["apt", "rpm", "apk", "pip", "uv", "npm", "pnpm", "cargo"],
        current_page="packages",
    )
