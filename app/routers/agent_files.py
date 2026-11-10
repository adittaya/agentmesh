"""Agent File Dropzone: tokenized public uploads with a 7-day TTL."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.exceptions import UploadTooLarge
from app.models import AgentFile, utcnow
from app.schemas import AgentFileListResponse, AgentFilePublic, AgentUploadResponse
from app.security import require_api_token
from app.services.execution import iso_utc
from app.services.files import (
    _new_temp_path,
    build_download_url,
    delete_agent_file,
    make_stored_name,
    make_token,
    new_expiry,
    safe_content_type,
    safe_original_name,
    storage_path,
    write_upload_stream,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/agent", tags=["Agent files"])
DbDep = Annotated[AsyncSession, Depends(get_db)]


@router.post(
    "/upload",
    response_model=AgentUploadResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_token)],
)
async def upload_agent_file(
    request: Request,
    db: DbDep,
    file: UploadFile = File(..., description="File to retain for up to 7 days"),
) -> AgentUploadResponse:
    """Stream a file to disk and return an unguessable public download link.

    The upload is written to a temporary file first and atomically moved into
    place, so partial files are never downloadable. The 2 GiB default cap is
    enforced while streaming, not from a trusted Content-Length header.
    """

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > settings.max_upload_bytes + (10 * 1024 * 1024):
                raise UploadTooLarge(
                    f"Upload exceeds the {settings.max_upload_bytes} byte limit."
                )
        except ValueError:
            pass

    original_name = safe_original_name(file.filename)
    token = make_token()
    stored_name = make_stored_name(original_name, token)
    destination = storage_path(stored_name)
    temp_path = _new_temp_path()

    try:
        try:
            size_bytes, sha256 = await write_upload_stream(
                file, temp_path, settings.max_upload_bytes
            )
        except ValueError as exc:
            raise UploadTooLarge(
                f"Upload exceeds the {settings.max_upload_bytes} byte limit."
            ) from exc
        await asyncio.to_thread(os.replace, temp_path, destination)
    except Exception:
        await asyncio.to_thread(temp_path.unlink, missing_ok=True)
        raise
    finally:
        await file.close()

    record = AgentFile(
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=safe_content_type(file.content_type),
        size_bytes=size_bytes,
        sha256=sha256,
        expires_at=new_expiry(),
    )
    db.add(record)
    try:
        await db.commit()
        await db.refresh(record)
    except Exception:
        await asyncio.to_thread(destination.unlink, missing_ok=True)
        raise

    return AgentUploadResponse(
        token=token,
        download_url=build_download_url(str(request.base_url), token),
        filename=original_name,
        size_bytes=size_bytes,
        sha256=sha256,
        expires_at=iso_utc(record.expires_at) or "",
        expires_in_days=settings.file_ttl_days,
    )


def _file_public(record: AgentFile, request: Request) -> AgentFilePublic:
    return AgentFilePublic(
        token=record.token,
        download_url=build_download_url(str(request.base_url), record.token),
        filename=record.original_name,
        content_type=record.content_type,
        size_bytes=record.size_bytes,
        sha256=record.sha256,
        created_at=iso_utc(record.created_at) or "",
        expires_at=iso_utc(record.expires_at) or "",
        expires_in_days=settings.file_ttl_days,
        download_count=record.download_count,
    )


@router.get(
    "/files",
    response_model=AgentFileListResponse,
    dependencies=[Depends(require_api_token)],
)
async def list_agent_files(
    request: Request,
    db: DbDep,
    limit: int = Query(default=50, ge=1, le=200),
) -> AgentFileListResponse:
    """List non-expired artifacts owned by this control plane."""

    records = list(
        (
            await db.scalars(
                select(AgentFile)
                .where(AgentFile.expires_at > utcnow())
                .order_by(AgentFile.created_at.desc())
                .limit(limit)
            )
        ).all()
    )
    return AgentFileListResponse(files=[_file_public(item, request) for item in records])


@router.delete(
    "/files/{token}",
    dependencies=[Depends(require_api_token)],
)
async def delete_agent_file_api(token: str, db: DbDep) -> dict[str, bool]:
    """Delete an uploaded artifact immediately (auth required)."""

    record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")
    await delete_agent_file(db, record)
    return {"ok": True, "deleted": True}


@router.get(
    "/download/{token}",
    name="download_agent_file",
    summary="Public tokenized file download",
)
async def download_agent_file(
    db: DbDep,
    token: str = Path(..., min_length=20, max_length=128),
) -> FileResponse:
    """Public download endpoint. The UUID-grade token is the capability."""

    record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")

    if record.expires_at <= utcnow():
        await delete_agent_file(db, record)
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This download link has expired.",
        )

    try:
        path = storage_path(record.stored_name)
    except ValueError:
        await delete_agent_file(db, record)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")

    if not path.is_file():
        await delete_agent_file(db, record)
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="The file is no longer available.",
        )

    record.download_count += 1
    record.last_downloaded_at = utcnow()
    await db.commit()

    return FileResponse(
        path,
        media_type=record.content_type,
        filename=record.original_name,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )
