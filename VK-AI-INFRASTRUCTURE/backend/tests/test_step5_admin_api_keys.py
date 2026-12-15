"""Phase 5.4 focused tests for Admin Tier 1 API key creation, listing, detail, and revocation."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
import logging
import os
import re
import uuid
from alembic import command
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import verify_api_key_against_record
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import close_db, get_db_session, init_db
from app.main import app
from app.models import ApiKey, AuthAuditLog, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 5.4 tests on vk_ai_test.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url, "TEST_DATABASE_URL must be isolated from live vk_ai_db DATABASE_URL."
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head() -> str:
    """Ensure vk_ai_test is migrated to head synchronously before async event loops start."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")
    return test_db_url


@pytest_asyncio.fixture
async def admin_apikeys_client(
    ensure_test_db_head: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Provide savepoint-isolated AsyncClient + AsyncSession running exclusively against vk_ai_test."""
    test_db_url = ensure_test_db_head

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
    email = f"p54.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"P54 {role.title()}",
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
async def test_tier1_admin_crud_security_rbac_and_zero_leakage(
    admin_apikeys_client: tuple[AsyncClient, AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify Tier 1 create, RBAC, list/detail metadata, DB digest storage, no-store, and revoke."""
    client, db = admin_apikeys_client
    caplog.set_level(logging.DEBUG)
    settings = get_settings()
    hmac_secret_val = settings.api_key_hmac_secret.get_secret_value()

    admin_user, admin_tok = await _seed_and_login(client, db, role="admin")
    _teacher_user, teacher_tok = await _seed_and_login(client, db, role="teacher")
    _student_user, student_tok = await _seed_and_login(client, db, role="student")

    admin_h = {"Authorization": f"Bearer {admin_tok}"}
    teacher_h = {"Authorization": f"Bearer {teacher_tok}"}
    student_h = {"Authorization": f"Bearer {student_tok}"}

    # 1. Unauthenticated & API-key-header attempts rejected with 401 + no-store
    unauth_create = await client.post(
        "/api/v1/admin/api-keys/tier1",
        json={"service_name": "college-chatbot", "name": "Unauth"},
    )
    assert unauth_create.status_code == 401
    assert unauth_create.headers.get("cache-control") == "no-store"

    api_key_only = await client.get(
        "/api/v1/admin/api-keys",
        headers={"X-API-Key": f"vk-campus-0123456789ab.{'A' * 43}"},
    )
    assert api_key_only.status_code == 401

    bearer_raw_key = await client.get(
        "/api/v1/admin/api-keys",
        headers={"Authorization": f"Bearer vk-campus-0123456789ab.{'A' * 43}"},
    )
    assert bearer_raw_key.status_code == 401

    conflicting = await client.get(
        "/api/v1/admin/api-keys",
        headers={
            "Authorization": f"Bearer {admin_tok}",
            "X-API-Key": f"vk-campus-0123456789ab.{'A' * 43}",
        },
    )
    assert conflicting.status_code == 401

    # 2. Non-admin users (student & teacher) cannot create, list, inspect, or revoke
    for role_hdr in (student_h, teacher_h):
        r_create = await client.post(
            "/api/v1/admin/api-keys/tier1",
            json={"service_name": "college-chatbot", "name": "Blocked Key"},
            headers=role_hdr,
        )
        assert r_create.status_code == 403
        assert r_create.headers.get("cache-control") == "no-store"

        r_list = await client.get("/api/v1/admin/api-keys", headers=role_hdr)
        assert r_list.status_code == 403

    # 3. Admin creates a Tier 1 API key with restricted allowed_models + expiry
    create_r = await client.post(
        "/api/v1/admin/api-keys/tier1",
        json={
            "service_name": "college-chatbot",
            "name": "Campus Chatbot Primary",
            "description": "Server-side chatbot service",
            "allowed_models": ["vk-campus-default", "vk-campus-fast"],
            "expires_in_days": 90,
        },
        headers=admin_h,
    )
    assert create_r.status_code == 201, create_r.text
    assert create_r.headers.get("cache-control") == "no-store"
    assert create_r.headers.get("pragma") == "no-cache"

    created = create_r.json()
    raw_api_key = created["api_key"]
    key_id = uuid.UUID(created["id"])
    assert re.fullmatch(r"^vk-campus-[0-9a-f]{12}\.[A-Za-z0-9_-]{43}$", raw_api_key) is not None
    assert created["key_prefix"] == raw_api_key.split(".", 1)[0]
    assert created["tier"] == "tier1"
    assert created["status"] == "active"
    assert created["effective_status"] == "active"
    assert created["is_expired"] is False
    assert created["service_name"] == "college-chatbot"
    assert created["owner_user_id"] is None
    assert created["created_by_user_id"] == str(admin_user.id)
    assert created["allowed_models"] == ["vk-campus-default", "vk-campus-fast"]
    assert created["effective_allowed_models"] == ["vk-campus-default", "vk-campus-fast"]
    assert "key_hash" not in created

    # Also create a second Tier 1 key without allowed_models restriction (deployment allowlist) and no expiry
    create_r2 = await client.post(
        "/api/v1/admin/api-keys/tier1",
        json={
            "service_name": "rag-pipeline",
            "name": "Campus RAG Worker",
        },
        headers=admin_h,
    )
    assert create_r2.status_code == 201
    created2 = create_r2.json()
    raw_api_key2 = created2["api_key"]
    assert created2["allowed_models"] is None
    assert created2["effective_allowed_models"] == sorted(settings.parsed_allowed_gateway_models)

    # 4. Verify PostgreSQL stores only HMAC digest & version — zero plaintext secret anywhere in DB
    db_row = await db.get(ApiKey, key_id)
    assert db_row is not None
    assert len(db_row.key_hash) == 64
    assert db_row.hmac_key_version == settings.api_key_hmac_key_version
    assert verify_api_key_against_record(raw_api_key, db_row, settings) is True

    raw_db_text = str(
        (
            await db.execute(
                text("SELECT * FROM api_keys WHERE id = :kid"),
                {"kid": key_id},
            )
        )
        .mappings()
        .one()
    )
    secret_suffix = raw_api_key.split(".", 1)[1]
    assert raw_api_key not in raw_db_text
    assert secret_suffix not in raw_db_text
    assert hmac_secret_val not in raw_db_text

    # 5. List endpoint returns safe metadata only (no raw key or key_hash)
    list_r = await client.get(
        "/api/v1/admin/api-keys?tier=tier1&service_name=college-chatbot",
        headers=admin_h,
    )
    assert list_r.status_code == 200
    assert list_r.headers.get("cache-control") == "no-store"
    list_data = list_r.json()
    assert list_data["total"] == 1
    assert len(list_data["items"]) == 1
    listed_item = list_data["items"][0]
    assert listed_item["id"] == str(key_id)
    assert "api_key" not in listed_item
    assert "key_hash" not in listed_item
    assert raw_api_key not in list_r.text
    assert secret_suffix not in list_r.text
    assert db_row.key_hash not in list_r.text

    # 6. Detail endpoint returns safe metadata only; nonexistent UUID returns 404
    detail_r = await client.get(f"/api/v1/admin/api-keys/{key_id}", headers=admin_h)
    assert detail_r.status_code == 200
    assert detail_r.headers.get("cache-control") == "no-store"
    detail_data = detail_r.json()
    assert detail_data["id"] == str(key_id)
    assert "api_key" not in detail_data
    assert "key_hash" not in detail_data
    assert raw_api_key not in detail_r.text
    assert db_row.key_hash not in detail_r.text

    missing_id = uuid.uuid4()
    not_found_detail = await client.get(f"/api/v1/admin/api-keys/{missing_id}", headers=admin_h)
    assert not_found_detail.status_code == 404
    not_found_revoke = await client.post(
        f"/api/v1/admin/api-keys/{missing_id}/revoke",
        headers=admin_h,
    )
    assert not_found_revoke.status_code == 404

    # 7. Non-admin cannot inspect or revoke
    assert (await client.get(f"/api/v1/admin/api-keys/{key_id}", headers=student_h)).status_code == 403
    assert (await client.post(f"/api/v1/admin/api-keys/{key_id}/revoke", headers=student_h)).status_code == 403
    assert (await client.post(f"/api/v1/admin/api-keys/{key_id}/revoke", headers=teacher_h)).status_code == 403

    # 8. Admin revokes the Tier 1 key; metadata updates, record remains in DB, repeated revoke returns 409 safely
    revoke_r = await client.post(
        f"/api/v1/admin/api-keys/{key_id}/revoke",
        json={"reason": "service decommissioned"},
        headers=admin_h,
    )
    assert revoke_r.status_code == 200, revoke_r.text
    assert revoke_r.headers.get("cache-control") == "no-store"
    revoked_data = revoke_r.json()
    assert revoked_data["status"] == "revoked"
    assert revoked_data["effective_status"] == "revoked"
    assert revoked_data["revoked_by_user_id"] == str(admin_user.id)
    assert revoked_data["revocation_reason"] == "service decommissioned"
    assert revoked_data["revoked_at"] is not None
    assert "api_key" not in revoked_data
    assert "key_hash" not in revoked_data

    # Repeated revocation must return 409 without overwriting original revocation timestamp/reason
    repeat_revoke = await client.post(
        f"/api/v1/admin/api-keys/{key_id}/revoke",
        json={"reason": "attempt overwrite"},
        headers=admin_h,
    )
    assert repeat_revoke.status_code == 409

    detail_after_repeat = await client.get(f"/api/v1/admin/api-keys/{key_id}", headers=admin_h)
    assert detail_after_repeat.status_code == 200
    assert detail_after_repeat.json()["revocation_reason"] == "service decommissioned"
    assert detail_after_repeat.json()["revoked_at"] == revoked_data["revoked_at"]

    # Filter list by revoked status
    revoked_list = await client.get("/api/v1/admin/api-keys?status=revoked", headers=admin_h)
    assert revoked_list.status_code == 200
    assert any(item["id"] == str(key_id) for item in revoked_list.json()["items"])

    # Audit logs recorded without exposing secrets or key_hash
    audit_rows = (
        await db.execute(
            text("SELECT event_type, details_json::text FROM auth_audit_logs WHERE actor_user_id = :aid"),
            {"aid": admin_user.id},
        )
    ).all()
    events = {row[0] for row in audit_rows}
    assert {"api_key_created", "api_key_revoked"}.issubset(events)
    audit_blob = " ".join(str(row[1]) for row in audit_rows)
    for sensitive in (raw_api_key, raw_api_key2, secret_suffix, db_row.key_hash, hmac_secret_val):
        assert sensitive not in audit_blob
        assert sensitive not in caplog.text


@pytest.mark.asyncio
async def test_tier1_admin_invalid_inputs_and_mass_assignment_rejected(
    admin_apikeys_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify strict validation, wildcard/unknown model rejection, expiry bounds, and mass-assignment rejection."""
    client, db = admin_apikeys_client
    _admin_user, admin_tok = await _seed_and_login(client, db, role="admin")
    admin_h = {"Authorization": f"Bearer {admin_tok}"}

    past_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    future_iso = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()

    invalid_payloads = [
        # Mass-assignment attempts (extra="forbid")
        {"service_name": "college-chatbot", "name": "Bad Extra", "tier": "tier2"},
        {"service_name": "college-chatbot", "name": "Bad Hash", "key_hash": "a" * 64},
        {"service_name": "college-chatbot", "name": "Bad Owner", "owner_user_id": str(uuid.uuid4())},
        # Invalid service_name slug / blank name
        {"service_name": "Invalid Upper", "name": "Bad Slug"},
        {"service_name": "a", "name": "Too Short Slug"},
        {"service_name": "college-chatbot", "name": "   "},
        # Empty / wildcard / undeployed allowed_models
        {"service_name": "college-chatbot", "name": "Empty Models", "allowed_models": []},
        {"service_name": "college-chatbot", "name": "Wildcard", "allowed_models": ["*"]},
        {"service_name": "college-chatbot", "name": "Unknown Model", "allowed_models": ["gpt-4o"]},
        # Expiry validation failures
        {"service_name": "college-chatbot", "name": "Zero Days", "expires_in_days": 0},
        {"service_name": "college-chatbot", "name": "Past Expiry", "expires_at": past_iso},
        {"service_name": "college-chatbot", "name": "Naive Expiry", "expires_at": "2030-01-01T00:00:00"},
        {
            "service_name": "college-chatbot",
            "name": "Both Expiries",
            "expires_in_days": 30,
            "expires_at": future_iso,
        },
    ]

    for payload in invalid_payloads:
        resp = await client.post("/api/v1/admin/api-keys/tier1", json=payload, headers=admin_h)
        assert resp.status_code in {400, 422}, f"Expected 400/422 for {payload}, got {resp.status_code}: {resp.text}"
        assert resp.headers.get("cache-control") == "no-store"

    # Invalid query filter
    bad_status_filter = await client.get("/api/v1/admin/api-keys?status=unknown_state", headers=admin_h)
    assert bad_status_filter.status_code == 400
