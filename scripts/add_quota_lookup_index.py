"""Add the composite quota lookup index to the existing database.

Run once after deploying the model change:

    python scripts/add_quota_lookup_index.py

Safe to re-run: uses CREATE INDEX IF NOT EXISTS.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import text

from app.database import AsyncSessionLocal

logger = logging.getLogger(__name__)


async def main() -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_ai_quota_lookup "
                "ON ai_credential_model_quotas (credential_id, model_id, enabled)"
            )
        )
        await db.commit()
        logger.info("Composite quota lookup index ix_ai_quota_lookup ensured.")


if __name__ == "__main__":
    asyncio.run(main())
