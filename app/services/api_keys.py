"""Generated control-plane API keys.

Keys are shown once when created, stored as a SHA-256 hash for authentication,
and kept in encrypted form so the dashboard can rebuild the tokenized
``/agent.md`` URL later. The encrypted copy is never returned by the API.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, as_utc, utcnow
from app.project_context import get_project_id
from app.security import (
    ALL_SCOPES,
    API_KEY_PREFIX,
    decrypt_secret,
    encrypt_secret,
    hash_api_key,
    normalize_scopes,
)

EXPIRY_CHOICES: dict[str, int | None] = {
    "1d": 1,
    "7d": 7,
    "30d": 30,
    "never": None,
}


EXPIRY_OPTIONS: list[tuple[str, str]] = [
    ("1d", "1 day"),
    ("7d", "1 week"),
    ("30d", "1 month"),
    ("never", "Never expires"),
]


SCOPE_OPTIONS: list[tuple[str, str]] = [
    ("*", "Full access (all capabilities)"),
    ("sandbox", "Sandbox compute & orchestration targets"),
    ("files", "File uploads & downloads (agent files)"),
    ("orchestrate", "Parallel orchestration"),
    ("integrations", "Integration registry & tool discovery"),
    ("colab", "Google Colab GPU MCP"),
    ("universal_api", "Universal API Bridge"),
    ("github_mcp", "GitHub MCP"),
    ("google_drive", "Google Drive MCP"),
    ("packages", "Package downloader & offline installs"),
    ("admin", "Administrative/platform access"),
]


def scope_labels(scopes: list[str] | str | None) -> list[str]:
    normalized = normalize_scopes(scopes)
    if ALL_SCOPES in normalized:
        return ["Full access"]
    labels = []
    label_map = {value: label for value, label in SCOPE_OPTIONS}
    for scope in normalized:
        labels.append(label_map.get(scope, scope))
    return labels or ["No access"]


def expiry_from_choice(choice: str | None) -> datetime | None:
    """Resolve a form value to an expiry datetime, or ``None`` for never."""

    value = (choice or "7d").strip().lower()
    if value in {"never", "none", "0"}:
        return None
    days = EXPIRY_CHOICES.get(value)
    if days is None:
        raise ValueError("Choose 1 day, 1 week, 1 month, or never.")
    return utcnow() + timedelta(days=days)


def generate_api_key() -> str:
    return f"{API_KEY_PREFIX}{secrets.token_urlsafe(32)}"


def key_prefix(raw: str) -> str:
    return raw[:12]


async def create_api_key(
    db: AsyncSession,
    *,
    name: str,
    expires_in: str | None,
    scopes: str | list[str] | tuple[str, ...] | None = None,
    provider: str | None = None,
) -> tuple[ApiKey, str]:
    """Create a key and return ``(record, plaintext_once)``."""

    clean_name = " ".join((name or "").split()).strip()
    if not clean_name:
        raise ValueError("Give the key a name.")
    if len(clean_name) > 120:
        raise ValueError("Key names are limited to 120 characters.")

    raw = generate_api_key()
    normalized_scopes = normalize_scopes(scopes)
    record = ApiKey(
        project_id=get_project_id(db),
        name=clean_name,
        prefix=key_prefix(raw),
        key_hash=hash_api_key(raw),
        key_encrypted=encrypt_secret(raw),
        scopes=",".join(normalized_scopes),
        provider=provider,
        expires_at=expiry_from_choice(expires_in),
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record, raw


async def list_api_keys(db: AsyncSession) -> list[ApiKey]:
    return list(
        (
            await db.scalars(
                select(ApiKey)
                .where(ApiKey.project_id == get_project_id(db))
                .order_by(ApiKey.created_at.desc())
            )
        ).all()
    )


async def revoke_api_key(db: AsyncSession, key_id: str) -> ApiKey | None:
    record = await db.get(ApiKey, key_id)
    if record is None or record.project_id != get_project_id(db):
        return None
    if record.revoked_at is None:
        record.revoked_at = utcnow()
        await db.commit()
    return record


async def revoke_api_keys(db: AsyncSession, key_ids: list[str]) -> int:
    """Revoke multiple API keys by ID. Returns the count of keys actually revoked."""
    revoked = 0
    project_id = get_project_id(db)
    for key_id in key_ids:
        record = await db.get(ApiKey, key_id)
        if record is None or record.project_id != project_id:
            continue
        if record.revoked_at is None:
            record.revoked_at = utcnow()
            revoked += 1
    if revoked:
        await db.commit()
    return revoked


def key_status(record: ApiKey) -> str:
    if record.revoked_at is not None:
        return "revoked"
    if record.expires_at is not None and as_utc(record.expires_at) <= utcnow():
        return "expired"
    return "active"


def reveal_key(record: ApiKey) -> str | None:
    """Decrypt the stored key for URL generation, or ``None`` if unavailable."""

    try:
        return decrypt_secret(record.key_encrypted)
    except Exception:
        return None


def build_mcp_url(base_url: str, raw_key: str) -> str:
    return f"{base_url.rstrip('/')}/agent.md?token={quote(raw_key, safe='')}"


def key_rows(records: list[ApiKey], base_url: str) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for record in records:
        raw = reveal_key(record)
        scopes = normalize_scopes(getattr(record, "scopes", ALL_SCOPES))
        rows.append(
            {
                "record": record,
                "status": key_status(record),
                "provider": getattr(record, "provider", None),
                "mcp_url": build_mcp_url(base_url, raw) if raw else None,
                "scopes": scopes,
                "scope_labels": scope_labels(scopes),
            }
        )
    return rows
