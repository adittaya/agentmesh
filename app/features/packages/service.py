"""Orchestration for the four universal package downloader tools.

The service layer is deliberately independent of FastAPI: it takes validated
request objects and existing DB/bridge dependencies, and returns plain dicts
that the router serializes. All privileged work is gated by the one-time
approval token issued with a download plan.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.features.packages.bridge_adapter import SandboxAdapter
from app.features.packages.bundle import build_manifest, verify_bundle, write_bundle
from app.features.packages.commands import (
    assemble_bundle_command,
    cleanup_command,
    offline_install_command,
    parse_simulated_packages,
    parse_status,
    simulate_command,
    status_command,
    workdir_for,
)
from app.features.packages.detect import (
    TargetInfo,
    assert_manager_compatible,
    detect_target,
    target_from_override,
)
from app.features.packages.download import (
    call_download_service,
    extract_payload,
    fetch_artifacts,
    service_endpoint,
)
from app.features.packages.errors import (
    PackageApprovalError,
    PackageBundleError,
    PackageError,
    PackageInstallError,
    PackagePlanError,
)
from app.features.packages.schemas import (
    DownloadPackageRequest,
    GetPackageStatusRequest,
    InstallPackageRequest,
    ResolveDependenciesRequest,
)
from app.models import PackagePlan, SandboxProfile, utcnow
from app.project_context import get_project_id
from app.services.bridge import BridgeClient
from app.services.execution import get_profile_or_404
from app.services.integrations import get_integration
from app.services.mcp_gateway import Integration, load_config

INTEGRATION_KEY = "package_downloader"


def package_storage_dir() -> Path:
    """Private directory for prepared bundles (never in the public dropzone)."""

    path = settings.storage_dir.parent / "packages"
    path.mkdir(parents=True, exist_ok=True)
    try:
        path.chmod(0o700)
    except OSError:  # pragma: no cover - platform-dependent
        pass
    return path


def bundle_path_for(plan_id: str) -> Path:
    return package_storage_dir() / f"{plan_id}.tar.gz"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def plan_public(plan: PackagePlan) -> dict[str, Any]:
    return {
        "plan_id": plan.plan_id,
        "sandbox_id": plan.sandbox_id,
        "manager": plan.manager,
        "status": plan.status,
        "target": json.loads(plan.target_json or "{}"),
        "packages": json.loads(plan.packages_json or "[]"),
        "artifact_count": len(json.loads(plan.artifacts_json or "[]")),
        "bundle_sha256": plan.bundle_sha256,
        "bundle_size_bytes": plan.bundle_size_bytes,
        "transferred_parts": plan.transferred_parts,
        "requires_approval": bool(plan.require_approval),
        "workdir": workdir_for(plan.plan_id) if plan.sandbox_id else None,
        "created_at": plan.created_at.isoformat() if plan.created_at else None,
        "installed_at": plan.installed_at.isoformat() if plan.installed_at else None,
        "last_error": plan.last_error,
    }


async def require_integration(db: AsyncSession) -> tuple[Integration, dict[str, Any]]:
    """Load the package downloader integration and its decrypted config."""

    integration = await get_integration(db, INTEGRATION_KEY)
    if integration is None or not integration.enabled:
        raise PackageError(
            "The package downloader integration is disabled. Enable it in MCP Connections.",
            status_code=409,
            code="package_integration_disabled",
        )
    return integration, load_config(integration)


async def get_plan(db: AsyncSession, plan_id: str) -> PackagePlan:
    plan = await db.scalar(
        select(PackagePlan).where(
            PackagePlan.plan_id == plan_id,
            PackagePlan.project_id == get_project_id(db),
        )
    )
    if plan is None:
        raise PackagePlanError(f"No package plan exists with id '{plan_id}'.")
    return plan


async def _resolve_target(
    db: AsyncSession,
    bridge: BridgeClient,
    sandbox_id: str | None,
    target_override: Any,
    manager_override: Any,
) -> tuple[TargetInfo, SandboxAdapter | None, SandboxProfile | None]:
    if sandbox_id:
        profile = await get_profile_or_404(db, sandbox_id)
        adapter = SandboxAdapter(db, bridge, profile)

        async def detect(command: str) -> str:
            return await adapter.text(
                command, summary="Detect sandbox distribution", timeout_seconds=60
            )

        detected = await detect_target(detect, manager_override)
        return detected, adapter, profile
    if target_override is None:
        # Schema validation guarantees one of sandbox_id/target is present.
        raise PackageError("Provide 'sandbox_id' or an explicit 'target'.")
    return target_from_override(target_override.model_dump(), manager_override), None, None


async def _resolve_packages(
    db: AsyncSession,
    integration: Integration,
    config: dict[str, Any],
    adapter: SandboxAdapter | None,
    target: TargetInfo,
    packages: list[dict[str, Any]],
    *,
    tool_name: str = "resolve_dependencies",
) -> tuple[list[dict[str, Any]], str]:
    """Resolve dependencies via MCP service, sandbox dry-run, or request only."""

    if service_endpoint(config):
        result = await call_download_service(
            integration,
            config,
            tool_name,
            {
                "packages": packages,
                "target": target.as_dict(),
                "include_dependencies": True,
            },
        )
        payload = extract_payload(result)
        raw = payload.get("packages") or payload.get("dependencies")
        if isinstance(raw, list):
            resolved = [
                {
                    "name": str(item.get("name") or "").strip(),
                    "version": item.get("version"),
                }
                for item in raw
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ]
            if resolved:
                return resolved, "mcp_service"
    if adapter is not None:
        stdout = await adapter.text(
            simulate_command(target.manager, packages),
            summary=f"Resolve dependencies: {', '.join(str(p['name']) for p in packages)}",
            timeout_seconds=300,
        )
        return parse_simulated_packages(target.manager, stdout, packages), "sandbox_dry_run"
    return packages, "requested_only"


async def resolve_dependencies(
    db: AsyncSession,
    bridge: BridgeClient,
    body: ResolveDependenciesRequest,
) -> dict[str, Any]:
    integration, config = await require_integration(db)
    target, adapter, _profile = await _resolve_target(
        db, bridge, body.sandbox_id, body.target, body.manager
    )
    packages = [item.model_dump() for item in body.packages]
    resolved, source = await _resolve_packages(
        db, integration, config, adapter, target, packages
    )
    return {
        "target": target.as_dict(),
        "manager": target.manager,
        "packages": resolved,
        "dependency_count": len(resolved),
        "source": source,
    }


async def download_package(
    db: AsyncSession,
    bridge: BridgeClient,
    body: DownloadPackageRequest,
) -> dict[str, Any]:
    integration, config = await require_integration(db)
    target, adapter, profile = await _resolve_target(
        db, bridge, body.sandbox_id, body.target, body.manager
    )
    if body.manager is not None:
        assert_manager_compatible(body.manager, target)
    packages = [item.model_dump() for item in body.packages]
    resolved, source = await _resolve_packages(
        db, integration, config, adapter, target, packages
    )

    artifacts = await fetch_artifacts(
        integration,
        config,
        target,
        resolved,
        offline=body.offline,
        service_tool=body.service_tool,
    )
    manifest = build_manifest(
        target,
        resolved,
        artifacts,
        include_dependencies=body.include_dependencies,
    )

    plan_id = secrets.token_hex(16)
    path = bundle_path_for(plan_id)
    meta = write_bundle(path, manifest, artifacts)
    approval_token = secrets.token_urlsafe(32)
    require_approval = bool(config.get("require_approval", True))

    plan = PackagePlan(
        project_id=get_project_id(db),
        plan_id=plan_id,
        sandbox_id=profile.id if profile else None,
        sandbox_name=profile.name if profile else "",
        manager=target.manager,
        status="prepared",
        target_json=json.dumps(target.as_dict()),
        packages_json=json.dumps(resolved),
        artifacts_json=json.dumps(manifest["artifacts"]),
        bundle_path=str(path),
        bundle_sha256=meta["sha256"],
        bundle_size_bytes=meta["size_bytes"],
        approval_token_hash=_token_hash(approval_token) if require_approval else None,
        require_approval=int(require_approval),
    )
    db.add(plan)
    await db.commit()
    await db.refresh(plan)

    transferred = False
    workdir = workdir_for(plan_id)
    if adapter is not None:
        try:
            parts = await adapter.transfer_bundle(path, workdir)
            plan.transferred_parts = len(parts)
            plan.status = "transferred"
            await db.commit()
            transferred = True
        except Exception as exc:
            plan.status = "transfer_failed"
            plan.last_error = str(exc)[:2000]
            await db.commit()
            raise

    return {
        "plan_id": plan_id,
        "status": plan.status,
        "approval_token": approval_token if require_approval else None,
        "requires_approval": require_approval,
        "target": target.as_dict(),
        "manager": target.manager,
        "packages": resolved,
        "dependency_source": source,
        "artifacts": manifest["artifacts"],
        "bundle": {
            "sha256": meta["sha256"],
            "size_bytes": meta["size_bytes"],
            "transferred": transferred,
            "parts": plan.transferred_parts,
            "workdir": workdir if transferred else None,
        },
        "next_steps": [
            "Review the plan and obtain explicit approval.",
            "Call install_package with plan_id and approval_token."
            if require_approval
            else "Call install_package with plan_id.",
        ],
    }


async def install_package(
    db: AsyncSession,
    bridge: BridgeClient,
    body: InstallPackageRequest,
) -> dict[str, Any]:
    plan = await get_plan(db, body.plan_id)
    if plan.sandbox_id != body.sandbox_id:
        raise PackagePlanError(
            "This package plan was prepared for a different sandbox.",
            details={"plan_sandbox_id": plan.sandbox_id},
        )
    if bool(plan.require_approval):
        if not body.approval_token or _token_hash(body.approval_token) != plan.approval_token_hash:
            raise PackageApprovalError(
                "Installation requires the one-time approval token returned by download_package.",
                details={"plan_id": plan.plan_id, "required_scope": INTEGRATION_KEY},
            )
    if plan.status == "installed":
        raise PackageInstallError(
            "This package plan has already been installed.",
            status_code=409,
            code="package_already_installed",
        )
    if not plan.bundle_path or not plan.bundle_sha256:
        raise PackageBundleError("This plan has no verified bundle to install.")

    artifacts = json.loads(plan.artifacts_json or "[]")
    packages = json.loads(plan.packages_json or "[]")
    manager = plan.manager  # type: ignore[arg-type]
    if body.verify_checksums:
        verify_bundle(plan.bundle_path, plan.bundle_sha256)
    if plan.transferred_parts == 0:
        # The bundle may have been prepared without a sandbox and staged later.
        profile = await get_profile_or_404(db, body.sandbox_id)
        adapter = SandboxAdapter(db, bridge, profile)
        parts = await adapter.transfer_bundle(plan.bundle_path, workdir_for(plan.plan_id))
        plan.transferred_parts = len(parts)
        plan.status = "transferred"
        await db.commit()
    else:
        profile = await get_profile_or_404(db, body.sandbox_id)
        adapter = SandboxAdapter(db, bridge, profile)

    workdir = workdir_for(plan.plan_id)
    unpacked = f"{workdir}/unpacked"
    try:
        assembled = await adapter.run(
            assemble_bundle_command(workdir, plan.bundle_sha256),
            summary=f"Verify and unpack package bundle {plan.plan_id}",
            timeout_seconds=min(body.timeout_seconds, 600),
        )
        if int(assembled.get("exit_code") or 0) != 0:
            raise PackageInstallError(
                "Offline bundle verification or extraction failed in the sandbox.",
                details={
                    "stage": "assemble",
                    "exit_code": assembled.get("exit_code"),
                    "stderr": str(assembled.get("stderr") or "")[:2000],
                },
            )

        filenames = [str(item.get("filename") or "") for item in artifacts if item.get("filename")]
        command = offline_install_command(
            manager,
            filenames,
            unpacked,
            packages=packages,
        )
        result = await adapter.run(
            command,
            summary=f"Install {', '.join(str(p.get('name')) for p in packages)} ({manager})",
            timeout_seconds=body.timeout_seconds,
        )
        exit_code = int(result.get("exit_code") or 0)
        if exit_code != 0:
            raise PackageInstallError(
                "Offline package installation failed in the sandbox.",
                details={
                    "stage": "install",
                    "exit_code": exit_code,
                    "stderr": str(result.get("stderr") or "")[:2000],
                },
            )
    except PackageInstallError as exc:
        plan.status = "failed"
        plan.last_error = exc.message[:2000]
        await db.commit()
        raise

    plan.status = "installed"
    plan.installed_at = utcnow()
    plan.last_error = None
    await db.commit()

    cleaned = False
    if body.cleanup_after_install:
        cleanup = await adapter.run(
            cleanup_command(workdir),
            summary=f"Clean up package staging for {plan.plan_id}",
            timeout_seconds=120,
        )
        cleaned = int(cleanup.get("exit_code") or 0) == 0

    return {
        "plan_id": plan.plan_id,
        "status": "installed",
        "manager": manager,
        "packages": packages,
        "exit_code": 0,
        "stdout": str(result.get("stdout") or "")[:4000],
        "stderr": str(result.get("stderr") or "")[:2000],
        "staging_cleaned": cleaned,
        "installed_at": plan.installed_at.isoformat() if plan.installed_at else None,
    }


async def get_package_status(
    db: AsyncSession,
    bridge: BridgeClient,
    body: GetPackageStatusRequest,
) -> dict[str, Any]:
    profile = await get_profile_or_404(db, body.sandbox_id)
    adapter = SandboxAdapter(db, bridge, profile)
    plan: PackagePlan | None = None
    if body.plan_id:
        plan = await get_plan(db, body.plan_id)
        if plan.sandbox_id != body.sandbox_id:
            raise PackagePlanError("This package plan belongs to a different sandbox.")
    manager = body.manager or (plan.manager if plan else None)
    if manager is None:

        async def detect(command: str) -> str:
            return await adapter.text(
                command, summary="Detect sandbox distribution", timeout_seconds=60
            )

        detected = await detect_target(detect)
        manager = detected.manager

    stdout = await adapter.text(
        status_command(manager, body.package),  # type: ignore[arg-type]
        summary=f"Package status: {body.package}",
        timeout_seconds=180,
    )
    return {
        "sandbox_id": body.sandbox_id,
        "package": body.package,
        "manager": manager,
        **parse_status(manager, body.package, stdout),  # type: ignore[arg-type]
        "plan": plan_public(plan) if plan else None,
    }


async def list_plans(db: AsyncSession, sandbox_id: str | None = None) -> dict[str, Any]:
    statement = (
        select(PackagePlan)
        .where(PackagePlan.project_id == get_project_id(db))
        .order_by(PackagePlan.created_at.desc())
    )
    if sandbox_id:
        statement = statement.where(PackagePlan.sandbox_id == sandbox_id)
    rows = (await db.scalars(statement.limit(200))).all()
    return {"plans": [plan_public(row) for row in rows], "count": len(rows)}


async def delete_plan(db: AsyncSession, bridge: BridgeClient, plan_id: str) -> dict[str, Any]:
    """Remove a plan, its local bundle and any staged sandbox files."""

    plan = await get_plan(db, plan_id)
    if plan.sandbox_id and plan.transferred_parts:
        profile = await db.get(SandboxProfile, plan.sandbox_id)
        if profile is not None and profile.project_id == get_project_id(db):
            adapter = SandboxAdapter(db, bridge, profile)
            await adapter.run(
                cleanup_command(workdir_for(plan.plan_id)),
                summary=f"Clean up package staging for {plan.plan_id}",
                timeout_seconds=120,
            )
    removed_local = False
    if plan.bundle_path:
        path = Path(plan.bundle_path)
        try:
            path.unlink(missing_ok=True)
            removed_local = path.exists() is False
        except OSError:  # pragma: no cover - platform-dependent
            removed_local = False
    await db.delete(plan)
    await db.commit()
    return {
        "deleted": True,
        "plan_id": plan_id,
        "local_bundle_removed": removed_local,
    }
