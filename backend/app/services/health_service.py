"""Health check orchestration with bounded timeouts."""

import asyncio
from datetime import datetime, timezone

from app.core.config import Settings
from app.database.session import check_postgres_health
from app.redis.client import check_redis_health
from app.schemas.health import DependencyStatus


async def check_dependencies(settings: Settings) -> tuple[bool, DependencyStatus, datetime]:
    """Check PostgreSQL and Redis concurrently within the configured timeout."""
    timeout = float(settings.health_check_timeout_seconds)
    pg_ok, redis_ok = await asyncio.gather(
        check_postgres_health(timeout),
        check_redis_health(timeout),
    )
    components = DependencyStatus(
        postgres="up" if pg_ok else "down",
        redis="up" if redis_ok else "down",
    )
    all_up = pg_ok and redis_ok
    return all_up, components, datetime.now(timezone.utc)
