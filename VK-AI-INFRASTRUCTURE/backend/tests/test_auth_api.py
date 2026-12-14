"""Integration and security tests for Step 4 Auth API, sessions, CSRF, rate limits, and concurrency."""

import asyncio
from collections.abc import AsyncIterator
import os
import uuid
from alembic import command
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.csrf import CSRF_COOKIE_NAME, REFRESH_COOKIE_NAME
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session
from app.main import app
from app.models.auth import AuthAuditLog, RefreshSession, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from tests.test_migrations import _alembic_config


@pytest_asyncio.fixture
async def isolated_client() -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Provide AsyncClient + savepoint-isolated AsyncSession against vk_ai_db (zero persistent writes)."""
    get_settings.cache_clear()
    settings = get_settings()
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
            async with session_factory() as req_session:
                yield req_session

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


async def _seed_user(
    db: AsyncSession,
    *,
    role: str = "student",
    password: str = "CampusPass123!",
    is_active: bool = True,
    is_locked: bool = False,
    must_change_password: bool = False,
) -> tuple[User, str]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    email = f"{role}.{uuid.uuid4().hex[:10]}@vk.edu"
    user = User(
        email=email,
        full_name=f"Test {role.title()}",
        department="Computer Science",
        role=role,
        password_hash=pwd_svc.hash_password(password),
        is_active=is_active,
        is_locked=is_locked,
        must_change_password=must_change_password,
        last_login_at=None,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user, email


@pytest.mark.asyncio
async def test_login_cookie_mode_and_csrf_guards(
    isolated_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify login sets HttpOnly refresh + CSRF cookies, no-store headers, and enforces CSRF/Origin."""
    client, db = isolated_client
    user, email = await _seed_user(db, role="student")

    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email.upper(), "password": "CampusPass123!", "client_mode": "browser"},
        headers={"Origin": "http://localhost:3001", "X-Request-ID": "req-login-1"},
    )
    assert login_resp.status_code == 200, login_resp.text
    assert login_resp.headers.get("cache-control") == "no-store"
    body = login_resp.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"]
    assert body["refresh_token"] is None
    assert body["csrf_token"]
    assert body["user"]["email"] == email
    assert body["user"]["last_login_at"] is not None
    assert REFRESH_COOKIE_NAME in client.cookies
    assert CSRF_COOKIE_NAME in client.cookies

    csrf_token = body["csrf_token"]
    access_token = body["access_token"]

    # Missing Origin & Referer -> 403
    no_origin = await client.post(
        "/api/v1/auth/refresh",
        headers={"X-CSRF-Token": csrf_token},
    )
    assert no_origin.status_code == 403

    # Untrusted Origin -> 403
    bad_origin = await client.post(
        "/api/v1/auth/refresh",
        headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf_token},
    )
    assert bad_origin.status_code == 403

    # Tampered CSRF header -> 403
    bad_csrf = await client.post(
        "/api/v1/auth/refresh",
        headers={"Origin": "http://localhost:3001", "X-CSRF-Token": "forged-token"},
    )
    assert bad_csrf.status_code == 403

    # Valid Origin + CSRF rotates session and returns new tokens
    old_refresh = client.cookies.get(REFRESH_COOKIE_NAME)
    refresh_ok = await client.post(
        "/api/v1/auth/refresh",
        headers={"Origin": "http://localhost:3001", "X-CSRF-Token": csrf_token},
    )
    assert refresh_ok.status_code == 200, refresh_ok.text
    new_body = refresh_ok.json()
    assert new_body["access_token"] != access_token
    new_refresh = client.cookies.get(REFRESH_COOKIE_NAME)
    assert new_refresh and new_refresh != old_refresh

    # Replaying the already-rotated old refresh cookie revokes the whole family!
    replay_headers = {
        "Origin": "http://localhost:3001",
        "X-CSRF-Token": new_body["csrf_token"],
        "Cookie": f"{REFRESH_COOKIE_NAME}={old_refresh}; {CSRF_COOKIE_NAME}={new_body['csrf_token']}",
    }
    replay_resp = await client.post("/api/v1/auth/refresh", headers=replay_headers)
    assert replay_resp.status_code == 401
    assert replay_resp.json()["error"]["type"] == "refresh_reuse_detected"

    # Latest token in that compromised family must now also fail
    after_compromise = await client.post(
        "/api/v1/auth/refresh",
        headers={
            "Origin": "http://localhost:3001",
            "X-CSRF-Token": new_body["csrf_token"],
            "Cookie": f"{REFRESH_COOKIE_NAME}={new_refresh}; {CSRF_COOKIE_NAME}={new_body['csrf_token']}",
        },
    )
    assert after_compromise.status_code == 401

    # Verify audit row exists for user
    audit_count = (
        await db.execute(
            select(func.count(AuthAuditLog.id)).where(
                AuthAuditLog.target_user_id == user.id,
                AuthAuditLog.event_type == "refresh_reuse_detected",
            )
        )
    ).scalar_one()
    assert audit_count >= 1


@pytest.mark.asyncio
async def test_single_logout_vs_logout_all_and_fail_closed_redis(
    isolated_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Single logout preserves sibling sessions & token_version; logout-all revokes all; Redis outage fails closed."""
    client, db = isolated_client
    user, email = await _seed_user(db, role="teacher")

    # API mode login 1 & login 2 (independent sessions on same user)
    r1 = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "CampusPass123!", "client_mode": "api"},
    )
    r2 = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "CampusPass123!", "client_mode": "api"},
    )
    assert r1.status_code == 200 and r2.status_code == 200
    d1, d2 = r1.json(), r2.json()
    assert d1["refresh_token"] and d2["refresh_token"]

    # Logout session 1 only
    lo1 = await client.post(
        "/api/v1/auth/logout",
        json={"refresh_token": d1["refresh_token"]},
        headers={"Authorization": f"Bearer {d1['access_token']}"},
    )
    assert lo1.status_code == 200

    # Session 1 access JWT is rejected immediately
    me1 = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {d1['access_token']}"})
    assert me1.status_code == 401

    # Session 2 stays valid and global token_version stayed 1
    me2 = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {d2['access_token']}"})
    assert me2.status_code == 200
    await db.refresh(user)
    assert user.token_version == 1

    # Simulated Redis outage during protected call MUST fail closed with 503
    await close_redis()
    try:
        outage = await client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {d2['access_token']}"}
        )
        assert outage.status_code == 503
        assert outage.json()["error"]["type"] == "auth_backend_unavailable"
    finally:
        init_redis(get_settings())

    # Logout-all revokes session 2 and bumps token_version
    la = await client.post(
        "/api/v1/auth/logout-all",
        headers={"Authorization": f"Bearer {d2['access_token']}"},
    )
    assert la.status_code == 200
    assert la.json()["revoked_sessions"] >= 1

    me2_after = await client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {d2['access_token']}"}
    )
    assert me2_after.status_code == 401


@pytest.mark.asyncio
async def test_login_rate_limit_and_trusted_proxy_ip_handling(
    isolated_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify rate limiting and right-to-left X-Forwarded-For proxy validation."""
    client, db = isolated_client
    _user, email = await _seed_user(db, role="student")
    redis = get_redis_client()
    unique_ip = f"198.51.100.{uuid.uuid4().int % 200 + 20}"

    # Configure trusted proxy CIDR dynamically in cached settings for test, restoring afterwards
    get_settings.cache_clear()
    settings = get_settings()
    orig_cidrs = settings.trusted_proxy_cidrs
    settings.trusted_proxy_cidrs = "127.0.0.1/32"
    try:
        # Exhaust per-ip-email threshold (5 failures) via trusted proxy header
        for idx in range(5):
            resp = await client.post(
                "/api/v1/auth/login",
                json={"email": email, "password": "WrongPassword99!", "client_mode": "api"},
                headers={"X-Forwarded-For": f"{unique_ip}, 127.0.0.1"},
            )
            assert resp.status_code == 401, f"attempt {idx} gave {resp.status_code}"

        throttled = await client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "WrongPassword99!", "client_mode": "api"},
            headers={"X-Forwarded-For": f"{unique_ip}, 127.0.0.1"},
        )
        assert throttled.status_code == 429
        assert "Retry-After" in throttled.headers
        assert throttled.json()["error"]["type"] == "rate_limited"
    finally:
        settings.trusted_proxy_cidrs = orig_cidrs
        # Clean up Redis test throttle keys
        keys = [k async for k in redis.scan_iter(f"auth:rl:*:{unique_ip}*")]
        if keys:
            await redis.delete(*keys)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_change_password_and_inactive_locked_rejection(
    isolated_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify change-password policy/revocation and disabled/locked login blocking."""
    client, db = isolated_client
    user, email = await _seed_user(db, role="student", must_change_password=True)

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "CampusPass123!", "client_mode": "api"},
    )
    assert login.status_code == 200
    token = login.json()["access_token"]

    # Weak new password rejected
    weak = await client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "CampusPass123!", "new_password": "short"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert weak.status_code in (400, 422)

    # Valid password change succeeds and clears must_change_password + revokes old token
    ok = await client.post(
        "/api/v1/auth/change-password",
        json={"current_password": "CampusPass123!", "new_password": "UpdatedCampusPass456!"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert ok.status_code == 200

    old_me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert old_me.status_code == 401

    relogin = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "UpdatedCampusPass456!", "client_mode": "api"},
    )
    assert relogin.status_code == 200
    assert relogin.json()["user"]["must_change_password"] is False

    # Inactive & locked user cannot log in
    _u_inact, e_inact = await _seed_user(db, role="student", is_active=False)
    r_inact = await client.post(
        "/api/v1/auth/login",
        json={"email": e_inact, "password": "CampusPass123!", "client_mode": "api"},
    )
    assert r_inact.status_code == 403

    _u_lock, e_lock = await _seed_user(db, role="student", is_locked=True)
    r_lock = await client.post(
        "/api/v1/auth/login",
        json={"email": e_lock, "password": "CampusPass123!", "client_mode": "api"},
    )
    assert r_lock.status_code == 403


def test_concurrent_refresh_rotation_row_locking_on_test_db() -> None:
    """Prove SELECT ... FOR UPDATE serializes parallel /refresh calls on vk_ai_test (only 1 succeeds)."""
    test_db_url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not test_db_url:
        pytest.fail("TEST_DATABASE_URL must be set to verify concurrent refresh locking.")

    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")

    async def _run_concurrency() -> tuple[list[int], int]:
        get_settings.cache_clear()
        settings = get_settings()
        init_redis(settings)
        init_gateway_client(settings)
        engine = create_async_engine(test_db_url)
        session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

        async def _override_test_db() -> AsyncIterator[AsyncSession]:
            async with session_factory() as s:
                yield s

        app.dependency_overrides[get_db_session] = _override_test_db
        try:
            pwd_svc = password_service_from_settings(settings)
            email = f"concurrent.{uuid.uuid4().hex[:8]}@vk.edu"
            async with session_factory() as db:
                user = User(
                    email=email,
                    full_name="Concurrent Tester",
                    role="student",
                    password_hash=pwd_svc.hash_password("CampusPass123!"),
                )
                db.add(user)
                await db.commit()
                await db.refresh(user)
                uid = user.id

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://localhost:3001") as c:
                login_r = await c.post(
                    "/api/v1/auth/login",
                    json={"email": email, "password": "CampusPass123!", "client_mode": "api"},
                )
                assert login_r.status_code == 200
                refresh_tok = login_r.json()["refresh_token"]

                # Fire 2 simultaneous refresh requests using two independent HTTP requests & DB sessions
                resp1, resp2 = await asyncio.gather(
                    c.post("/api/v1/auth/refresh", json={"refresh_token": refresh_tok, "client_mode": "api"}),
                    c.post("/api/v1/auth/refresh", json={"refresh_token": refresh_tok, "client_mode": "api"}),
                )

            async with session_factory() as db:
                sess_count = int(
                    (
                        await db.execute(
                            select(func.count(RefreshSession.id)).where(RefreshSession.user_id == uid)
                        )
                    ).scalar_one()
                )
            return sorted([resp1.status_code, resp2.status_code]), sess_count
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()
            await close_gateway_client()
            await close_redis()

    try:
        statuses, total_sessions = asyncio.run(_run_concurrency())
        assert statuses == [200, 401], f"Expected [200, 401], got {statuses}"
        assert total_sessions >= 2
    finally:
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
