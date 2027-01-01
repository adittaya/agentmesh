"""Storage helpers, public links and the 7-day file retention worker."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import secrets
import shlex
import time
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiofiles
import boto3
import httpx
from botocore.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import AgentFile, as_utc, utcnow

logger = logging.getLogger(__name__)

_SAFE_EXTENSION = re.compile(r"^[A-Za-z0-9]{1,12}$")
_CHUNK_SIZE = 1024 * 1024
_SUPABASE_TIMEOUT = httpx.Timeout(connect=20.0, read=600.0, write=600.0, pool=20.0)
_SUPABASE_SIGNED_URL_SECONDS = 300

# Cloudflare R2 Configuration
# These are loaded from app.config.settings at module level
_R2_CLIENT = None
_R2_BUCKET = ""
_R2_ENDPOINT = ""
_R2_PUBLIC_URL = ""

# Generic S3-compatible storage (Tigris/B2/MinIO/etc.)
_S3_CLIENT = None
_S3_BUCKET = ""
_S3_PUBLIC_URL = ""


def _init_r2_client() -> None:
    """Initialize Cloudflare R2 client from settings."""
    global _R2_CLIENT, _R2_BUCKET, _R2_ENDPOINT, _R2_PUBLIC_URL
    if _R2_CLIENT is not None:
        return  # Already initialized

    r2_bucket = getattr(settings, "r2_bucket", "") or ""
    r2_endpoint = getattr(settings, "r2_endpoint", "") or ""
    r2_public_url = getattr(settings, "r2_public_url", "") or ""

    if not r2_bucket or not r2_endpoint:
        # R2 not configured, skip initialization
        return

    try:
        # R2 uses S3-compatible API
        # Note: R2 doesn't require traditional AWS keys for default bucket access
        # when using the Cloudflare API token, but boto3 needs some credentials.
        # We use a config that skips credential validation for R2.
        _R2_CLIENT = boto3.client(
            "s3",
            endpoint_url=f"https://{r2_endpoint}",
            aws_access_key_id="unused",
            aws_secret_access_key="unused",
            config=Config(
                signature_version="s3v4",
                retries={"max_attempts": 3},
            ),
        )
        _R2_BUCKET = r2_bucket
        _R2_ENDPOINT = r2_endpoint
        _R2_PUBLIC_URL = r2_public_url or f"https://{r2_endpoint}/r2/{r2_bucket}"
    except Exception as e:
        logger.warning(
            "Cloudflare R2 client initialization failed: %s",
            e,
            exc_info=True,
        )
        _R2_CLIENT = None


def _init_s3_client() -> None:
    """Initialize generic S3-compatible client (Tigris/B2/etc.)."""
    global _S3_CLIENT, _S3_BUCKET, _S3_PUBLIC_URL
    if _S3_CLIENT is not None:
        return
    bucket = (getattr(settings, "s3_bucket", "") or "").strip()
    endpoint = (getattr(settings, "s3_endpoint_url", "") or "").strip()
    access_key = (getattr(settings, "s3_access_key_id", "") or "").strip()
    secret_key = (getattr(settings, "s3_secret_access_key", "") or "").strip()
    region = (getattr(settings, "s3_region", "") or "auto").strip() or "auto"
    public_url = (getattr(settings, "s3_public_url", "") or "").strip()
    if not bucket or not endpoint or not access_key or not secret_key:
        return
    try:
        _S3_CLIENT = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path" if getattr(settings, "s3_force_path_style", True) else "auto"},
                retries={"max_attempts": 3},
            ),
        )
        _S3_BUCKET = bucket
        _S3_PUBLIC_URL = public_url
    except Exception as e:
        logger.warning("S3-compatible client initialization failed: %s", e, exc_info=True)
        _S3_CLIENT = None


def _s3_configured() -> bool:
    return bool(
        getattr(settings, "s3_bucket", "")
        and getattr(settings, "s3_endpoint_url", "")
        and getattr(settings, "s3_access_key_id", "")
        and getattr(settings, "s3_secret_access_key", "")
    )

# A far-future sentinel keeps ``expires_at`` non-null for the existing schema
# while representing a file that should never be cleaned up.
NEVER_EXPIRY = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)

FILE_EXPIRY_CHOICES: dict[str, int | None] = {
    "1d": 1,
    "7d": 7,
    "30d": 30,
    "never": None,
}

FILE_EXPIRY_OPTIONS: list[tuple[str, str]] = [
    ("1d", "1 day"),
    ("7d", "1 week"),
    ("30d", "1 month"),
    ("never", "Never expires"),
]


class StorageObjectMissing(RuntimeError):
    """Raised when a remote storage object no longer exists."""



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
    base = (
        settings.api_public_base_url
        or settings.public_base_url
        or request_base_url
    ).rstrip("/")
    return f"{base}/api/v1/agent/download/{quote(token)}"


def supabase_base_url() -> str:
    return f"{settings.supabase_url.rstrip('/')}/storage/v1"


def _supabase_headers(content_type: str | None = None) -> dict[str, str]:
    key = settings.supabase_service_role_key
    headers = {"Authorization": f"Bearer {key}", "apikey": key}
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _supabase_upload_url(
    stored_name: str, content_type: str | None = None, expires_in: int = 3600
) -> dict[str, str] | None:
    """Request a short-lived signed upload URL from Supabase Storage.

    Uses SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY server-side only. The
    service-role key is never returned to the client; the client PUTs bytes
    directly to the signed URL. Returns None when Supabase Storage is not
    configured or the signing request fails.
    """
    if not settings.supabase_storage_enabled:
        return None
    url = (
        f"{supabase_base_url()}/object/sign/upload/"
        f"{settings.supabase_storage_bucket}/{quote(stored_name, safe='')}"
    )
    payload: dict[str, Any] = {"expiresIn": expires_in}
    if content_type:
        payload["contentType"] = content_type
    try:
        with httpx.Client(timeout=_SUPABASE_TIMEOUT) as client:
            response = client.post(
                url, headers=_supabase_headers("application/json"), json=payload
            )
    except httpx.HTTPError as exc:
        logger.warning(
            "Supabase signed upload URL request failed for %s: %s",
            stored_name,
            type(exc).__name__,
        )
        return None
    if response.status_code >= 400:
        logger.warning(
            "Supabase signed upload URL returned HTTP %s for %s: %s",
            response.status_code,
            stored_name,
            (response.text or "")[:200],
        )
        return None
    data = response.json() or {}
    signed_url = str(data.get("signedUrl") or "")
    if not signed_url:
        return None
    headers: dict[str, str] = {"Content-Type": content_type or "application/octet-stream"}
    for key, value in (data.get("headers") or {}).items():
        headers.setdefault(str(key), str(value))
    for key, value in (data.get("fields") or {}).items():
        headers.setdefault(str(key), str(value))
    return {"url": signed_url, "method": "PUT", "headers": headers}


def _r2_presigned_url(stored_name: str, expires_in: int = 300) -> str:
    """Generate a presigned URL for Cloudflare R2 object access."""
    if not _R2_CLIENT or not _R2_BUCKET:
        return ""
    try:
        url = _R2_CLIENT.generate_presigned_url(
            "get_object",
            Params={"Bucket": _R2_BUCKET, "Key": stored_name},
            ExpiresIn=expires_in,
        )
        return url
    except Exception as e:
        logger.warning("Failed to generate R2 presigned URL: %s", e)
        return ""


def _r2_upload_url(stored_name: str, content_type: str | None = None) -> str:
    """Generate an upload URL for Cloudflare R2 (PUT object)."""
    if not _R2_CLIENT or not _R2_BUCKET:
        return ""
    try:
        url = _R2_CLIENT.generate_presigned_url(
            "put_object",
            Params={"Bucket": _R2_BUCKET, "Key": stored_name, "ContentType": content_type or "application/octet-stream"},
            ExpiresIn=300,
        )
        return url
    except Exception as e:
        logger.warning("Failed to generate R2 upload URL: %s", e)
        return ""


def _s3_presigned_url(stored_name: str, expires_in: int = 300) -> str:
    if not _S3_CLIENT or not _S3_BUCKET:
        return ""
    try:
        return _S3_CLIENT.generate_presigned_url(
            "get_object",
            Params={"Bucket": _S3_BUCKET, "Key": stored_name},
            ExpiresIn=expires_in,
        )
    except Exception as e:
        logger.warning("Failed to generate S3 presigned URL: %s", e)
        return ""


def _s3_upload_url(stored_name: str, content_type: str | None = None, expires_in: int = 3600) -> str:
    if not _S3_CLIENT or not _S3_BUCKET:
        return ""
    try:
        return _S3_CLIENT.generate_presigned_url(
            "put_object",
            Params={"Bucket": _S3_BUCKET, "Key": stored_name, "ContentType": content_type or "application/octet-stream"},
            ExpiresIn=expires_in,
        )
    except Exception as e:
        logger.warning("Failed to generate S3 upload URL: %s", e)
        return ""


def create_presigned_upload(stored_name: str, content_type: str | None = None, expires_in: int = 3600) -> dict[str, str]:
    """Return a presigned PUT upload target for direct-to-storage uploads.

    Prefers generic S3 (Tigris/B2/etc.), then R2, then Supabase signed upload URL.
    This keeps large file bytes off the AgentMesh backend/worker.

    Falls back to a backend-mediated upload URL when no remote storage backend
    is configured, so callers always get a usable upload target instead of a
    hard 503 error.
    """
    if _s3_configured():
        _init_s3_client()
        url = _s3_upload_url(stored_name, content_type, expires_in)
        if url:
            return {"provider": "s3", "method": "PUT", "url": url, "headers": {"Content-Type": content_type or "application/octet-stream"}}
    if _r2_configured():
        _init_r2_client()
        url = _r2_upload_url(stored_name, content_type)
        if url:
            return {"provider": "r2", "method": "PUT", "url": url, "headers": {"Content-Type": content_type or "application/octet-stream"}}
    upload = _supabase_upload_url(stored_name, content_type, expires_in)
    if upload:
        return {"provider": "supabase", **upload}
    # Fall back to backend-mediated upload when no remote storage is configured.
    base = (settings.api_public_base_url or settings.public_base_url or "").rstrip("/")
    backend_url = f"{base}/api/v1/agent/upload" if base else "/api/v1/agent/upload"
    return {
        "provider": "backend",
        "method": "POST",
        "url": backend_url,
        "headers": {"Content-Type": content_type or "application/octet-stream"},
        "note": "Direct-to-storage backend not configured; upload bytes to this backend endpoint instead.",
    }


def create_presigned_download(stored_name: str, expires_in: int = 300) -> str:
    if _s3_configured():
        _init_s3_client()
        url = _s3_presigned_url(stored_name, expires_in)
        if url:
            return url
        if _S3_PUBLIC_URL:
            return f"{_S3_PUBLIC_URL.rstrip('/')}/{quote(stored_name, safe='')}"
    if _r2_configured():
        _init_r2_client()
        url = _r2_presigned_url(stored_name, expires_in)
        if url:
            return url
        public_base = (settings.r2_public_url or "").rstrip("/")
        if public_base:
            return f"{public_base}/{quote(stored_name, safe='')}"
        return _r2_object_url(stored_name)
    # Supabase path is handled by create_download_url() async
    return ""

def s3_multipart_init(stored_name: str, content_type: str | None = None) -> dict[str, str]:
    if not _s3_configured():
        raise RuntimeError("S3-compatible storage is not configured.")
    _init_s3_client()
    if not _S3_CLIENT or not _S3_BUCKET:
        raise RuntimeError("S3 client unavailable.")
    resp = _S3_CLIENT.create_multipart_upload(
        Bucket=_S3_BUCKET,
        Key=stored_name,
        ContentType=content_type or "application/octet-stream",
    )
    return {"upload_id": resp["UploadId"], "key": stored_name, "bucket": _S3_BUCKET}


def s3_multipart_part_url(stored_name: str, upload_id: str, part_number: int, expires_in: int = 3600) -> str:
    if not _s3_configured():
        raise RuntimeError("S3-compatible storage is not configured.")
    _init_s3_client()
    if not _S3_CLIENT or not _S3_BUCKET:
        raise RuntimeError("S3 client unavailable.")
    return _S3_CLIENT.generate_presigned_url(
        "upload_part",
        Params={"Bucket": _S3_BUCKET, "Key": stored_name, "UploadId": upload_id, "PartNumber": int(part_number)},
        ExpiresIn=expires_in,
    )


def s3_multipart_complete(stored_name: str, upload_id: str, parts: list[dict[str, Any]]) -> dict[str, Any]:
    if not _s3_configured():
        raise RuntimeError("S3-compatible storage is not configured.")
    _init_s3_client()
    if not _S3_CLIENT or not _S3_BUCKET:
        raise RuntimeError("S3 client unavailable.")
    norm = [{"ETag": str(p["ETag"]).strip('"').join(['"', '"']) if not str(p["ETag"]).startswith('"') else str(p["ETag"]), "PartNumber": int(p["PartNumber"])} for p in parts]
    resp = _S3_CLIENT.complete_multipart_upload(
        Bucket=_S3_BUCKET,
        Key=stored_name,
        UploadId=upload_id,
        MultipartUpload={"Parts": norm},
    )
    return {"location": resp.get("Location", ""), "etag": resp.get("ETag", ""), "key": stored_name}


def s3_multipart_abort(stored_name: str, upload_id: str) -> None:
    if not _s3_configured():
        raise RuntimeError("S3-compatible storage is not configured.")
    _init_s3_client()
    if not _S3_CLIENT or not _S3_BUCKET:
        raise RuntimeError("S3 client unavailable.")
    _S3_CLIENT.abort_multipart_upload(Bucket=_S3_BUCKET, Key=stored_name, UploadId=upload_id)



def _object_url(stored_name: str) -> str:
    encoded = quote(stored_name, safe="")
    return f"{supabase_base_url()}/object/{settings.supabase_storage_bucket}/{encoded}"


def _storage_error(response: httpx.Response) -> str:
    detail = (response.text or "").strip().replace("\n", " ")[:300]
    return f"Supabase Storage returned HTTP {response.status_code}: {detail}"


async def ensure_supabase_bucket() -> None:
    """Create the configured private bucket if it does not exist yet."""

    if not settings.supabase_storage_enabled:
        return

    bucket = settings.supabase_storage_bucket
    async with httpx.AsyncClient(timeout=_SUPABASE_TIMEOUT) as client:
        existing = await client.get(
            f"{supabase_base_url()}/bucket/{bucket}", headers=_supabase_headers()
        )
        if existing.status_code == 200:
            logger.info("Supabase Storage bucket %r is ready.", bucket)
            return
        if existing.status_code not in {400, 404}:
            raise RuntimeError(_storage_error(existing))

        created = await client.post(
            f"{supabase_base_url()}/bucket",
            headers=_supabase_headers("application/json"),
            json={"id": bucket, "name": bucket, "public": False},
        )
    if created.status_code in {200, 201}:
        logger.info("Created private Supabase Storage bucket %r.", bucket)
    elif created.status_code == 409 or "already exists" in created.text.lower():
        logger.info("Supabase Storage bucket %r already exists.", bucket)
    else:
        raise RuntimeError(_storage_error(created))


async def _upload_to_supabase(source: Path, stored_name: str, content_type: str) -> None:
    async def body() -> AsyncIterator[bytes]:
        async with aiofiles.open(source, "rb") as handle:
            while True:
                chunk = await handle.read(_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk

    headers = _supabase_headers(content_type)
    headers["x-upsert"] = "false"
    async with httpx.AsyncClient(timeout=_SUPABASE_TIMEOUT) as client:
        response = await client.post(_object_url(stored_name), headers=headers, content=body())
    if response.status_code not in {200, 201}:
        raise RuntimeError(_storage_error(response))


def _r2_configured() -> bool:
    return bool(getattr(settings, "r2_bucket", "") and getattr(settings, "r2_endpoint", ""))


def _r2_should_use() -> bool:
    """Prefer Cloudflare R2 when configured (Cloudflare-first).

    If both R2 and Supabase are configured, R2 is preferred and Supabase is used
    as fallback on upload failure for reliability.
    """
    return _r2_configured() and not _s3_configured()


def _s3_should_use() -> bool:
    return _s3_configured()


def _r2_object_url(stored_name: str) -> str:
    endpoint = str(settings.r2_endpoint).rstrip("/")
    bucket = str(settings.r2_bucket)
    return f"https://{endpoint}/{bucket}/{quote(stored_name, safe='')}"


def _r2_headers(method: str, key: str, content_type: str = "") -> dict[str, str]:
    # For S3-compatible R2 presigned PUT/GET we rely on signed URL from boto3 when available.
    # If boto3 client wasn't initialized (e.g. credentials scheme differs), callers fall back.
    return {"Content-Type": content_type} if content_type else {}


async def _upload_to_r2(source: Path, stored_name: str, content_type: str) -> None:
    _init_r2_client()
    # Prefer boto3 S3 transfer if client is available.
    if _R2_CLIENT and _R2_BUCKET:
        try:
            _R2_CLIENT.upload_file(
                str(source),
                _R2_BUCKET,
                stored_name,
                ExtraArgs={"ContentType": content_type or "application/octet-stream"},
            )
            return
        except Exception as exc:
            logger.warning("R2 boto3 upload failed, trying HTTP PUT: %s", exc)

    # Fallback: presigned PUT URL if available, else direct unsigned PUT (only works on public buckets).
    upload_url = _r2_upload_url(stored_name, content_type)
    if not upload_url:
        # Last resort: direct URL (works only if bucket allows anonymous write; unlikely but safe to try)
        upload_url = _r2_object_url(stored_name)

    async def body() -> AsyncIterator[bytes]:
        async with aiofiles.open(source, "rb") as handle:
            while True:
                chunk = await handle.read(_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk

    headers = {"Content-Type": content_type or "application/octet-stream"}
    async with httpx.AsyncClient(timeout=_SUPABASE_TIMEOUT) as client:
        response = await client.put(upload_url, headers=headers, content=body())
    if response.status_code not in {200, 201, 204}:
        raise RuntimeError(f"R2 upload failed (HTTP {response.status_code}): {(response.text or '')[:200]}")


async def _upload_to_s3(source: Path, stored_name: str, content_type: str) -> None:
    _init_s3_client()
    if _S3_CLIENT and _S3_BUCKET:
        try:
            _S3_CLIENT.upload_file(
                str(source),
                _S3_BUCKET,
                stored_name,
                ExtraArgs={"ContentType": content_type or "application/octet-stream"},
            )
            return
        except Exception as exc:
            logger.warning("S3 boto3 upload failed, trying presigned PUT: %s", exc)
    upload_url = _s3_upload_url(stored_name, content_type)
    if not upload_url:
        raise RuntimeError("S3 upload URL not available.")

    async def body() -> AsyncIterator[bytes]:
        async with aiofiles.open(source, "rb") as handle:
            while True:
                chunk = await handle.read(_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk

    headers = {"Content-Type": content_type or "application/octet-stream"}
    async with httpx.AsyncClient(timeout=_SUPABASE_TIMEOUT) as client:
        response = await client.put(upload_url, headers=headers, content=body())
    if response.status_code not in {200, 201, 204}:
        raise RuntimeError(f"S3 upload failed (HTTP {response.status_code}): {(response.text or '')[:200]}")


async def create_download_url(stored_name: str) -> str:
    """Return a short-lived download URL for one stored object.

    Prefers S3-compatible storage (Tigris/B2/etc.), then R2, then Supabase.
    This supports the public agent file dropzone without requiring an API token.
    """
    if _s3_should_use():
        _init_s3_client()
        url = _s3_presigned_url(stored_name, _SUPABASE_SIGNED_URL_SECONDS)
        if url:
            return url
        if _S3_PUBLIC_URL:
            return f"{_S3_PUBLIC_URL.rstrip('/')}/{quote(stored_name, safe='')}"
    # Prefer R2 only when it's the active backend (Supabase not enabled).
    if _r2_should_use():
        _init_r2_client()
        url = _r2_presigned_url(stored_name, _SUPABASE_SIGNED_URL_SECONDS)
        if url:
            return url
        public_base = (settings.r2_public_url or "").rstrip("/")
        if public_base:
            return f"{public_base}/{quote(stored_name, safe='')}"
        return _r2_object_url(stored_name)

    # Supabase fallback
    url = (
        f"{supabase_base_url()}/object/sign/"
        f"{settings.supabase_storage_bucket}/{quote(stored_name, safe='')}"
    )
    async with httpx.AsyncClient(timeout=_SUPABASE_TIMEOUT) as client:
        response = await client.post(
            url,
            headers=_supabase_headers("application/json"),
            json={"expiresIn": _SUPABASE_SIGNED_URL_SECONDS},
        )
    if response.status_code == 404 or (
        response.status_code == 400
        and "not_found" in response.text.lower()
    ):
        raise StorageObjectMissing("Storage object not found.")
    if response.status_code >= 400:
        raise RuntimeError(_storage_error(response))

    signed = (response.json() or {}).get("signedURL") or ""
    if not signed:
        raise StorageObjectMissing("Supabase did not return a signed URL.")
    if signed.startswith(("http://", "https://")):
        return signed
    if signed.startswith("/"):
        return f"{supabase_base_url()}{signed}"
    return f"{supabase_base_url()}/{signed}"


async def delete_stored_file(stored_name: str) -> bool:
    """Delete bytes from remote storage or the local storage directory."""
    if _s3_should_use():
        _init_s3_client()
        if _S3_CLIENT and _S3_BUCKET:
            try:
                _S3_CLIENT.delete_object(Bucket=_S3_BUCKET, Key=stored_name)
                return True
            except Exception as exc:
                logger.warning("S3 delete failed for %s: %s", stored_name, exc)
    # Try R2 only when it's the active backend.
    if _r2_should_use():
        _init_r2_client()
        if _R2_CLIENT and _R2_BUCKET:
            try:
                _R2_CLIENT.delete_object(Bucket=_R2_BUCKET, Key=stored_name)
                return True
            except Exception as exc:
                logger.warning("R2 delete failed for %s: %s", stored_name, exc)

    if settings.supabase_storage_enabled:
        try:
            async with httpx.AsyncClient(timeout=_SUPABASE_TIMEOUT) as client:
                response = await client.delete(
                    _object_url(stored_name), headers=_supabase_headers()
                )
        except httpx.HTTPError as exc:
            logger.warning(
                "Remote storage delete failed for %s: %s", stored_name, type(exc).__name__
            )
            return False
        if response.status_code in {200, 204, 404}:
            return True
        logger.warning(
            "Remote storage delete for %s returned HTTP %s.", stored_name, response.status_code
        )
        return False

    try:
        path = storage_path(stored_name)
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return True
    except (OSError, ValueError) as exc:
        logger.warning("Could not remove agent file %s: %s", stored_name, exc)
        return False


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
        removed = await delete_stored_file(record.stored_name)
    except Exception as exc:  # defensive: metadata must still be removable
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
            if await delete_stored_file(record.stored_name):
                stats["bytes_reclaimed"] += record.size_bytes
                stats["expired"] += 1
                await db.delete(record)
            else:
                logger.warning(
                    "Keeping metadata for expired file %s; storage delete failed.", record.id
                )
        await db.commit()

        if clean_orphans and not settings.supabase_storage_enabled:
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


async def store_file_path(
    source_path: Path,
    stored_name: str,
    content_type: str,
    *,
    max_bytes: int | None = None,
) -> tuple[int, str]:
    """Store an existing local temp file in the configured backend."""
    import hashlib

    size = source_path.stat().st_size
    if max_bytes is not None and size > max_bytes:
        raise ValueError(f"Upload exceeds the {max_bytes} byte limit.")
    hasher = hashlib.sha256()
    async with aiofiles.open(source_path, "rb") as handle:
        while True:
            chunk = await handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    sha256 = hasher.hexdigest()
    if _s3_should_use():
        try:
            await _upload_to_s3(source_path, stored_name, content_type)
            await asyncio.to_thread(source_path.unlink, missing_ok=True)
        except Exception:
            if _r2_configured():
                logger.warning("S3 upload failed; falling back to R2.", exc_info=True)
                await _upload_to_r2(source_path, stored_name, content_type)
                await asyncio.to_thread(source_path.unlink, missing_ok=True)
            elif settings.supabase_storage_enabled:
                logger.warning("S3 upload failed; falling back to Supabase storage.", exc_info=True)
                await _upload_to_supabase(source_path, stored_name, content_type)
                await asyncio.to_thread(source_path.unlink, missing_ok=True)
            else:
                raise
    elif _r2_should_use():
        try:
            await _upload_to_r2(source_path, stored_name, content_type)
            await asyncio.to_thread(source_path.unlink, missing_ok=True)
        except Exception:
            if settings.supabase_storage_enabled:
                logger.warning("R2 upload failed; falling back to Supabase storage.", exc_info=True)
                await _upload_to_supabase(source_path, stored_name, content_type)
                await asyncio.to_thread(source_path.unlink, missing_ok=True)
            else:
                raise
    elif settings.supabase_storage_enabled:
        await _upload_to_supabase(source_path, stored_name, content_type)
        await asyncio.to_thread(source_path.unlink, missing_ok=True)
    else:
        destination = storage_path(stored_name)
        await asyncio.to_thread(os.replace, source_path, destination)
    return size, sha256


async def store_upload_stream(
    file_obj: Any,
    stored_name: str,
    content_type: str,
    max_bytes: int,
) -> tuple[int, str]:
    """Stream an upload to its final backend, returning (size, sha256).

    The bytes are always hashed while streaming. On hosted deployments they are
    then pushed to Supabase Storage; locally they are moved atomically into
    STORAGE_DIR. The temporary file is removed in all cases.
    """

    temp_path = _new_temp_path()
    try:
        size, sha256 = await write_upload_stream(file_obj, temp_path, max_bytes)
        if _s3_should_use():
            try:
                await _upload_to_s3(temp_path, stored_name, content_type)
            except Exception:
                if _r2_configured():
                    logger.warning("S3 upload failed; falling back to R2.", exc_info=True)
                    await _upload_to_r2(temp_path, stored_name, content_type)
                elif settings.supabase_storage_enabled:
                    logger.warning("S3 upload failed; falling back to Supabase storage.", exc_info=True)
                    await _upload_to_supabase(temp_path, stored_name, content_type)
                else:
                    raise
        elif _r2_should_use():
            try:
                await _upload_to_r2(temp_path, stored_name, content_type)
            except Exception:
                if settings.supabase_storage_enabled:
                    logger.warning("R2 upload failed; falling back to Supabase storage.", exc_info=True)
                    await _upload_to_supabase(temp_path, stored_name, content_type)
                else:
                    raise
        elif settings.supabase_storage_enabled:
            await _upload_to_supabase(temp_path, stored_name, content_type)
        else:
            destination = storage_path(stored_name)
            await asyncio.to_thread(os.replace, temp_path, destination)
        return size, sha256
    finally:
        await asyncio.to_thread(temp_path.unlink, missing_ok=True)


def make_token() -> str:
    return secrets.token_urlsafe(32)


def resolve_file_expiry(choice: str | None, *, default_days: int | None = None) -> datetime:
    """Resolve an upload retention choice to an expiry datetime."""

    value = (choice or "").strip().lower()
    if not value:
        days = settings.file_ttl_days if default_days is None else default_days
        return utcnow() + timedelta(days=days)
    if value in {"never", "none", "0"}:
        return NEVER_EXPIRY
    days = FILE_EXPIRY_CHOICES.get(value)
    if days is None:
        raise ValueError("Choose 1 day, 1 week, 1 month, or never.")
    return utcnow() + timedelta(days=days)


def expires_in_days(value: datetime | None) -> int | None:
    """Whole days left, or ``None`` for a never-expiring file."""

    if value is None:
        return None
    value = as_utc(value)
    if value.year >= 9999:
        return None
    remaining = max(0.0, (value - utcnow()).total_seconds())
    return max(0, math.ceil(remaining / 86400))


def expiry_label(value: datetime | None) -> str:
    if value is None or as_utc(value).year >= 9999:
        return "Never"
    remaining = expires_in_days(value)
    if not remaining:
        return "Expired"
    labels = {1: "1 day", 7: "1 week", 30: "1 month"}
    return labels.get(remaining, f"{remaining} days")


def build_download_command(url: str, filename: str) -> str:
    """A copy-paste curl command for the public download link."""

    return f"curl -L -o {shlex.quote(filename or 'download.bin')} {shlex.quote(url)}"


def new_expiry(days: int | None = None):
    if days is None:
        days = settings.file_ttl_days
    return utcnow() + timedelta(days=days)


async def cli_purge() -> None:
    from app.database import engine, init_db

    await init_db()
    stats = await purge_expired_files()
    print(json.dumps(stats, indent=2))
    await engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(cli_purge())
