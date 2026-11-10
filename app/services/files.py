"""Storage helpers, public links and the 7-day file retention worker."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import AgentFile, utcnow

logger = logging.getLogger(__name__)

_SAFE_EXTENSION = re.compile(r"^[A-Za-z0-9]{1,12}$")
_CHUNK_SIZE = 1024 * 1024


def safe_original_name(name: str | None) -> str:
    """Return a display-safe basename without control characters."""

    basename = Path((name or "upload.bin").replace("\x00", "")).name.strip()
    basename = "".join(ch for ch in basename if ch.isprintable() and ch not in {'"', "\\"})
    basename = basename[:240] or "upload.bin"
    return basename


def safe_content_type(content_type: str | None) -> str:
    value = (content_type or "application/octet-stream").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$", value):
        return "application/octet-stream"
    return value[:160]


def make_stored_name(original_name: str, token: str) -> str:
    suffix = Path(original_name).suffix.lower()
    if not suffix or not _SAFE_EXTENSION.match(suffix.lstrip(".")):
        suffix = ".bin"
    return f"{token}{suffix}"


def storage_path(stored_name: str) -> Path:
    """Resolve a stored name inside STORAGE_DIR, rejecting traversal."""

    root = settings.storage_dir.resolve()
    candidate = (root / stored_name).resolve()
    if candidate.parent != root:
        raise ValueError("Invalid storage path.")
    return candidate


def build_download_url(request_base_url: str, token: str) -> str:
    base = (settings.public_base_url or request_base_url).rstrip("/")
    return f"{base}/api/v1/agent/download/{quote(token)}"


def temp_storage_dir() -> Path:
    path = settings.storage_dir.parent / ".tmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


async def delete_agent_file(
    db: AsyncSession,
    record: AgentFile,
    *,
    commit: bool = True,
) -> bool:
    """Delete the stored bytes and metadata. Safe to call more than once."""

    removed = False
    try:
        path = storage_path(record.stored_name)
        await asyncio.to_thread(path.unlink, missing_ok=True)
        removed = True
    except (OSError, ValueError) as exc:
        logger.warning("Could not remove agent file %s: %s", record.id, exc)

    await db.delete(record)
    if commit:
        await db.commit()
    return removed


async def purge_expired_files(
    *,
    session_factory: Any = None,
    clean_orphans: bool = True,
) -> dict[str, int]:
    """Delete every AgentFile whose 7-day TTL has elapsed.

    Also removes orphaned files that have no database row (for example after a
    crash between disk write and commit) once they are safely older than the
    retention period. This function is idempotent.
    """

    factory = session_factory or AsyncSessionLocal
    now = utcnow()
    stats = {"expired": 0, "bytes_reclaimed": 0, "orphans": 0, "temp_files": 0}

    async with factory() as db:
        records = list(
            (await db.scalars(select(AgentFile).where(AgentFile.expires_at <= now))).all()
        )
        known_names: set[str] = set()
        for record in records:
            known_names.add(record.stored_name)
            try:
                path = storage_path(record.stored_name)
                size = path.stat().st_size if path.exists() else 0
                await asyncio.to_thread(path.unlink, missing_ok=True)
                stats["bytes_reclaimed"] += size
                stats["expired"] += 1
            except (OSError, ValueError) as exc:
                logger.warning("Failed deleting expired file %s: %s", record.id, exc)
            await db.delete(record)
        await db.commit()

        if clean_orphans:
            all_names = set((await db.scalars(select(AgentFile.stored_name))).all())
            threshold = time.time() - max(settings.file_ttl_days * 86400, 86400)
            root = settings.storage_dir
            if root.exists():
                for path in root.iterdir():
                    if not path.is_file() or path.name in all_names or path.name.startswith("."):
                        continue
                    try:
                        if path.stat().st_mtime < threshold:
                            size = path.stat().st_size
                            await asyncio.to_thread(path.unlink, missing_ok=True)
                            stats["orphans"] += 1
                            stats["bytes_reclaimed"] += size
                    except OSError as exc:
                        logger.warning("Failed deleting orphan file %s: %s", path, exc)

            temp_dir = temp_storage_dir()
            temp_threshold = time.time() - 3600
            for path in temp_dir.iterdir():
                if not path.is_file():
                    continue
                try:
                    if path.stat().st_mtime < temp_threshold:
                        await asyncio.to_thread(path.unlink, missing_ok=True)
                        stats["temp_files"] += 1
                except OSError as exc:
                    logger.warning("Failed deleting temp file %s: %s", path, exc)

    if any(stats.values()):
        logger.info("File retention run: %s", stats)
    return stats


async def cleanup_worker() -> None:
    """Long-running FastAPI background task started during app lifespan."""

    while True:
        try:
            await purge_expired_files()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled file cleanup failed; will retry.")
        await asyncio.sleep(settings.cleanup_interval_seconds)


async def mark_stale_tasks_interrupted() -> int:
    """Mark tasks left 'running' by a previous process as failed on startup."""

    from sqlalchemy import update

    from app.models import TaskRun

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            update(TaskRun)
            .where(TaskRun.status.in_(["queued", "running"]))
            .values(
                status="error",
                error_message="Interrupted by a control-plane restart.",
                finished_at=utcnow(),
            )
        )
        await db.commit()
        return int(result.rowcount or 0)


def _new_temp_path() -> Path:
    return temp_storage_dir() / f"upload-{uuid.uuid4().hex}.part"


async def _write_chunk(handle: Any, chunk: bytes) -> None:
    await handle.write(chunk)


async def write_upload_stream(file_obj: Any, destination: Path, max_bytes: int) -> tuple[int, str]:
    """Stream an UploadFile to disk with a hard size cap.

    Returns (size_bytes, sha256_hex). The caller owns cleanup on failure.
    """

    import hashlib

    import aiofiles

    hasher = hashlib.sha256()
    size = 0
    async with aiofiles.open(destination, "wb") as handle:
        while True:
            chunk = await file_obj.read(_CHUNK_SIZE)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise ValueError(f"Upload exceeds the {max_bytes} byte limit.")
            hasher.update(chunk)
            await _write_chunk(handle, chunk)
    await asyncio.to_thread(os.chmod, destination, 0o600)
    return size, hasher.hexdigest()


def make_token() -> str:
    return secrets.token_urlsafe(32)


def new_expiry():
    return utcnow() + timedelta(days=settings.file_ttl_days)


async def cli_purge() -> None:
    from app.database import engine, init_db

    await init_db()
    stats = await purge_expired_files()
    print(json.dumps(stats, indent=2))
    await engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(cli_purge())
