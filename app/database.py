"""Async SQLAlchemy engine and session management."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(
    settings.database_url,
    echo=False,
    future=True,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
        """Enable WAL + foreign keys for better concurrent reads and integrity."""

        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()


async def get_db() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def _ensure_schema_compat(connection) -> None:
    """Best-effort additive schema updates for deployments without migrations."""
    statements = [
        "ALTER TABLE api_keys ADD COLUMN scopes VARCHAR(500) NOT NULL DEFAULT '*'",
    ]
    for stmt in statements:
        try:
            await connection.exec_driver_sql(stmt)
        except Exception:
            # Column/table may already exist or backend may differ; ignore.
            pass


async def init_db() -> None:
    """Create tables on first run.

    The project intentionally keeps deployment simple. For schema changes after
    launch, add Alembic migrations rather than dropping the SQLite database.
    """

    # Import models so all metadata is registered before create_all.
    from app import models  # noqa: F401

    settings.ensure_directories()
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await _ensure_schema_compat(connection)
