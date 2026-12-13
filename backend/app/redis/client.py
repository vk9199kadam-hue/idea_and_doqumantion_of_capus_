"""Async Redis client lifecycle and health probe using redis.asyncio."""

import asyncio
import logging
from redis.asyncio import Redis, from_url

from app.core.config import Settings

logger = logging.getLogger(__name__)

_redis_client: Redis | None = None


def init_redis(settings: Settings) -> Redis:
    """Initialize the shared async Redis client."""
    global _redis_client

    if _redis_client is None:
        timeout = max(0.5, float(settings.health_check_timeout_seconds))
        _redis_client = from_url(
            settings.redis_url.get_secret_value(),
            decode_responses=True,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
            health_check_interval=30,
        )
    return _redis_client


async def close_redis() -> None:
    """Close the async Redis client and connection pool."""
    global _redis_client

    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None


def get_redis_client() -> Redis:
    """Return the initialized async Redis client."""
    if _redis_client is None:
        raise RuntimeError("Redis client is not initialized.")
    return _redis_client


async def check_redis_health(timeout_seconds: float) -> bool:
    """Verify Redis connectivity via PING within timeout_seconds."""
    if _redis_client is None:
        return False

    try:
        pong = await asyncio.wait_for(_redis_client.ping(), timeout=timeout_seconds)
        return bool(pong)
    except Exception as exc:
        logger.warning("Redis readiness check failed (%s)", type(exc).__name__)
        return False
