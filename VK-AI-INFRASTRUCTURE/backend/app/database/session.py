"""Async SQLAlchemy 2.x engine using psycopg v3 async driver."""

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings

logger = logging.getLogger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def init_db(settings: Settings) -> AsyncEngine:
    """Initialize the shared async SQLAlchemy engine and session factory."""
    global _engine, _session_factory

    if _engine is None:
        connect_timeout = max(1, math.ceil(settings.health_check_timeout_seconds))
        _engine = create_async_engine(
            settings.database_url.get_secret_value(),
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=settings.db_pool_pre_ping,
            pool_recycle=settings.db_pool_recycle,
            connect_args={"connect_timeout": connect_timeout},
        )
        _session_factory = async_sessionmaker(
            bind=_engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return _engine


async def close_db() -> None:
    """Dispose the async SQLAlchemy engine pool."""
    global _engine, _session_factory

    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """Yield an async database session for FastAPI dependencies."""
    if _session_factory is None:
        raise RuntimeError("Database session factory is not initialized.")
    async with _session_factory() as session:
        yield session


async def check_postgres_health(timeout_seconds: float) -> bool:
    """Verify PostgreSQL connectivity via SELECT 1 within timeout_seconds."""
    if _engine is None:
        return False

    async def _probe() -> bool:
        async with _engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            return result.scalar_one() == 1

    try:
        return await asyncio.wait_for(_probe(), timeout=timeout_seconds)
    except Exception as exc:
        logger.warning("PostgreSQL readiness check failed (%s)", type(exc).__name__)
        return False
