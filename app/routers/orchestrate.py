"""Parallel task orchestration across multiple sandboxes."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_db
from app.exceptions import AppError, SandboxNotFound
from app.models import SandboxProfile
from app.project_context import get_project_id, set_project_id
from app.schemas import ParallelRequest, ParallelResponse, ParallelTask, ParallelTaskResult
from app.security import require_api_scope
from app.services.bridge import BridgeClient, get_bridge_client
from app.services.execution import execute_tracked

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/orchestrate",
    tags=["Orchestration"],
    # Parallel tasks execute run/fs operations, so both capabilities are required.
    dependencies=[
        Depends(require_api_scope("orchestrate")),
        Depends(require_api_scope("sandbox")),
    ],
)

DbDep = Annotated[AsyncSession, Depends(get_db)]
BridgeDep = Annotated[BridgeClient, Depends(get_bridge_client)]


async def _load_profiles(db: AsyncSession, ids: list[str]) -> dict[str, SandboxProfile]:
    unique_ids = list(dict.fromkeys(ids))
    if not unique_ids:
        return {}
    profiles = list(
        (
            await db.scalars(
                select(SandboxProfile).where(
                    SandboxProfile.project_id == get_project_id(db),
                    SandboxProfile.id.in_(unique_ids),
                )
            )
        ).all()
    )
    return {profile.id: profile for profile in profiles}


def _schedule(
    tasks: list[ParallelTask],
    pool: list[SandboxProfile],
    strategy: str,
) -> list[str | None]:
    """Assign each task a sandbox. Pinned tasks keep their sandbox."""

    assignments: list[str | None] = [task.sandbox_id for task in tasks]
    if not pool:
        return assignments

    loads = {profile.id: 0 for profile in pool}
    cursor = 0
    for index, task in enumerate(tasks):
        if task.sandbox_id:
            loads[task.sandbox_id] = loads.get(task.sandbox_id, 0) + 1
            continue
        if strategy == "least_loaded":
            chosen = min(pool, key=lambda item: (loads[item.id], item.name.lower(), item.id))
        else:
            chosen = pool[cursor % len(pool)]
            cursor += 1
        assignments[index] = chosen.id
        loads[chosen.id] += 1
    return assignments


async def _run_parallel_task(
    index: int,
    task: ParallelTask,
    profile_id: str,
    orchestration_id: str,
    bridge: BridgeClient,
    semaphore: asyncio.Semaphore,
    project_id: str,
) -> ParallelTaskResult:
    name = task.name or f"Task {index + 1}"
    started = time.perf_counter()
    async with semaphore:
        async with AsyncSessionLocal() as db:
            set_project_id(db, project_id)
            profile = await db.get(SandboxProfile, profile_id)
            if profile is None or profile.project_id != project_id:
                return ParallelTaskResult(
                    index=index,
                    name=name,
                    sandbox_id=profile_id,
                    action=task.action,
                    status="error",
                    error="Sandbox profile was deleted before execution.",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )

            try:
                if task.action == "run":
                    result, task_run = await execute_tracked(
                        db,
                        bridge,
                        profile,
                        kind="run",
                        summary=task.command or "",
                        orchestration_id=orchestration_id,
                        operation=lambda api_key: bridge.run(
                            api_key,
                            profile.csb_sandbox_id,
                            command=task.command or "",
                            mode=task.mode,
                            cwd=task.cwd,
                            env=task.env,
                            timeout_seconds=task.timeout_seconds,
                        ),
                    )
                    payload: dict[str, Any] = {
                        "task_id": task_run.id,
                        "stdout": result.get("stdout", ""),
                        "stderr": result.get("stderr", ""),
                        "exit_code": result.get("exit_code", 0),
                        "timed_out": bool(result.get("timed_out", False)),
                        "woke": bool(result.get("woke", False)),
                    }
                elif task.action == "fs_write":
                    result, task_run = await execute_tracked(
                        db,
                        bridge,
                        profile,
                        kind="fs_write",
                        summary=task.path or "",
                        orchestration_id=orchestration_id,
                        operation=lambda api_key: bridge.write_file(
                            api_key,
                            profile.csb_sandbox_id,
                            path=task.path or "",
                            content=task.content or "",
                            encoding=task.encoding,
                            create_dirs=task.create_dirs,
                            overwrite=True,
                        ),
                    )
                    payload = {
                        "task_id": task_run.id,
                        "path": result.get("path"),
                        "bytes_written": result.get("bytes_written", 0),
                        "woke": bool(result.get("woke", False)),
                    }
                elif task.action == "fs_read":
                    result, task_run = await execute_tracked(
                        db,
                        bridge,
                        profile,
                        kind="fs_read",
                        summary=task.path or "",
                        orchestration_id=orchestration_id,
                        operation=lambda api_key: bridge.read_file(
                            api_key,
                            profile.csb_sandbox_id,
                            path=task.path or "",
                            encoding=task.encoding,
                            max_bytes=2_000_000,
                        ),
                    )
                    payload = {
                        "task_id": task_run.id,
                        "path": result.get("path"),
                        "content": result.get("content", ""),
                        "size_bytes": result.get("size_bytes", 0),
                        "truncated": bool(result.get("truncated", False)),
                        "woke": bool(result.get("woke", False)),
                    }
                else:  # specs
                    result, task_run = await execute_tracked(
                        db,
                        bridge,
                        profile,
                        kind="specs",
                        summary="Collect CPU, memory and disk specs",
                        orchestration_id=orchestration_id,
                        operation=lambda api_key: bridge.specs(
                            api_key, profile.csb_sandbox_id
                        ),
                    )
                    payload = {
                        "task_id": task_run.id,
                        "cpu": result.get("cpu", {}),
                        "memory": result.get("memory", {}),
                        "disk": result.get("disk", {}),
                        "raw": result.get("raw", ""),
                        "woke": bool(result.get("woke", False)),
                    }

                return ParallelTaskResult(
                    index=index,
                    name=name,
                    sandbox_id=profile.id,
                    action=task.action,
                    status="success" if task_run.status == "success" else "error",
                    result=payload,
                    error=task_run.error_message,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            except AppError as exc:
                return ParallelTaskResult(
                    index=index,
                    name=name,
                    sandbox_id=profile.id,
                    action=task.action,
                    status="error",
                    error=exc.message,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
            except Exception:
                logger.exception("Parallel task %s failed unexpectedly", index)
                return ParallelTaskResult(
                    index=index,
                    name=name,
                    sandbox_id=profile.id,
                    action=task.action,
                    status="error",
                    error="Internal execution error.",
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )


@router.post("/parallel", response_model=ParallelResponse)
async def orchestrate_parallel(
    body: ParallelRequest,
    db: DbDep,
    bridge: BridgeDep,
) -> ParallelResponse:
    """Fan out independent tasks across multiple sandboxes with asyncio.gather.

    By default only *active* profiles are used. Tasks may pin a profile by
    adding ``sandbox_id``; a pinned sleeping sandbox will be auto-woken by the
    normal execution path. If ``sandbox_ids`` is provided, every pinned profile
    must be included in that list.
    """

    orchestration_id = str(uuid.uuid4())
    started = time.perf_counter()

    if body.sandbox_ids is not None:
        selected = await _load_profiles(db, body.sandbox_ids)
        missing = [item for item in body.sandbox_ids if item not in selected]
        if missing:
            raise SandboxNotFound(
                f"Unknown sandbox profile id(s): {', '.join(missing)}."
            )
        pool = list(selected.values())
        pinned_ids = {task.sandbox_id for task in body.tasks if task.sandbox_id}
        outside_pool = sorted(pinned_ids - set(selected))
        if outside_pool:
            raise AppError(
                "Every pinned task sandbox_id must be present in sandbox_ids.",
                status_code=422,
                code="invalid_sandbox_selection",
                details={"missing_from_selection": outside_pool},
            )
    else:
        active = list(
            (
                await db.scalars(
                    select(SandboxProfile)
                    .where(
                        SandboxProfile.project_id == get_project_id(db),
                        SandboxProfile.status == "active",
                    )
                    .order_by(SandboxProfile.name)
                )
            ).all()
        )
        pool_by_id = {profile.id: profile for profile in active}
        # Allow explicit pins to sleeping profiles; execute_tracked will wake them.
        pinned_ids = {task.sandbox_id for task in body.tasks if task.sandbox_id}
        missing_ids = pinned_ids - set(pool_by_id)
        if missing_ids:
            extra = await _load_profiles(db, list(missing_ids))
            missing = sorted(missing_ids - set(extra))
            if missing:
                raise SandboxNotFound(
                    f"Unknown sandbox profile id(s): {', '.join(missing)}."
                )
            pool_by_id.update(extra)
        pool = sorted(pool_by_id.values(), key=lambda item: (item.name.lower(), item.id))

    if not pool:
        raise AppError(
            "No active sandboxes are available for orchestration.",
            status_code=409,
            code="no_active_sandboxes",
        )

    assignments = _schedule(body.tasks, pool, body.strategy)
    semaphore = asyncio.Semaphore(body.max_concurrency)

    jobs = []
    for index, task in enumerate(body.tasks):
        assigned = assignments[index]
        if assigned is None:  # defensive; _schedule always assigns with a non-empty pool
            raise AppError(
                "Could not assign a sandbox to a task.",
                status_code=500,
                code="scheduling_error",
            )
        jobs.append(
            _run_parallel_task(
                index,
                task,
                assigned,
                orchestration_id,
                bridge,
                semaphore,
                get_project_id(db),
            )
        )

    results = await asyncio.gather(*jobs)
    results.sort(key=lambda item: item.index)
    succeeded = sum(1 for result in results if result.status == "success")
    sandbox_ids = list(dict.fromkeys(assignments))

    return ParallelResponse(
        orchestration_id=orchestration_id,
        sandbox_ids=[item for item in sandbox_ids if item is not None],
        task_count=len(results),
        succeeded=succeeded,
        failed=len(results) - succeeded,
        duration_ms=int((time.perf_counter() - started) * 1000),
        results=results,
    )
