"""Tests for health, liveness, readiness, credential separation, and secret safety."""

import os
from urllib.parse import urlparse
import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings


def _assert_no_secrets_in_payload(body_text: str) -> None:
    """Assert no DB/Redis DSNs, passwords, or internal credentials appear in response."""
    sensitive_fragments = [
        "postgresql://",
        "postgresql+psycopg://",
        "redis://",
        "@postgres",
        "@redis",
    ]
    for env_key in (
        "DATABASE_URL",
        "REDIS_URL",
        "MIGRATION_DATABASE_URL",
        "TEST_DATABASE_URL",
        "POSTGRES_PASSWORD",
        "VK_DB_APP_PASSWORD",
        "VK_DB_MIGRATION_PASSWORD",
        "REDIS_PASSWORD",
    ):
        val = os.environ.get(env_key)
        if val:
            sensitive_fragments.append(val)
            if "://" in val:
                parsed = urlparse(val)
                if parsed.password:
                    sensitive_fragments.append(parsed.password)
                if parsed.username:
                    sensitive_fragments.append(parsed.username)

    for fragment in sensitive_fragments:
        assert fragment not in body_text, f"Sensitive fragment leaked in response: {fragment!r}"


@pytest.mark.asyncio
async def test_health_live_returns_200(async_client: AsyncClient) -> None:
    response = await async_client.get("/health/live")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ok"
    assert payload["service"]
    assert payload["version"]
    assert payload["timestamp"]
    _assert_no_secrets_in_payload(response.text)


@pytest.mark.asyncio
async def test_health_ready_returns_200_when_dependencies_up(async_client: AsyncClient) -> None:
    response = await async_client.get("/health/ready")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "ready"
    assert payload["components"] == {"postgres": "up", "redis": "up"}
    _assert_no_secrets_in_payload(response.text)


@pytest.mark.asyncio
async def test_health_ready_returns_503_when_postgres_down(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _pg_down(_timeout: float) -> bool:
        return False

    monkeypatch.setattr("app.services.health_service.check_postgres_health", _pg_down)

    response = await async_client.get("/health/ready")
    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "not_ready"
    assert payload["components"]["postgres"] == "down"
    assert payload["components"]["redis"] == "up"
    _assert_no_secrets_in_payload(response.text)


@pytest.mark.asyncio
async def test_health_ready_returns_503_when_redis_down(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _redis_down(_timeout: float) -> bool:
        return False

    monkeypatch.setattr("app.services.health_service.check_redis_health", _redis_down)

    response = await async_client.get("/health/ready")
    assert response.status_code == 503
    payload = response.json()
    assert payload["status"] == "not_ready"
    assert payload["components"]["postgres"] == "up"
    assert payload["components"]["redis"] == "down"
    _assert_no_secrets_in_payload(response.text)


@pytest.mark.asyncio
async def test_health_summary_reports_healthy_and_degraded(
    async_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ok_resp = await async_client.get("/health")
    assert ok_resp.status_code == 200
    assert ok_resp.json()["status"] == "healthy"
    _assert_no_secrets_in_payload(ok_resp.text)

    async def _redis_down(_timeout: float) -> bool:
        return False

    monkeypatch.setattr("app.services.health_service.check_redis_health", _redis_down)
    deg_resp = await async_client.get("/health")
    assert deg_resp.status_code == 200
    assert deg_resp.json()["status"] == "degraded"
    assert deg_resp.json()["components"] == {"postgres": "up", "redis": "down"}
    _assert_no_secrets_in_payload(deg_resp.text)


@pytest.mark.asyncio
async def test_runtime_db_user_lacks_ddl_privileges() -> None:
    """Confirm runtime DATABASE_URL cannot create tables (restricted role)."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url.get_secret_value())
    try:
        async with engine.begin() as conn:
            with pytest.raises(ProgrammingError):
                await conn.execute(text("CREATE TABLE _should_fail_ddl_check (id INT)"))
    finally:
        await engine.dispose()
