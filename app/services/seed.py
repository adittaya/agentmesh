"""Bootstrap a default sandbox profile on ephemeral hosts."""

from __future__ import annotations

import logging

from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import SandboxProfile
from app.security import encrypt_secret

logger = logging.getLogger(__name__)


async def seed_default_profile() -> None:
    """Create one profile from env vars when the database is empty.

    Free hosts such as Render use an ephemeral filesystem. Re-seeding on each
    cold start keeps the curl workflow usable without a persistent database.
    Existing profiles are never modified or duplicated.
    """

    sandbox_id = settings.seed_csb_sandbox_id.strip()
    api_key = settings.seed_csb_api_key.strip()
    if not sandbox_id or not api_key:
        return

    async with AsyncSessionLocal() as db:
        existing = await db.scalar(select(SandboxProfile.id).limit(1))
        if existing is not None:
            return
        profile = SandboxProfile(
            name=(settings.seed_profile_name or "default").strip() or "default",
            csb_sandbox_id=sandbox_id,
            csb_api_key=encrypt_secret(api_key),
            status="active",
        )
        db.add(profile)
        await db.commit()
        logger.info("Seeded default sandbox profile %r.", profile.name)
