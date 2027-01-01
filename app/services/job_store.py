"""In-memory job store for Colab and Drive background tool execution.

Tracks async jobs submitted via POST /jobs/{job_id} and polled via
GET /jobs/{job_id}. Suitable for single-process deployments (Render free tier).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class JobRecord:
    """A single background job."""

    job_id: str
    tool: str
    arguments: dict[str, Any]
    status: str = "queued"  # queued | running | completed | failed | not_found
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


class JobStore:
    """Thread-safe in-memory job store."""

    def __init__(self) -> None:
        self._jobs: dict[str, JobRecord] = {}
        self._lock = asyncio.Lock()

    async def create(self, job_id: str, tool: str, arguments: dict[str, Any]) -> JobRecord:
        """Create a new job record."""
        async with self._lock:
            job = JobRecord(job_id=job_id, tool=tool, arguments=arguments)
            self._jobs[job_id] = job
            return job

    async def get(self, job_id: str) -> JobRecord | None:
        """Get a job record by ID."""
        async with self._lock:
            return self._jobs.get(job_id)

    async def update(
        self,
        job_id: str,
        *,
        status: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> JobRecord | None:
        """Update a job record's status/result/error."""
        async with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if status is not None:
                job.status = status
            if result is not None:
                job.result = result
            if error is not None:
                job.error = error
            job.updated_at = time.time()
            return job

    async def delete(self, job_id: str) -> bool:
        """Delete a job record. Returns True if deleted."""
        async with self._lock:
            if job_id in self._jobs:
                del self._jobs[job_id]
                return True
            return False

    async def list_jobs(self) -> list[JobRecord]:
        """List all jobs (most recent first)."""
        async with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)


# Global instances for Colab and Drive
colab_jobs = JobStore()
drive_jobs = JobStore()


async def run_colab_job(
    job_store: JobStore,
    job_id: str,
    tool: str,
    arguments: dict[str, Any],
    execute_fn,
) -> None:
    """Run a Colab job in the background, updating the job store."""
    await job_store.update(job_id, status="running")
    try:
        result = await execute_fn(tool, arguments)
        await job_store.update(job_id, status="completed", result=result)
    except Exception as exc:  # noqa: BLE001
        await job_store.update(job_id, status="failed", error=str(exc))
