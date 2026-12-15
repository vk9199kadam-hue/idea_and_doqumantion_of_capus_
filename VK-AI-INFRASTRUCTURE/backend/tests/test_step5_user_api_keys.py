"""Phase 5.5 focused tests for Tier 2 personal API key creation, expiry, 10-key concurrency cap, and ownership."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
import logging
import os
import re
from types import SimpleNamespace
import uuid
from alembic import command
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import verify_api_key_against_record
from app.auth.dependencies import get_current_context
from app.auth.passwords import password_service_from_settings
from app.auth.sessions import AuthenticatedContext
from app.core.config import get_settings
from app.database.session import close_db, get_db_session, init_db
from app.main import app
from app.models import ApiKey, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 5.5 tests on vk_ai_test.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url, "TEST_DATABASE_URL must be isolated from live vk_ai_db DATABASE_URL."
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head_p55() -> str:
    """Ensure vk_ai_test is migrated to head synchronously before async event loops start."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")
    return test_db_url


@pytest_asyncio.fixture
async def user_apikeys_client(
    ensure_test_db_head_p55: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Provide savepoint-isolated AsyncClient + AsyncSession running exclusively against vk_ai_test."""
    test_db_url = ensure_test_db_head_p55
    get_settings.cache_clear()
    settings = get_settings()
    assert len(settings.api_key_hmac_secret.get_secret_value().strip().encode("utf-8")) >= 32

    init_db(settings)
    init_redis(settings)
    init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    engine = create_async_engine(test_db_url)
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
    email = f"p55.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"P55 {role.title()}",
        role=role,
        password_hash=pwd_svc.hash_password("CampusPass123!"),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "CampusPass123!", "client_mode": "api"},
    )
    assert resp.status_code == 200
    return user, resp.json()["access_token"]


@pytest.mark.asyncio
async def test_tier2_student_teacher_crud_ownership_expiry_models_and_security(
    user_apikeys_client: tuple[AsyncClient, AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify student/teacher creation, default/custom expiry, IDOR isolation, model RBAC, revoke, and headers."""
    client, db = user_apikeys_client
    caplog.set_level(logging.DEBUG)
    settings = get_settings()
    hmac_secret_val = settings.api_key_hmac_secret.get_secret_value()

    student1, stu1_tok = await _seed_and_login(client, db, role="student")
    student2, stu2_tok = await _seed_and_login(client, db, role="student")
    teacher1, tea1_tok = await _seed_and_login(client, db, role="teacher")

    stu1_h = {"Authorization": f"Bearer {stu1_tok}"}
    stu2_h = {"Authorization": f"Bearer {stu2_tok}"}
    tea1_h = {"Authorization": f"Bearer {tea1_tok}"}

    # 1. Unauthenticated & API-key header attempts rejected with 401 + no-store
    unauth = await client.post("/api/v1/user/api-keys", json={"name": "No Auth"})
    assert unauth.status_code == 401
    assert unauth.headers.get("cache-control") == "no-store"

    api_key_hdr = await client.get(
        "/api/v1/user/api-keys",
        headers={"X-API-Key": f"vk-user-0123456789ab.{'A' * 43}"},
    )
    assert api_key_hdr.status_code == 401

    conflicting_hdr = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Both Headers"},
        headers={
            "Authorization": f"Bearer {stu1_tok}",
            "X-API-Key": f"vk-user-0123456789ab.{'A' * 43}",
        },
    )
    assert conflicting_hdr.status_code == 401

    # 2. Unsupported role rejected (403)
    async def _unsupported_role_ctx() -> AuthenticatedContext:
        fake_user = SimpleNamespace(
            id=uuid.uuid4(),
            role="guest",
            is_active=True,
            is_locked=False,
        )
        return AuthenticatedContext(user=fake_user, session=None, claims=None)  # type: ignore[arg-type]

    orig_ctx_override = app.dependency_overrides.get(get_current_context)
    app.dependency_overrides[get_current_context] = _unsupported_role_ctx
    try:
        unsupported_r = await client.post("/api/v1/user/api-keys", json={"name": "Guest Attempt"})
        assert unsupported_r.status_code == 403
        assert unsupported_r.headers.get("cache-control") == "no-store"
    finally:
        if orig_ctx_override is not None:
            app.dependency_overrides[get_current_context] = orig_ctx_override
        else:
            app.dependency_overrides.pop(get_current_context, None)

    # 3. Student creates Tier 2 key with default expiry (90 days)
    before_create = datetime.now(timezone.utc)
    create_stu = await client.post(
        "/api/v1/user/api-keys",
        json={
            "name": "Student Research CLI",
            "description": "Personal notebook key",
            "allowed_models": ["vk-campus-default"],
        },
        headers=stu1_h,
    )
    after_create = datetime.now(timezone.utc)
    assert create_stu.status_code == 201, create_stu.text
    assert create_stu.headers.get("cache-control") == "no-store"
    assert create_stu.headers.get("pragma") == "no-cache"

    stu_data = create_stu.json()
    stu_raw_key = stu_data["api_key"]
    stu_key_id = uuid.UUID(stu_data["id"])
    assert re.fullmatch(r"^vk-user-[0-9a-f]{12}\.[A-Za-z0-9_-]{43}$", stu_raw_key) is not None
    assert stu_data["key_prefix"] == stu_raw_key.split(".", 1)[0]
    assert stu_data["tier"] == "tier2"
    assert stu_data["status"] == "active"
    assert stu_data["owner_user_id"] == str(student1.id)
    assert stu_data["effective_allowed_models"] == ["vk-campus-default"]
    assert "key_hash" not in stu_data

    # Default expiry must be ~90 days in UTC
    exp_dt = datetime.fromisoformat(stu_data["expires_at"])
    assert exp_dt.tzinfo is not None
    assert before_create + timedelta(days=89, hours=23) <= exp_dt <= after_create + timedelta(days=90, minutes=1)

    # 4. Faculty (teacher) creates Tier 2 key with custom 180-day expiry & reasoning model
    create_tea = await client.post(
        "/api/v1/user/api-keys",
        json={
            "name": "Faculty Lab Script",
            "expires_in_days": 180,
            "allowed_models": ["vk-campus-reasoning", "vk-campus-default"],
        },
        headers=tea1_h,
    )
    assert create_tea.status_code == 201, create_tea.text
    tea_data = create_tea.json()
    tea_raw_key = tea_data["api_key"]
    tea_key_id = uuid.UUID(tea_data["id"])
    assert re.fullmatch(r"^vk-user-[0-9a-f]{12}\.[A-Za-z0-9_-]{43}$", tea_raw_key) is not None
    assert tea_data["owner_user_id"] == str(teacher1.id)
    assert set(tea_data["effective_allowed_models"]) == {"vk-campus-default", "vk-campus-reasoning"}
    tea_exp = datetime.fromisoformat(tea_data["expires_at"])
    assert timedelta(days=179) <= (tea_exp - before_create) <= timedelta(days=181)

    # 5. Database stores only HMAC digest & version — zero plaintext anywhere
    db_row = await db.get(ApiKey, stu_key_id)
    assert db_row is not None
    assert len(db_row.key_hash) == 64
    assert verify_api_key_against_record(stu_raw_key, db_row, settings) is True

    raw_db_text = str(
        (await db.execute(text("SELECT * FROM api_keys WHERE id = :kid"), {"kid": stu_key_id}))
        .mappings()
        .one()
    )
    stu_secret = stu_raw_key.split(".", 1)[1]
    assert stu_raw_key not in raw_db_text
    assert stu_secret not in raw_db_text
    assert hmac_secret_val not in raw_db_text

    # 6. Expiry bounds (>365, 0, negative, past, naive) & invalid inputs/models rejected
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    too_far_iso = (datetime.now(timezone.utc) + timedelta(days=366)).isoformat()
    for bad_payload in (
        {"name": "Over 365 Days", "expires_in_days": 366},
        {"name": "Zero Expiry", "expires_in_days": 0},
        {"name": "Negative Expiry", "expires_in_days": -10},
        {"name": "Past Timestamp", "expires_at": past_iso},
        {"name": "Too Far Timestamp", "expires_at": too_far_iso},
        {"name": "Naive Timestamp", "expires_at": "2027-06-01T00:00:00"},
        {"name": "Both Expiries", "expires_in_days": 30, "expires_at": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()},
        {"name": "Mass Assign Owner", "owner_user_id": str(student2.id)},
        {"name": "Mass Assign Tier", "tier": "tier1"},
        {"name": "Mass Assign Hash", "key_hash": "a" * 64},
        {"name": "Empty Models", "allowed_models": []},
        {"name": "Wildcard Models", "allowed_models": ["*"]},
        {"name": "Undeployed Model", "allowed_models": ["gpt-4o"]},
        {"name": "   "},
    ):
        bad_r = await client.post("/api/v1/user/api-keys", json=bad_payload, headers=stu1_h)
        assert bad_r.status_code in {400, 422}, f"Expected 400/422 for {bad_payload}, got {bad_r.status_code}"

    # Student cannot authorize vk-campus-reasoning when student_allow_reasoning=False
    if not settings.student_allow_reasoning:
        forbidden_model_r = await client.post(
            "/api/v1/user/api-keys",
            json={"name": "Student Reasoning Probe", "allowed_models": ["vk-campus-reasoning"]},
            headers=stu1_h,
        )
        assert forbidden_model_r.status_code == 403

    # 7. Ownership isolation: student1 lists/inspects own keys; student2 sees empty list & 404 on student1 key
    stu1_list = await client.get("/api/v1/user/api-keys", headers=stu1_h)
    assert stu1_list.status_code == 200
    assert stu1_list.headers.get("cache-control") == "no-store"
    assert stu1_list.json()["total"] == 1
    assert stu1_list.json()["items"][0]["id"] == str(stu_key_id)
    assert "api_key" not in stu1_list.text
    assert "key_hash" not in stu1_list.text
    assert stu_raw_key not in stu1_list.text
    assert db_row.key_hash not in stu1_list.text

    stu2_list = await client.get("/api/v1/user/api-keys", headers=stu2_h)
    assert stu2_list.status_code == 200
    assert stu2_list.json()["total"] == 0
    assert stu2_list.json()["items"] == []

    stu1_detail = await client.get(f"/api/v1/user/api-keys/{stu_key_id}", headers=stu1_h)
    assert stu1_detail.status_code == 200
    assert stu1_detail.headers.get("cache-control") == "no-store"
    assert "api_key" not in stu1_detail.json()
    assert "key_hash" not in stu1_detail.json()
    assert stu_raw_key not in stu1_detail.text

    # Cross-user inspect & revoke must return 404 (prevents IDOR resource enumeration)
    assert (await client.get(f"/api/v1/user/api-keys/{stu_key_id}", headers=stu2_h)).status_code == 404
    assert (await client.get(f"/api/v1/user/api-keys/{tea_key_id}", headers=stu1_h)).status_code == 404
    assert (await client.post(f"/api/v1/user/api-keys/{stu_key_id}/revoke", headers=stu2_h)).status_code == 404
    assert (await client.post(f"/api/v1/user/api-keys/{uuid.uuid4()}/revoke", headers=stu1_h)).status_code == 404

    # 8. Owner revokes own key; record preserved; repeated revoke returns 409 safely
    revoke_r = await client.post(
        f"/api/v1/user/api-keys/{stu_key_id}/revoke",
        json={"reason": "rotating workstation"},
        headers=stu1_h,
    )
    assert revoke_r.status_code == 200
    assert revoke_r.headers.get("cache-control") == "no-store"
    rev_json = revoke_r.json()
    assert rev_json["status"] == "revoked"
    assert rev_json["revoked_at"] is not None
    assert rev_json["revocation_reason"] == "rotating workstation"
    assert "api_key" not in rev_json
    assert "key_hash" not in rev_json

    repeat_r = await client.post(
        f"/api/v1/user/api-keys/{stu_key_id}/revoke",
        json={"reason": "overwrite attempt"},
        headers=stu1_h,
    )
    assert repeat_r.status_code == 409
    still_in_db = await db.get(ApiKey, stu_key_id)
    assert still_in_db is not None
    await db.refresh(still_in_db)
    assert still_in_db.status == "revoked"
    assert still_in_db.revocation_reason == "rotating workstation"

    # Zero plaintext or HMAC leakage in logs
    for sensitive in (stu_raw_key, stu_secret, tea_raw_key, db_row.key_hash, hmac_secret_val):
        assert sensitive not in caplog.text


@pytest.mark.asyncio
async def test_tier2_max_10_active_limit_ignores_revoked_and_expired_keys(
    user_apikeys_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify max 10 active limit returns 409 while revoked and expired keys do not block new keys."""
    client, db = user_apikeys_client
    user, tok = await _seed_and_login(client, db, role="student")
    headers = {"Authorization": f"Bearer {tok}"}

    created_ids: list[str] = []
    for idx in range(10):
        r = await client.post(
            "/api/v1/user/api-keys",
            json={"name": f"Active Key {idx + 1}"},
            headers=headers,
        )
        assert r.status_code == 201, r.text
        created_ids.append(r.json()["id"])

    # 11th active key must fail with 409
    over_limit = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Active Key 11 Blocked"},
        headers=headers,
    )
    assert over_limit.status_code == 409
    assert over_limit.json()["error"]["type"] == "max_active_api_keys_exceeded"

    # Revoking 1 key frees 1 slot
    rev = await client.post(f"/api/v1/user/api-keys/{created_ids[0]}/revoke", headers=headers)
    assert rev.status_code == 200
    replacement1 = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Replacement After Revoke"},
        headers=headers,
    )
    assert replacement1.status_code == 201

    # Marking another key as already expired (expires_at in the past) must also free a slot
    second_id = uuid.UUID(created_ids[1])
    row = await db.get(ApiKey, second_id)
    assert row is not None
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await db.commit()

    replacement2 = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Replacement After Expiry"},
        headers=headers,
    )
    assert replacement2.status_code == 201

    # Now back at 10 active unexpired keys -> next creation blocked again
    blocked_again = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Blocked At 10 Again"},
        headers=headers,
    )
    assert blocked_again.status_code == 409


def test_tier2_concurrent_creation_row_locking_enforces_max_10_on_test_db() -> None:
    """Prove SELECT ... FOR UPDATE on user row serializes parallel creations against vk_ai_test."""
    test_db_url = _get_test_db_url()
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
            email = f"p55.concurrent.{uuid.uuid4().hex[:8]}@vk.edu"
            async with session_factory() as db:
                user = User(
                    email=email,
                    full_name="Concurrent Key User",
                    role="teacher",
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
                tok = login_r.json()["access_token"]
                headers = {"Authorization": f"Bearer {tok}"}

                # Pre-create 8 active keys sequentially
                for idx in range(8):
                    r = await c.post(
                        "/api/v1/user/api-keys",
                        json={"name": f"Seed Key {idx + 1}"},
                        headers=headers,
                    )
                    assert r.status_code == 201

                # Fire 6 concurrent POST requests simultaneously -> exactly 2 must return 201 and 4 must return 409
                responses = await asyncio.gather(
                    *[
                        c.post(
                            "/api/v1/user/api-keys",
                            json={"name": f"Burst Key {i + 1}"},
                            headers=headers,
                        )
                        for i in range(6)
                    ]
                )
                statuses = sorted(r.status_code for r in responses)

            async with session_factory() as db:
                total_active = int(
                    (
                        await db.execute(
                            select(func.count(ApiKey.id)).where(
                                ApiKey.owner_user_id == uid,
                                ApiKey.tier == "tier2",
                                ApiKey.status == "active",
                            )
                        )
                    ).scalar_one()
                )
            return statuses, total_active
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()
            await close_gateway_client()
            await close_redis()

    try:
        statuses, total_active = asyncio.run(_run_concurrency())
        assert statuses == [201, 201, 409, 409, 409, 409], f"Expected 2x201 + 4x409, got {statuses}"
        assert total_active == 10
    finally:
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")
