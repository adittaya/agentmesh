"""Agent File Dropzone: tokenized public uploads with configurable retention."""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import get_db
from app.exceptions import UploadTooLarge
from app.models import AgentFile, as_utc, utcnow
from app.project_context import get_project_id
from app.schemas import AgentFileListResponse, AgentFilePublic, AgentUploadResponse
from app.security import require_api_scope
from app.services.execution import iso_utc
from app.services.files import (
    StorageObjectMissing,
    build_download_url,
    create_download_url,
    delete_agent_file,
    delete_stored_file,
    expires_in_days,
    make_stored_name,
    make_token,
    resolve_file_expiry,
    safe_content_type,
    safe_original_name,
    storage_path,
    store_upload_stream,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/agent", tags=["Agent files"])
DbDep = Annotated[AsyncSession, Depends(get_db)]


@router.post(
    "/upload",
    response_model=AgentUploadResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_api_scope("files"))],
)
async def upload_agent_file(
    request: Request,
    db: DbDep,
    file: UploadFile = File(..., description="File to retain"),
    expires_in: str = Form(
        default="7d",
        description="Retention: 1d, 7d, 30d, or never",
    ),
) -> AgentUploadResponse:
    """Stream a file to disk and return an unguessable public download link.

    The upload is written to a temporary file first and atomically moved into
    place, so partial files are never downloadable. The size cap is enforced
    while streaming, not from a trusted Content-Length header. Retention is
    selected with ``expires_in`` (1d, 7d, 30d, or never).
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

    try:
        expires_at = resolve_file_expiry(expires_in, default_days=settings.file_ttl_days)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    original_name = safe_original_name(file.filename)
    token = make_token()
    stored_name = make_stored_name(original_name, token)
    content_type = safe_content_type(file.content_type)

    try:
        try:
            size_bytes, sha256 = await store_upload_stream(
                file, stored_name, content_type, settings.max_upload_bytes
            )
        except ValueError as exc:
            raise UploadTooLarge(
                f"Upload exceeds the {settings.max_upload_bytes} byte limit."
            ) from exc
    finally:
        await file.close()

    record = AgentFile(
        project_id=get_project_id(db),
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=content_type,
        size_bytes=size_bytes,
        sha256=sha256,
        expires_at=expires_at,
    )
    db.add(record)
    try:
        await db.commit()
        await db.refresh(record)
    except Exception:
        await delete_stored_file(stored_name)
        raise

    return AgentUploadResponse(
        token=token,
        download_url=build_download_url(str(request.base_url), token),
        filename=original_name,
        size_bytes=size_bytes,
        sha256=sha256,
        expires_at=iso_utc(record.expires_at) or "",
        expires_in_days=expires_in_days(record.expires_at),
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
        expires_in_days=expires_in_days(record.expires_at),
        download_count=record.download_count,
    )


@router.get(
    "/files",
    response_model=AgentFileListResponse,
    dependencies=[Depends(require_api_scope("files"))],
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
                .where(
                    AgentFile.project_id == get_project_id(db),
                    AgentFile.expires_at > utcnow(),
                )
                .order_by(AgentFile.created_at.desc())
                .limit(limit)
            )
        ).all()
    )
    return AgentFileListResponse(files=[_file_public(item, request) for item in records])


@router.delete(
    "/files/{token}",
    dependencies=[Depends(require_api_scope("files"))],
)
async def delete_agent_file_api(token: str, db: DbDep) -> dict[str, bool]:
    """Delete an uploaded artifact immediately (auth required)."""

    record = await db.scalar(
        select(AgentFile).where(
            AgentFile.token == token,
            AgentFile.project_id == get_project_id(db),
        )
    )
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")
    await delete_agent_file(db, record)
    return {"ok": True, "deleted": True}


@router.get(
    "/download/{token}",
    name="download_agent_file",
    summary="Public tokenized file download",
    response_model=None,
)
async def download_agent_file(
    db: DbDep,
    token: str = Path(..., min_length=20, max_length=128),
) -> FileResponse | RedirectResponse:
    """Public download endpoint. The UUID-grade token is the capability."""

    record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")

    if as_utc(record.expires_at) <= utcnow():
        await delete_agent_file(db, record)
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This download link has expired.",
        )

    if settings.supabase_storage_enabled:
        try:
            signed_url = await create_download_url(record.stored_name)
        except StorageObjectMissing:
            await delete_agent_file(db, record)
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="The file is no longer available.",
            )
        except Exception:
            logger.exception("Could not sign download URL for agent file %s.", record.id)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Storage backend is temporarily unavailable.",
            )

        record.download_count += 1
        record.last_downloaded_at = utcnow()
        await db.commit()
        return RedirectResponse(
            signed_url,
            status_code=status.HTTP_307_TEMPORARY_REDIRECT,
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Robots-Tag": "noindex, nofollow",
            },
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
