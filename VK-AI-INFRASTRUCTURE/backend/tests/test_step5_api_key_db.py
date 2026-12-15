"""Phase 5.2 tests for Step 5 ApiKey ORM model, migration 0003_api_keys, constraints, and DB grants."""

import asyncio
import os
import uuid
from alembic import command
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.models import ApiKey, ApiKeyStatus, ApiKeyTier
from tests.test_migrations import _alembic_config, _table_exists


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 5.2 DB tests on vk_ai_test.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url, "TEST_DATABASE_URL must be isolated from runtime DATABASE_URL."
    return url


def test_step5_migration_0003_upgrade_downgrade_and_reupgrade_on_test_db() -> None:
    """Verify 0003_api_keys upgrades cleanly from 0002, downgrades cleanly, and re-upgrades."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)

    # Start deterministically from 0002_auth_rbac_users even if an earlier test left DB at head
    if asyncio.run(_table_exists(test_db_url, "api_keys")):
        command.downgrade(cfg, "0002_auth_rbac_users")
    else:
        command.upgrade(cfg, "0002_auth_rbac_users")
    assert asyncio.run(_table_exists(test_db_url, "users")) is True
    assert asyncio.run(_table_exists(test_db_url, "api_keys")) is False

    command.upgrade(cfg, "head")
    assert asyncio.run(_table_exists(test_db_url, "api_keys")) is True

    # Downgrade one step back to 0002 must drop api_keys without harming Step 4 tables
    command.downgrade(cfg, "0002_auth_rbac_users")
    assert asyncio.run(_table_exists(test_db_url, "api_keys")) is False
    assert asyncio.run(_table_exists(test_db_url, "users")) is True
    assert asyncio.run(_table_exists(test_db_url, "refresh_sessions")) is True
    assert asyncio.run(_table_exists(test_db_url, "auth_audit_logs")) is True

    # Re-upgrade to head restores api_keys
    command.upgrade(cfg, "head")
    assert asyncio.run(_table_exists(test_db_url, "api_keys")) is True


def test_api_key_constraints_indexes_and_fk_behaviors_on_test_db() -> None:
    """Verify Tier 1/2 constraints, prefix/status/version checks, uniqueness, indexes, and FKs."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")

    async def _run_checks() -> None:
        engine = create_async_engine(test_db_url)
        try:
            async with engine.connect() as conn:
                async with conn.begin() as tx:
                    # Seed two users cleanly
                    owner_id = uuid.uuid4()
                    actor_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO users (id, email, full_name, role, password_hash) "
                            "VALUES (:id1, :e1, 'Owner User', 'student', 'h1'), "
                            "(:id2, :e2, 'Actor Admin', 'admin', 'h2')"
                        ),
                        {
                            "id1": owner_id,
                            "e1": f"owner-{uuid.uuid4().hex[:8]}@vk.edu",
                            "id2": actor_id,
                            "e2": f"actor-{uuid.uuid4().hex[:8]}@vk.edu",
                        },
                    )

                    # 1. Valid Tier 1 insertion
                    t1_id = uuid.uuid4()
                    t1_hash = "1" * 64
                    await conn.execute(
                        text(
                            "INSERT INTO api_keys (id, key_hash, hmac_key_version, key_prefix, tier, status, "
                            "service_name, name, description, allowed_models, created_by_user_id, revoked_by_user_id) "
                            "VALUES (:id, :kh, 1, 'vk-campus-abcdef012345', :tier, :status, "
                            "'college-chatbot', 'Chatbot Key', 'Service key', CAST(:models AS jsonb), :actor, :actor)"
                        ),
                        {
                            "id": t1_id,
                            "kh": t1_hash,
                            "tier": ApiKeyTier.TIER1.value,
                            "status": ApiKeyStatus.ACTIVE.value,
                            "models": '["vk-campus-default"]',
                            "actor": actor_id,
                        },
                    )

                    # 2. Valid Tier 2 insertion
                    t2_id = uuid.uuid4()
                    t2_hash = "2" * 64
                    await conn.execute(
                        text(
                            "INSERT INTO api_keys (id, key_hash, hmac_key_version, key_prefix, tier, status, "
                            "owner_user_id, name, created_by_user_id) "
                            "VALUES (:id, :kh, 1, 'vk-user-012345abcdef', :tier, :status, "
                            ":owner, 'Laptop CLI Key', :owner)"
                        ),
                        {
                            "id": t2_id,
                            "kh": t2_hash,
                            "tier": ApiKeyTier.TIER2.value,
                            "status": ApiKeyStatus.ACTIVE.value,
                            "owner": owner_id,
                        },
                    )

                    # 3. Duplicate key_hash rejected
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text(
                                    "INSERT INTO api_keys (key_hash, key_prefix, tier, service_name, name) "
                                    "VALUES (:kh, 'vk-campus-999999999999', 'tier1', 'svc-dup', 'Dup')"
                                ),
                                {"kh": t1_hash},
                            )

                    # 4. Invalid tier, status, prefix, and hmac_key_version rejected
                    bad_inserts = [
                        # Invalid tier
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, service_name, name) "
                            "VALUES (:kh, 'vk-campus-aaaaaaaaaaaa', 'tier3', 'svc', 'Bad Tier')",
                            {"kh": "a" * 64},
                        ),
                        # Invalid status
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, status, service_name, name) "
                            "VALUES (:kh, 'vk-campus-bbbbbbbbbbbb', 'tier1', 'expired', 'svc', 'Bad Status')",
                            {"kh": "b" * 64},
                        ),
                        # Wrong prefix for tier1 (uses vk-user-)
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, service_name, name) "
                            "VALUES (:kh, 'vk-user-cccccccccccc', 'tier1', 'svc', 'Bad Prefix 1')",
                            {"kh": "c" * 64},
                        ),
                        # Non-hex / bad length prefix for tier2
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, owner_user_id, name) "
                            "VALUES (:kh, 'vk-user-nothex!', 'tier2', :owner, 'Bad Prefix 2')",
                            {"kh": "d" * 64, "owner": owner_id},
                        ),
                        # hmac_key_version < 1
                        (
                            "INSERT INTO api_keys (key_hash, hmac_key_version, key_prefix, tier, service_name, name) "
                            "VALUES (:kh, 0, 'vk-campus-eeeeeeeeeeee', 'tier1', 'svc', 'Bad Ver')",
                            {"kh": "e" * 64},
                        ),
                        # Tier 1 with non-null owner_user_id
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, owner_user_id, service_name, name) "
                            "VALUES (:kh, 'vk-campus-ffffffffffff', 'tier1', :owner, 'svc', 'Bad T1 Owner')",
                            {"kh": "f" * 64, "owner": owner_id},
                        ),
                        # Tier 1 with whitespace service_name
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, service_name, name) "
                            "VALUES (:kh, 'vk-campus-123456123456', 'tier1', '   ', 'Bad T1 Blank')",
                            {"kh": "3" * 64},
                        ),
                        # Tier 2 with NULL owner_user_id
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, name) "
                            "VALUES (:kh, 'vk-user-123456123456', 'tier2', 'Bad T2 No Owner')",
                            {"kh": "4" * 64},
                        ),
                        # Tier 2 with non-null service_name
                        (
                            "INSERT INTO api_keys (key_hash, key_prefix, tier, owner_user_id, service_name, name) "
                            "VALUES (:kh, 'vk-user-654321654321', 'tier2', :owner, 'svc', 'Bad T2 Svc')",
                            {"kh": "5" * 64, "owner": owner_id},
                        ),
                    ]
                    for sql_stmt, params in bad_inserts:
                        with pytest.raises(IntegrityError):
                            async with conn.begin_nested():
                                await conn.execute(text(sql_stmt), params)

                    # 5. Rotation self-referencing FK + ON DELETE SET NULL
                    t1_rot_id = uuid.uuid4()
                    await conn.execute(
                        text(
                            "INSERT INTO api_keys (id, key_hash, key_prefix, tier, status, service_name, name, rotated_from_key_id) "
                            "VALUES (:id, :kh, 'vk-campus-777777777777', 'tier1', 'active', 'college-chatbot', 'Rotated Key', :from_id)"
                        ),
                        {"id": t1_rot_id, "kh": "7" * 64, "from_id": t1_id},
                    )
                    await conn.execute(
                        text(
                            "UPDATE api_keys SET status = 'rotated', replaced_by_key_id = :to_id WHERE id = :id"
                        ),
                        {"to_id": t1_rot_id, "id": t1_id},
                    )
                    await conn.execute(text("DELETE FROM api_keys WHERE id = :id"), {"id": t1_rot_id})
                    replaced_after = (
                        await conn.execute(
                            text("SELECT replaced_by_key_id FROM api_keys WHERE id = :id"),
                            {"id": t1_id},
                        )
                    ).scalar_one()
                    assert replaced_after is None

                    # 6. User FK ON DELETE RESTRICT blocks deleting owner of Tier 2 key
                    with pytest.raises(IntegrityError):
                        async with conn.begin_nested():
                            await conn.execute(
                                text("DELETE FROM users WHERE id = :id"),
                                {"id": owner_id},
                            )

                    # 7. Optional actor FKs ON DELETE SET NULL clear created_by/revoked_by cleanly
                    await conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": actor_id})
                    t1_actors = (
                        await conn.execute(
                            text(
                                "SELECT created_by_user_id, revoked_by_user_id FROM api_keys WHERE id = :id"
                            ),
                            {"id": t1_id},
                        )
                    ).one()
                    assert t1_actors.created_by_user_id is None
                    assert t1_actors.revoked_by_user_id is None

                    # 8. Verify all required indexes exist
                    idx_rows = (
                        await conn.execute(
                            text(
                                "SELECT indexname FROM pg_indexes "
                                "WHERE schemaname = 'public' AND tablename = 'api_keys'"
                            )
                        )
                    ).scalars().all()
                    for expected_idx in (
                        "ix_api_keys_tier",
                        "ix_api_keys_owner_user_id",
                        "ix_api_keys_service_name",
                        "ix_api_keys_status",
                        "ix_api_keys_expires_at",
                        "ix_api_keys_hmac_key_version",
                    ):
                        assert expected_idx in idx_rows

                    await tx.rollback()
        finally:
            await engine.dispose()

    asyncio.run(_run_checks())


@pytest.mark.asyncio
async def test_api_keys_runtime_and_public_privileges_on_vk_ai_db() -> None:
    """Verify vk_app_user has SELECT/INSERT/UPDATE only (no DELETE/TRUNCATE) and PUBLIC has no DELETE/TRUNCATE on live vk_ai_db."""
    settings = get_settings()
    assert ApiKey.__tablename__ == "api_keys"

    engine = create_async_engine(settings.database_url.get_secret_value())
    try:
        async with engine.connect() as conn:
            async with conn.begin() as tx:
                # Inspect PostgreSQL grant matrix
                grant_rows = (
                    await conn.execute(
                        text(
                            "SELECT grantee, privilege_type "
                            "FROM information_schema.role_table_grants "
                            "WHERE table_schema = 'public' AND table_name = 'api_keys' "
                            "AND grantee IN ('vk_app_user', 'PUBLIC')"
                        )
                    )
                ).all()
                app_privs = {r.privilege_type for r in grant_rows if r.grantee == "vk_app_user"}
                pub_privs = {r.privilege_type for r in grant_rows if r.grantee == "PUBLIC"}

                assert app_privs == {"SELECT", "INSERT", "UPDATE"}
                assert "DELETE" not in app_privs
                assert "TRUNCATE" not in app_privs
                assert "DELETE" not in pub_privs
                assert "TRUNCATE" not in pub_privs

                has_public_delete = (
                    await conn.execute(
                        text("SELECT has_table_privilege('public', 'api_keys', 'DELETE')")
                    )
                ).scalar_one()
                has_public_truncate = (
                    await conn.execute(
                        text("SELECT has_table_privilege('public', 'api_keys', 'TRUNCATE')")
                    )
                ).scalar_one()
                assert has_public_delete is False
                assert has_public_truncate is False

                # Verify runtime SELECT / INSERT / UPDATE succeed inside rolled-back tx
                probe_id = uuid.uuid4()
                await conn.execute(
                    text(
                        "INSERT INTO api_keys (id, key_hash, hmac_key_version, key_prefix, tier, service_name, name) "
                        "VALUES (:id, :kh, 1, 'vk-campus-001122334455', 'tier1', 'priv-probe', 'Priv Probe')"
                    ),
                    {"id": probe_id, "kh": "9" * 64},
                )
                selected = (
                    await conn.execute(
                        text("SELECT name FROM api_keys WHERE id = :id"),
                        {"id": probe_id},
                    )
                ).scalar_one()
                assert selected == "Priv Probe"

                await conn.execute(
                    text("UPDATE api_keys SET status = 'revoked', revocation_reason = 'test' WHERE id = :id"),
                    {"id": probe_id},
                )

                # Runtime DELETE and TRUNCATE must be denied
                with pytest.raises(ProgrammingError):
                    async with conn.begin_nested():
                        await conn.execute(
                            text("DELETE FROM api_keys WHERE id = :id"),
                            {"id": probe_id},
                        )

                with pytest.raises(ProgrammingError):
                    async with conn.begin_nested():
                        await conn.execute(text("TRUNCATE TABLE api_keys"))

                await tx.rollback()
    finally:
        await engine.dispose()
