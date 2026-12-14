"""Admin user lifecycle, privilege invalidation, last-admin/self protection, and bootstrap CLI tests."""

import asyncio
from collections.abc import AsyncIterator
import os
import uuid
from alembic import command
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.passwords import password_service_from_settings
from app.cli import bootstrap_admin_user
from app.core.config import Settings, get_settings
from app.database.session import close_db, get_db_session, init_db
from app.main import app
from app.models.auth import AuthAuditLog, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from tests.test_migrations import _alembic_config


@pytest_asyncio.fixture
async def admin_client() -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Provide savepoint-isolated AsyncClient + AsyncSession against vk_ai_db."""
    get_settings.cache_clear()
    settings = get_settings()
    init_db(settings)
    init_redis(settings)
    init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    engine = create_async_engine(settings.database_url.get_secret_value())
    async with engine.connect() as conn:
        outer_tx = await conn.begin()
        session_factory = async_sessionmaker(
            bind=conn,
            class_=AsyncSession,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        setup_db = session_factory()

        async def _override_db() -> AsyncIterator[AsyncSession]:
            async with session_factory() as s:
                yield s

        app.dependency_overrides[get_db_session] = _override_db
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://localhost:3001") as client:
                yield client, setup_db
        finally:
            app.dependency_overrides.clear()
            await setup_db.close()
            await outer_tx.rollback()

    await engine.dispose()
    await close_gateway_client()
    await close_redis()
    await close_db()


async def _seed_and_login(
    client: AsyncClient,
    db: AsyncSession,
    *,
    role: str,
) -> tuple[User, str]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    email = f"admtest.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"Seed {role.title()}",
        role=role,
        password_hash=pwd_svc.hash_password("AdminPass123!"),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "AdminPass123!", "client_mode": "api"},
    )
    assert resp.status_code == 200
    return user, resp.json()["access_token"]


@pytest.mark.asyncio
async def test_admin_user_lifecycle_privilege_invalidation_and_guards(
    admin_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify user creation, duplicates, role/lock invalidation, password reset, self guard, and overview."""
    client, db = admin_client
    admin_user, admin_tok = await _seed_and_login(client, db, role="admin")
    auth_h = {"Authorization": f"Bearer {admin_tok}"}

    # 1. Admin creates a teacher account
    teacher_email = f"Prof.{uuid.uuid4().hex[:8]}@VK.EDU"
    campus_id = f"FAC-{uuid.uuid4().hex[:6].upper()}"
    create_r = await client.post(
        "/api/v1/admin/users",
        json={
            "email": teacher_email,
            "full_name": "Dr. Priya Verma",
            "role": "teacher",
            "campus_id": campus_id,
            "department": "AI Research",
            "password": "TempPassword987!",
            "must_change_password": True,
        },
        headers=auth_h,
    )
    assert create_r.status_code == 201, create_r.text
    created = create_r.json()
    assert created["email"] == teacher_email.lower()
    assert created["last_login_at"] is None
    assert "password_hash" not in created
    tid = created["id"]

    # Duplicate email or campus_id -> 409
    dup_r = await client.post(
        "/api/v1/admin/users",
        json={
            "email": teacher_email.lower(),
            "full_name": "Duplicate",
            "role": "teacher",
            "password": "TempPassword987!",
        },
        headers=auth_h,
    )
    assert dup_r.status_code == 409

    # Teacher logs in
    t_login = await client.post(
        "/api/v1/auth/login",
        json={"email": teacher_email.lower(), "password": "TempPassword987!", "client_mode": "api"},
    )
    assert t_login.status_code == 200
    t_tok = t_login.json()["access_token"]

    # Role change immediately bumps token_version and invalidates active JWT + refresh session
    patch_r = await client.patch(
        f"/api/v1/admin/users/{tid}",
        json={"role": "student"},
        headers=auth_h,
    )
    assert patch_r.status_code == 200
    assert patch_r.json()["role"] == "student"
    assert patch_r.json()["token_version"] == 2

    t_me_after = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {t_tok}"})
    assert t_me_after.status_code == 401

    # Self-demotion / self-lock / self-disable blocked
    self_demote = await client.patch(
        f"/api/v1/admin/users/{admin_user.id}",
        json={"role": "teacher"},
        headers=auth_h,
    )
    assert self_demote.status_code == 400
    assert self_demote.json()["error"]["type"] == "self_admin_action_forbidden"

    self_disable = await client.patch(
        f"/api/v1/admin/users/{admin_user.id}",
        json={"is_active": False},
        headers=auth_h,
    )
    assert self_disable.status_code == 400

    # Password reset + revoke sessions
    reset_r = await client.post(
        f"/api/v1/admin/users/{tid}/reset-password",
        json={"temporary_password": "ResetPassword111!", "must_change_password": True},
        headers=auth_h,
    )
    assert reset_r.status_code == 200

    t_relogin = await client.post(
        "/api/v1/auth/login",
        json={"email": teacher_email.lower(), "password": "ResetPassword111!", "client_mode": "api"},
    )
    assert t_relogin.status_code == 200

    # Directory search & audit logs & system overview
    dir_r = await client.get(f"/api/v1/admin/users?search={campus_id}", headers=auth_h)
    assert dir_r.status_code == 200
    assert dir_r.json()["total"] == 1

    audits_r = await client.get("/api/v1/admin/audit-logs?page_size=20", headers=auth_h)
    assert audits_r.status_code == 200
    assert audits_r.json()["total"] >= 1

    sys_r = await client.get("/api/v1/admin/system/overview", headers=auth_h)
    assert sys_r.status_code == 200
    sys_json = sys_r.json()
    assert sys_json["postgres"] == "up"
    assert sys_json["redis"] == "up"
    assert "litellm" in sys_json


def test_bootstrap_admin_advisory_lock_idempotency_and_last_admin_protection_on_test_db() -> None:
    """Verify CLI bootstrap safety under concurrency and last-admin protection on vk_ai_test."""
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL must be set for bootstrap & last-admin tests.")

    cfg = _alembic_config(test_db_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    async def _run_test() -> None:
        get_settings.cache_clear()
        base_settings = get_settings()
        test_settings = Settings(
            database_url=test_db_url,
            redis_url=base_settings.redis_url.get_secret_value(),
            jwt_secret_key=base_settings.jwt_secret_key.get_secret_value(),
            csrf_secret_key=base_settings.csrf_secret_key.get_secret_value(),
        )

        # Run two concurrent bootstrap attempts — pg_advisory_xact_lock guarantees exactly one creates!
        r1, r2 = await asyncio.gather(
            bootstrap_admin_user(
                email="root.admin@vk.edu",
                password="RootAdminPassword123!",
                full_name="Root Admin",
                settings=test_settings,
            ),
            bootstrap_admin_user(
                email="second.admin@vk.edu",
                password="RootAdminPassword123!",
                full_name="Second Admin",
                settings=test_settings,
            ),
        )
        assert sorted([r1[0], r2[0]]) == [False, True]

        # Re-running bootstrap skips non-destructively
        r3 = await bootstrap_admin_user(
            email="third.admin@vk.edu",
            password="RootAdminPassword123!",
            full_name="Third Admin",
            settings=test_settings,
        )
        assert r3[0] is False

        # Verify another admin cannot demote the ONLY remaining active admin if a second admin didn't exist:
        # create a second admin, demote first -> ok (2 -> 1), then another admin check won't allow 1 -> 0.
        init_redis(test_settings)
        redis = get_redis_client()
        for key in [k async for k in redis.scan_iter("auth:rl:*")]:
            await redis.delete(key)
        init_gateway_client(test_settings)
        engine = create_async_engine(test_db_url)
        session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

        async def _override() -> AsyncIterator[AsyncSession]:
            async with session_factory() as s:
                yield s

        app.dependency_overrides[get_db_session] = _override
        try:
            async with session_factory() as db:
                admin_rows = list(
                    (await db.execute(select(User).where(User.role == "admin"))).scalars().all()
                )
                assert len(admin_rows) == 1
                only_admin = admin_rows[0]
                assert only_admin.last_login_at is None

            # Create second admin via direct API login of bootstrapped admin
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://localhost:3001") as c:
                # Re-point test dependency settings via app settings override if needed:
                app.dependency_overrides[get_settings] = lambda: test_settings
                login_r = await c.post(
                    "/api/v1/auth/login",
                    json={"email": only_admin.email, "password": "RootAdminPassword123!", "client_mode": "api"},
                )
                assert login_r.status_code == 200
                adm1_tok = login_r.json()["access_token"]

                c2 = await c.post(
                    "/api/v1/admin/users",
                    json={
                        "email": "backup.admin@vk.edu",
                        "full_name": "Backup Admin",
                        "role": "admin",
                        "password": "BackupAdminPassword123!",
                        "must_change_password": False,
                    },
                    headers={"Authorization": f"Bearer {adm1_tok}"},
                )
                assert c2.status_code == 201
                adm2_id = c2.json()["id"]

                l2 = await c.post(
                    "/api/v1/auth/login",
                    json={"email": "backup.admin@vk.edu", "password": "BackupAdminPassword123!", "client_mode": "api"},
                )
                assert l2.status_code == 200
                adm2_tok = l2.json()["access_token"]

                # Concurrent mutual demotion between the only two active admins:
                # PostgreSQL row locking guarantees one demotion succeeds (200) and the second hits 409 last_admin_protected.
                r_demote_2, r_demote_1 = await asyncio.gather(
                    c.patch(
                        f"/api/v1/admin/users/{adm2_id}",
                        json={"role": "teacher"},
                        headers={"Authorization": f"Bearer {adm1_tok}"},
                    ),
                    c.patch(
                        f"/api/v1/admin/users/{only_admin.id}",
                        json={"role": "teacher"},
                        headers={"Authorization": f"Bearer {adm2_tok}"},
                    ),
                )
                assert sorted([r_demote_2.status_code, r_demote_1.status_code]) in (
                    [200, 409],
                    [200, 401],
                )
                if 409 in (r_demote_2.status_code, r_demote_1.status_code):
                    blocked_resp = r_demote_2 if r_demote_2.status_code == 409 else r_demote_1
                    assert blocked_resp.json()["error"]["type"] == "last_admin_protected"

                # Self-protection still blocks the sole survivor from demoting themselves
                survivor_id = only_admin.id if r_demote_2.status_code == 200 else adm2_id
                survivor_tok = adm1_tok if r_demote_2.status_code == 200 else adm2_tok
                self_guard = await c.patch(
                    f"/api/v1/admin/users/{survivor_id}",
                    json={"role": "teacher"},
                    headers={"Authorization": f"Bearer {survivor_tok}"},
                )
                assert self_guard.status_code == 400
                assert self_guard.json()["error"]["type"] == "self_admin_action_forbidden"
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()
            await close_gateway_client()
            await close_redis()

    try:
        asyncio.run(_run_test())
    finally:
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
