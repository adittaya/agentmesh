"""Platform bearer tokens scoped to a single model profile.

A profile token is the credential an application uses to call AgentMesh's
``/v1`` gateway as one specific profile. It is generated on the profile page,
shown in plaintext exactly once, stored only as a SHA-256 hash, and removed
permanently when deleted (or when its profile is deleted). The token grants
only ``ai_gateway`` access; the gateway and bridge further restrict it to the
profile's provider and model.
"""

from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import AIProfileToken
from app.project_context import get_project_id
from app.security import hash_api_key
from app.templating import datetime_utc, timeago

PROFILE_TOKEN_PREFIX = "am_pt_"


def generate_profile_token() -> str:
    return f"{PROFILE_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


def token_prefix(raw: str) -> str:
    return raw[:12]


async def create_profile_token(
    db: AsyncSession, profile_id: str, *, name: str = ""
) -> tuple[AIProfileToken, str]:
    """Create a profile-scoped bearer token and return ``(record, plaintext)``."""

    clean_name = " ".join((name or "").split()).strip()[:120]
    raw = generate_profile_token()
    record = AIProfileToken(
        project_id=get_project_id(db),
        profile_id=profile_id,
        name=clean_name or "Profile token",
        prefix=token_prefix(raw),
        key_hash=hash_api_key(raw),
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record, raw


async def list_profile_tokens(db: AsyncSession, profile_id: str) -> list[AIProfileToken]:
    return list(
        (
            await db.scalars(
                select(AIProfileToken)
                .where(
                    AIProfileToken.project_id == get_project_id(db),
                    AIProfileToken.profile_id == profile_id,
                )
                .order_by(AIProfileToken.created_at.desc())
            )
        ).all()
    )


async def delete_profile_token(db: AsyncSession, profile_id: str, token_id: str) -> bool:
    record = await db.scalar(
        select(AIProfileToken).where(
            AIProfileToken.id == token_id,
            AIProfileToken.profile_id == profile_id,
            AIProfileToken.project_id == get_project_id(db),
        )
    )
    if record is None:
        return False
    await db.delete(record)
    await db.commit()
    return True


async def delete_profile_tokens(db: AsyncSession, profile_id: str) -> None:
    await db.execute(
        delete(AIProfileToken).where(
            AIProfileToken.profile_id == profile_id,
            AIProfileToken.project_id == get_project_id(db),
        )
    )


async def find_valid_profile_token(db: AsyncSession, raw: str | None) -> AIProfileToken | None:
    if not raw:
        return None
    return await db.scalar(
        select(AIProfileToken).where(
            AIProfileToken.key_hash == hash_api_key(raw),
            AIProfileToken.project_id == get_project_id(db),
        )
    )


def token_rows(records: list[AIProfileToken]) -> list[dict[str, Any]]:
    return [
        {
            "record": row,
            "created": datetime_utc(row.created_at),
            "last_used": timeago(row.last_used_at),
        }
        for row in records
    ]
