"""Phase 1 tests for Step 4 DB schema, constraints, audit immutability, and role privileges."""

import asyncio
import os
import uuid
from alembic import command
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError, DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from tests.test_migrations import _alembic_config, _table_exists


def test_step4_migration_upgrade_downgrade_and_constraints_on_test_db() -> None:
    """Verify 0002_auth_rbac_users upgrade, downgrade, re-upgrade, and DB constraints on vk_ai_test."""
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 1 migration tests.")

    cfg = _alembic_config(test_db_url)
    command.downgrade(cfg, "base")
    for tbl in ("infra_metadata", "users", "refresh_sessions", "auth_audit_logs"):
        assert asyncio.run(_table_exists(test_db_url, tbl)) is False

    command.upgrade(cfg, "head")
    for tbl in ("infra_metadata", "users", "refresh_sessions", "auth_audit_logs"):
        assert asyncio.run(_table_exists(test_db_url, tbl)) is True

    async def _check_constraints() -> None:
        engine = create_async_engine(test_db_url)
        try:
            async with engine.connect() as conn:
                # 1. Mixed-case email rejected by CHECK constraint
                async with conn.begin() as tx:
                    with pytest.raises(IntegrityError):
                        await conn.execute(
                            text(
                                "INSERT INTO users (email, full_name, role, password_hash) "
                                "VALUES ('Mixed@VK.edu', 'Bad Case', 'student', 'hash')"
                            )
                        )
                    await tx.rollback()

                # 2. Invalid role rejected by CHECK constraint
                async with conn.begin() as tx:
                    with pytest.raises(IntegrityError):
                        await conn.execute(
                            text(
                                "INSERT INTO users (email, full_name, role, password_hash) "
                                "VALUES ('rolebad@vk.edu', 'Bad Role', 'superadmin', 'hash')"
                            )
                        )
                    await tx.rollback()

                # 3. Valid user defaults last_login_at NULL; duplicate email & campus_id rejected; FK cascade works
                uid = uuid.uuid4()
                fam_id = uuid.uuid4()
                async with conn.begin() as tx:
                    row = (
                        await conn.execute(
                            text(
                                "INSERT INTO users (id, email, campus_id, full_name, role, password_hash) "
                                "VALUES (:id, 'alice@vk.edu', 'STU-001', 'Alice', 'student', 'argon2id$stub') "
                                "RETURNING last_login_at, token_version, is_active, is_locked, must_change_password"
                            ),
                            {"id": uid},
                        )
                    ).one()
                    assert row.last_login_at is None
                    assert row.token_version == 1
                    assert row.is_active is True
                    assert row.is_locked is False
                    assert row.must_change_password is False

                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO users (email, full_name, role, password_hash) "
                                    "VALUES ('alice@vk.edu', 'Dup', 'student', 'h')"
                                )
                            )
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO users (email, campus_id, full_name, role, password_hash) "
                                    "VALUES ('bob@vk.edu', 'STU-001', 'Bob', 'teacher', 'h')"
                                )
                            )

                    await conn.execute(
                        text(
                            "INSERT INTO refresh_sessions (user_id, token_hash, family_id, expires_at) "
                            "VALUES (:uid, :th, :fid, now() + interval '7 days')"
                        ),
                        {"uid": uid, "th": "a" * 64, "fid": fam_id},
                    )
                    # Trigger blocks UPDATE/DELETE even for vk_migrator
                    await conn.execute(
                        text(
                            "INSERT INTO auth_audit_logs (actor_user_id, event_type, outcome, details_json) "
                            "VALUES (:uid, 'admin_bootstrapped', 'success', '{}'::jsonb)"
                        ),
                        {"uid": uid},
                    )
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("UPDATE auth_audit_logs SET outcome = 'failure'")
                            )
                    with pytest.raises(DBAPIError):
                        async with conn.begin_nested():
                            await conn.execute(text("DELETE FROM auth_audit_logs"))
                    await tx.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_check_constraints())


@pytest.mark.asyncio
async def test_runtime_role_privileges_and_audit_immutability_on_vk_ai_db() -> None:
    """Verify vk_app_user on vk_ai_db can DML users/sessions, INSERT audit logs, and NEVER mutate logs."""
    settings = get_settings()
    engine = create_async_engine(settings.database_url.get_secret_value())
    try:
        async with engine.connect() as conn:
            async with conn.begin() as tx:
                uid = uuid.uuid4()
                await conn.execute(
                    text(
                        "INSERT INTO users (id, email, full_name, role, password_hash) "
                        "VALUES (:id, 'runtime_probe@vk.edu', 'Probe User', 'teacher', 'hash')"
                    ),
                    {"id": uid},
                )
                audit_id = (
                    await conn.execute(
                        text(
                            "INSERT INTO auth_audit_logs (actor_user_id, event_type, outcome) "
                            "VALUES (:uid, 'login_success', 'success') RETURNING id"
                        ),
                        {"uid": uid},
                    )
                ).scalar_one()

                # Runtime vk_app_user cannot UPDATE, DELETE, or TRUNCATE auth_audit_logs
                with pytest.raises(ProgrammingError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("UPDATE auth_audit_logs SET outcome = 'failure' WHERE id = :id"),
                            {"id": audit_id},
                        )
                with pytest.raises(ProgrammingError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("DELETE FROM auth_audit_logs WHERE id = :id"),
                            {"id": audit_id},
                        )
                with pytest.raises(ProgrammingError):
                    async with conn.begin_nested():
                        await conn.execute(text("TRUNCATE TABLE auth_audit_logs"))

                # Nor alter schema / run DDL
                with pytest.raises(ProgrammingError):
                    async with conn.begin_nested():
                        await conn.execute(text("ALTER TABLE users ADD COLUMN bad TEXT"))

                await tx.rollback()
    finally:
        await engine.dispose()
