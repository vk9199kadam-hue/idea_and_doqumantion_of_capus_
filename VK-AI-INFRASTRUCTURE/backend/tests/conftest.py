"""Pytest fixtures for Step 1 health and migration tests."""

from collections.abc import AsyncIterator
from httpx import ASGITransport, AsyncClient
import pytest_asyncio

from app.core.config import get_settings
from app.database.session import close_db, init_db
from app.main import app
from app.redis.client import close_redis, init_redis


@pytest_asyncio.fixture
async def async_client() -> AsyncIterator[AsyncClient]:
    """Yield an AsyncClient wired to initialized async DB and Redis pools."""
    get_settings.cache_clear()
    settings = get_settings()
    init_db(settings)
    init_redis(settings)
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client
    finally:
        await close_redis()
        await close_db()
