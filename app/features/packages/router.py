"""HTTP surface for the universal package downloader MCP tools.

Each endpoint maps 1:1 to an MCP-style tool name so an MCP host can wrap the
REST API without additional translation:

* ``resolve_dependencies`` -> POST /api/v1/packages/resolve-dependencies
* ``download_package``     -> POST /api/v1/packages/download
* ``install_package``      -> POST /api/v1/packages/install
* ``get_package_status``   -> POST /api/v1/packages/status
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.features.packages import service
from app.features.packages.schemas import (
    DownloadPackageRequest,
    GetPackageStatusRequest,
    InstallPackageRequest,
    ResolveDependenciesRequest,
)
from app.security import require_api_scope
from app.services.accounts import is_tool_enabled
from app.services.bridge import BridgeClient, get_bridge_client

router = APIRouter(
    prefix="/api/v1/packages",
    tags=["Package Downloader"],
    dependencies=[Depends(require_api_scope("packages"))],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]
BridgeDep = Annotated[BridgeClient, Depends(get_bridge_client)]


async def _require_tool(db: AsyncSession, tool_name: str) -> None:
    if not await is_tool_enabled(db, "package_downloader", tool_name):
        raise HTTPException(
            status_code=403,
            detail=f"Package tool '{tool_name}' is disabled in MCP Connections.",
        )


@router.post("/resolve-dependencies")
async def resolve_dependencies(
    body: ResolveDependenciesRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """Dry-run dependency resolution for APT/RPM/APK/pip/npm/Cargo targets."""

    await _require_tool(db, "resolve_dependencies")
    return await service.resolve_dependencies(db, bridge, body)


@router.post("/download")
async def download_package(
    body: DownloadPackageRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """Fetch packages + dependencies into a checksum-verified offline bundle."""

    await _require_tool(db, "download_package")
    return await service.download_package(db, bridge, body)


@router.post("/install")
async def install_package(
    body: InstallPackageRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """Install a prepared bundle after explicit approval-token confirmation."""

    await _require_tool(db, "install_package")
    return await service.install_package(db, bridge, body)


@router.post("/status")
async def get_package_status(
    body: GetPackageStatusRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """Inspect installed package state and an optional tracked plan status."""

    await _require_tool(db, "get_package_status")
    return await service.get_package_status(db, bridge, body)


@router.get("/plans")
async def list_package_plans(db: DbDep) -> dict[str, Any]:
    """List prepared/installed package plans (no secrets or tokens included)."""

    return await service.list_plans(db)


@router.get("/plans/{plan_id}")
async def get_package_plan(plan_id: str, db: DbDep) -> dict[str, Any]:
    """Return safe metadata for one package plan."""

    plan = await service.get_plan(db, plan_id)
    return service.plan_public(plan)


@router.delete("/plans/{plan_id}")
async def delete_package_plan(
    plan_id: str,
    db: DbDep,
    bridge: BridgeDep,
) -> dict[str, Any]:
    """Clean up a plan, its local bundle and staged sandbox files."""

    return await service.delete_plan(db, bridge, plan_id)
