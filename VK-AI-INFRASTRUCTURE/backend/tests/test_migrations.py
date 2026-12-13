"""Tests verifying Alembic upgrade, downgrade, and re-upgrade on disposable DB."""

import asyncio
import os
from pathlib import Path
from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parent.parent


def _alembic_config(test_db_url: str) -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", test_db_url)
    return cfg


async def _table_exists(db_url: str, table_name: str) -> bool:
    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT EXISTS ("
                    "  SELECT 1 FROM information_schema.tables "
                    "  WHERE table_schema = 'public' AND table_name = :table_name"
                    ")"
                ),
                {"table_name": table_name},
            )
            return bool(result.scalar_one())
    finally:
        await engine.dispose()


async def _verify_infra_metadata_rw(db_url: str) -> None:
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO infra_metadata (key, value) VALUES (:k, :v) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
                ),
                {"k": "pytest_probe", "v": "ok"},
            )
            row = await conn.execute(
                text("SELECT value FROM infra_metadata WHERE key = :k"),
                {"k": "pytest_probe"},
            )
            assert row.scalar_one() == "ok"
            await conn.execute(
                text("DELETE FROM infra_metadata WHERE key = :k"),
                {"k": "pytest_probe"},
            )
    finally:
        await engine.dispose()


def test_alembic_upgrade_downgrade_and_reupgrade() -> None:
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL must be set to run migration tests on disposable DB.")

    runtime_db_url = os.environ.get("DATABASE_URL", "").strip()
    assert test_db_url != runtime_db_url, "TEST_DATABASE_URL must be isolated from runtime DATABASE_URL."

    cfg = _alembic_config(test_db_url)

    # Start from a clean base, upgrade to head, verify table, downgrade to base, re-upgrade
    command.downgrade(cfg, "base")
    assert asyncio.run(_table_exists(test_db_url, "infra_metadata")) is False

    command.upgrade(cfg, "head")
    assert asyncio.run(_table_exists(test_db_url, "infra_metadata")) is True
    asyncio.run(_verify_infra_metadata_rw(test_db_url))

    command.downgrade(cfg, "base")
    assert asyncio.run(_table_exists(test_db_url, "infra_metadata")) is False

    command.upgrade(cfg, "head")
    assert asyncio.run(_table_exists(test_db_url, "infra_metadata")) is True
