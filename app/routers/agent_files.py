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
    create_presigned_download,
    create_presigned_upload,
    delete_agent_file,
    delete_stored_file,
    expires_in_days,
    make_stored_name,
    make_token,
    resolve_file_expiry,
    s3_multipart_abort,
    s3_multipart_complete,
    s3_multipart_init,
    s3_multipart_part_url,
    safe_content_type,
    safe_original_name,
    storage_path,
    store_upload_stream,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/agent", tags=["Agent files"])
DbDep = Annotated[AsyncSession, Depends(get_db)]


@router.post(
    "/uploads/init",
    status_code=status.HTTP_201_CREATED,
)
async def init_agent_upload(
    request: Request,
    db: DbDep,
    filename: str = Form(...),
    content_type: str = Form("application/octet-stream"),
    expires_in: str = Form("7d"),
    size_bytes: int | None = Form(None),
) -> dict[str, object]:
    """Create a direct-to-storage presigned upload (no file bytes through backend).

    Designed for Gemini MCP + Colab: Gemini gets a small JSON response; Colab
    uploads bytes directly to S3-compatible storage (Tigris) using the URL.
    """
    try:
        expires_at = resolve_file_expiry(expires_in, default_days=settings.file_ttl_days)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if size_bytes is not None and size_bytes > settings.max_upload_bytes:
        raise UploadTooLarge(f"Upload exceeds the {settings.max_upload_bytes} byte limit.")

    original_name = safe_original_name(filename)
    token = make_token()
    stored_name = make_stored_name(original_name, token)
    safe_type = safe_content_type(content_type)

    # Validate storage backend availability BEFORE creating the DB record so
    # invalid/missing-backend requests never get a 503 that masks validation errors.
    try:
        upload = create_presigned_upload(stored_name, safe_type)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Direct upload unavailable: {exc}") from exc

    record = AgentFile(
        project_id=get_project_id(db),
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=safe_type,
        size_bytes=int(size_bytes or 0),
        sha256="",
        expires_at=expires_at,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)

    return {
        "token": token,
        "artifact_id": token,
        "download_url": build_download_url(str(request.base_url), token),
        "filename": original_name,
        "content_type": safe_type,
        "expires_at": iso_utc(record.expires_at) or "",
        "expires_in_days": expires_in_days(record.expires_at),
        "upload": upload,
        "method": "PUT",
        "headers": upload.get("headers", {}),
        "storage_key": stored_name,
        "note": "Upload bytes directly to upload.url with PUT, then call /api/v1/agent/uploads/complete.",
        "colab_python_example": (
            "import requests\n"
            "init = requests.post('<BASE>/api/v1/agent/uploads/init', data={'filename':'out.bin','content_type':'application/octet-stream'}).json()\n"
            "up = init['upload']\n"
            "requests.put(up['url'], data=open('out.bin','rb'), headers=up.get('headers',{})).raise_for_status()\n"
            "done = requests.post('<BASE>/api/v1/agent/uploads/complete', data={'token':init['token'],'size_bytes':123}).json()\n"
            "print(done['download_url'])"
        ),
    }


@router.get(
    "/files/{token}/download-url",
)
async def get_agent_file_download_url(
    request: Request,
    db: DbDep,
    token: str = Path(..., min_length=20, max_length=128),
) -> dict[str, object]:
    """Return a direct download URL/ref for an artifact (compact JSON).

    For Gemini+Colab workflows: Colab can fetch this URL directly (no Gemini curl).
    """
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")
    if as_utc(record.expires_at) <= utcnow():
        await delete_agent_file(db, record)
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="This download link has expired.")
    direct = create_presigned_download(record.stored_name)
    url = direct or build_download_url(str(request.base_url), record.token)
    return {
        "ok": True,
        "token": record.token,
        "artifact_id": record.token,
        "filename": record.original_name,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "content_type": record.content_type,
        "expires_at": iso_utc(record.expires_at) or "",
        "download_url": url,
        "direct": bool(direct),
    }


@router.post(
    "/uploads/multipart/init",
    status_code=status.HTTP_201_CREATED,
)
async def init_multipart_upload(
    request: Request,
    db: DbDep,
    filename: str = Form(...),
    content_type: str = Form("application/octet-stream"),
    expires_in: str = Form("7d"),
    part_count: int = Form(1),
) -> dict[str, object]:
    """Create a direct multipart upload (S3/Tigris) for large files (1GB+).

    Returns presigned part URLs. Colab uploads each part directly to storage.
    """
    try:
        expires_at = resolve_file_expiry(expires_in, default_days=settings.file_ttl_days)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    part_count = max(1, min(int(part_count), 10000))
    original_name = safe_original_name(filename)
    token = make_token()
    stored_name = make_stored_name(original_name, token)
    safe_type = safe_content_type(content_type)
    try:
        init = s3_multipart_init(stored_name, safe_type)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Multipart init unavailable: {exc}") from exc
    parts = []
    for n in range(1, part_count + 1):
        parts.append({"part_number": n, "url": s3_multipart_part_url(stored_name, init["upload_id"], n)})
    record = AgentFile(
        project_id=get_project_id(db),
        token=token,
        original_name=original_name,
        stored_name=stored_name,
        content_type=safe_type,
        size_bytes=0,
        sha256="",
        expires_at=expires_at,
    )
    db.add(record)
    await db.commit()
    return {
        "token": token,
        "artifact_id": token,
        "upload_id": init["upload_id"],
        "key": stored_name,
        "parts": parts,
        "download_url": build_download_url(str(request.base_url), token),
        "expires_at": iso_utc(record.expires_at) or "",
        "note": "PUT each part to its URL, collect ETags, then POST /api/v1/agent/uploads/multipart/complete.",
    }


@router.post("/uploads/multipart/complete")
async def complete_multipart_upload(
    request: Request,
    db: DbDep,
    token: str = Form(...),
    upload_id: str = Form(...),
    parts_json: str = Form(...),
    sha256: str = Form(""),
    size_bytes: int | None = Form(None),
) -> dict[str, object]:
    import json as _json
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db)))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found.")
    try:
        parts = _json.loads(parts_json)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="parts_json must be valid JSON") from exc
    try:
        result = s3_multipart_complete(record.stored_name, upload_id, parts)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Multipart complete failed: {exc}") from exc
    if size_bytes is not None:
        record.size_bytes = int(size_bytes)
    if sha256:
        record.sha256 = sha256[:64]
    await db.commit()
    await db.refresh(record)
    return {
        "ok": True,
        "token": record.token,
        "artifact_id": record.token,
        "download_url": build_download_url(str(request.base_url), record.token),
        "filename": record.original_name,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "etag": result.get("etag", ""),
    }


@router.post("/uploads/multipart/abort")
async def abort_multipart_upload(
    db: DbDep,
    token: str = Form(...),
    upload_id: str = Form(...),
) -> dict[str, object]:
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db)))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found.")
    try:
        s3_multipart_abort(record.stored_name, upload_id)
    except Exception:
        pass
    await delete_agent_file(db, record)
    return {"ok": True, "aborted": True}


@router.post(
    "/uploads/complete",
)
async def complete_agent_upload(
    request: Request,
    db: DbDep,
    token: str = Form(...),
    sha256: str = Form(""),
    size_bytes: int | None = Form(None),
) -> dict[str, object]:
    """Finalize a direct upload and return a compact artifact reference."""
    record = await db.scalar(select(AgentFile).where(AgentFile.token == token, AgentFile.project_id == get_project_id(db)))
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Upload not found.")
    if size_bytes is not None:
        record.size_bytes = int(size_bytes)
    if sha256:
        record.sha256 = sha256[:64]
    await db.commit()
    await db.refresh(record)
    return {
        "ok": True,
        "token": record.token,
        "artifact_id": record.token,
        "download_url": build_download_url(str(request.base_url), record.token),
        "filename": record.original_name,
        "size_bytes": record.size_bytes,
        "sha256": record.sha256,
        "expires_at": iso_utc(record.expires_at) or "",
    }


@router.post(
    "/upload",
    response_model=AgentUploadResponse,
    status_code=status.HTTP_201_CREATED,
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
    """List non-expired artifacts owned by this control plane (API scope: files)."""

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
