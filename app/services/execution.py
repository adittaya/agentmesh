"""Task tracking and the shared sandbox execution wrapper."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import (
    AppError,
    BridgeOperationError,
    CredentialDecryptionError,
    SandboxNotFound,
    SandboxSuspended,
)
from app.models import SandboxProfile, TaskRun, utcnow
from app.project_context import get_project_id
from app.security import CredentialError, decrypt_secret
from app.services.bridge import BridgeClient

logger = logging.getLogger(__name__)


def iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


async def get_profile_or_404(db: AsyncSession, profile_id: str) -> SandboxProfile:
    profile = await db.get(SandboxProfile, profile_id)
    if profile is None or profile.project_id != get_project_id(db):
        raise SandboxNotFound(f"No sandbox profile exists with id '{profile_id}'.")
    return profile


async def profile_public_dict(db: AsyncSession, profile: SandboxProfile) -> dict[str, Any]:
    active_count = await db.scalar(
        select(func.count(TaskRun.id)).where(
            TaskRun.sandbox_id == profile.id,
            TaskRun.status.in_(["queued", "running"]),
        )
    )
    return {
        "id": profile.id,
        "name": profile.name,
        "sandbox_id": profile.csb_sandbox_id,
        "status": profile.status,
        "last_error": profile.last_error,
        "last_seen_at": iso_utc(profile.last_seen_at),
        "created_at": iso_utc(profile.created_at),
        "active_tasks": int(active_count or 0),
    }


def _preview(result: dict[str, Any], kind: str) -> str | None:
    if kind == "run":
        combined = "\n".join(
            part for part in (result.get("stdout", ""), result.get("stderr", "")) if part
        ).strip()
        return combined[:2_000] or None
    if kind == "fs_read":
        content = str(result.get("content", ""))
        return content[:2_000] or None
    if kind == "specs":
        raw = str(result.get("raw", ""))
        return raw[:2_000] or None
    if kind == "fs_write":
        return f"Wrote {result.get('bytes_written', 0)} bytes to {result.get('path', '')}"
    return None


async def execute_tracked(
    db: AsyncSession,
    bridge: BridgeClient,
    profile: SandboxProfile,
    *,
    kind: str,
    summary: str,
    operation: Callable[[str], Awaitable[dict[str, Any]]],
    orchestration_id: str | None = None,
) -> tuple[dict[str, Any], TaskRun]:
    """Execute a bridge operation while persisting a TaskRun for the dashboard.

    A command that exits non-zero is still a successful HTTP call. It is marked
    as an error in task history, but the API returns stdout/stderr and exit_code
    so the agent can inspect and retry it.
    """

    task = TaskRun(
        project_id=get_project_id(db),
        sandbox_id=profile.id,
        sandbox_name=profile.name,
        kind=kind,
        summary=(summary or "")[:2_000],
        status="running",
        started_at=utcnow(),
        orchestration_id=orchestration_id,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)

    started = time.perf_counter()
    try:
        try:
            api_key = decrypt_secret(profile.csb_api_key)
        except CredentialError as exc:
            raise CredentialDecryptionError(str(exc)) from exc

        result = await operation(api_key)

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        exit_code = result.get("exit_code")
        command_failed = exit_code is not None and int(exit_code) != 0
        timed_out = bool(result.get("timed_out"))

        profile.status = "active"
        profile.last_error = None
        profile.last_seen_at = utcnow()

        task.status = "error" if command_failed or timed_out else "success"
        task.exit_code = int(exit_code) if exit_code is not None else None
        task.duration_ms = elapsed_ms
        task.finished_at = utcnow()
        task.output_preview = _preview(result, kind)
        if timed_out:
            task.error_message = "Command timed out."
        elif command_failed:
            task.error_message = f"Command exited with code {exit_code}."
        await db.commit()
        return result, task

    except AppError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if isinstance(exc, SandboxSuspended):
            profile.status = "sleeping"
        elif isinstance(exc, CredentialDecryptionError):
            profile.status = "error"
        elif isinstance(exc, BridgeOperationError):
            profile.status = "error"
        # A bridge outage does not prove the sandbox is broken, so keep its
        # previous status and only record the operational error.
        profile.last_error = exc.message
        task.status = "error"
        task.error_message = exc.message[:4_000]
        task.duration_ms = elapsed_ms
        task.finished_at = utcnow()
        await db.commit()
        raise

    except Exception as exc:  # pragma: no cover - defensive boundary
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.exception("Unhandled error while executing task %s", task.id)
        profile.status = "error"
        profile.last_error = "Internal execution error."
        task.status = "error"
        task.error_message = "Internal execution error."
        task.duration_ms = elapsed_ms
        task.finished_at = utcnow()
        await db.commit()
        raise AppError("Internal execution error.", code="execution_error") from exc
