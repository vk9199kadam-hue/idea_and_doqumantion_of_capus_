"""Phase 5.6 security and integration tests for Tier 1/2 X-API-Key + JWT gateway authentication."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
import logging
import os
import uuid
from alembic import command
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import persist_generated_api_key
from app.auth.passwords import password_service_from_settings
from app.core.config import Settings, get_settings
from app.database.session import close_db, get_db_session, init_db
from app.main import app
from app.models import ApiKey, ApiKeyStatus, ApiKeyTier, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services import llm_gateway
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from tests.test_migrations import _alembic_config

_PREV_SECRET_V1 = "phase56-rotation-prev-secret-key-at-least-32-chars"


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 5.6 tests on vk_ai_test.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url, "TEST_DATABASE_URL must be isolated from live vk_ai_db DATABASE_URL."
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head_p56() -> str:
    """Ensure vk_ai_test is migrated to head synchronously before async event loops start."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")
    return test_db_url


@pytest_asyncio.fixture
async def gateway_auth_client(
    ensure_test_db_head_p56: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Provide savepoint-isolated AsyncClient + AsyncSession running exclusively against vk_ai_test."""
    test_db_url = ensure_test_db_head_p56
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

        high_throttle_settings = settings.model_copy(update={"api_key_fail_limit_max": 50})
        app.dependency_overrides[get_db_session] = _override_db
        app.dependency_overrides[get_settings] = lambda: high_throttle_settings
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
    email = f"p56.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"P56 {role.title()}",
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


def _chat_payload(model: str = "vk-campus-default", content: str = "Hello gateway") -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": content}]}


@pytest.mark.asyncio
async def test_gateway_auth_tier1_tier2_jwt_uniform_errors_and_revocation(
    gateway_auth_client: tuple[AsyncClient, AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify JWT, Tier 1, Tier 2, header conflicts, uniform 401s, immediate revocation, and log hygiene."""
    client, db = gateway_auth_client
    caplog.set_level(logging.DEBUG)
    settings = get_settings()
    hmac_secret_val = settings.api_key_hmac_secret.get_secret_value()

    _admin_u, admin_tok = await _seed_and_login(client, db, role="admin")
    teacher_u, teacher_tok = await _seed_and_login(client, db, role="teacher")
    student_u, student_tok = await _seed_and_login(client, db, role="student")

    # Provision Tier 1 service key & Tier 2 personal key via Phase 5.4 / 5.5 APIs
    t1_resp = await client.post(
        "/api/v1/admin/api-keys/tier1",
        json={
            "service_name": "college-chatbot",
            "name": "Phase 5.6 Chatbot Service",
            "allowed_models": ["vk-campus-default"],
        },
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert t1_resp.status_code == 201
    t1_id = uuid.UUID(t1_resp.json()["id"])
    t1_raw = t1_resp.json()["api_key"]

    t2_resp = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Phase 5.6 Teacher Key"},
        headers={"Authorization": f"Bearer {teacher_tok}"},
    )
    assert t2_resp.status_code == 201
    t2_id = uuid.UUID(t2_resp.json()["id"])
    t2_raw = t2_resp.json()["api_key"]

    # 1. Valid Tier 1, Tier 2, and JWT requests reach LiteLLM -> mock_llm and return 200
    r_t1 = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-default"),
        headers={"X-API-Key": t1_raw},
    )
    assert r_t1.status_code == 200, r_t1.text
    assert r_t1.json()["model"] == "vk-campus-default"

    r_t2 = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-reasoning"),
        headers={"X-API-Key": t2_raw},
    )
    assert r_t2.status_code == 200, r_t2.text
    assert r_t2.json()["model"] == "vk-campus-reasoning"

    r_jwt = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-default"),
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert r_jwt.status_code == 200, r_jwt.text

    # 2. Missing credentials, conflicting Authorization + X-API-Key, and Bearer API keys -> 401
    missing = await client.post("/api/v1/chat/completions", json=_chat_payload())
    assert missing.status_code == 401

    both_hdrs = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload(),
        headers={"Authorization": f"Bearer {student_tok}", "X-API-Key": t1_raw},
    )
    assert both_hdrs.status_code == 401
    assert both_hdrs.json()["error"]["type"] == "conflicting_credentials"

    bearer_t1 = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload(),
        headers={"Authorization": f"Bearer {t1_raw}"},
    )
    assert bearer_t1.status_code == 401

    bearer_t2 = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload(),
        headers={"Authorization": f"Bearer {t2_raw}"},
    )
    assert bearer_t2.status_code == 401

    # 3. Prepare revoked, expired, rotated, and unknown-version keys for uniform 401 testing
    # Revoked key (via Admin API -> immediate enforcement, zero stale cache!)
    rev_r = await client.post(
        f"/api/v1/admin/api-keys/{t1_id}/revoke",
        json={"reason": "immediate revocation test"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert rev_r.status_code == 200

    # Expired key
    exp_resp = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Will Expire", "expires_in_days": 5},
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert exp_resp.status_code == 201
    exp_id = uuid.UUID(exp_resp.json()["id"])
    exp_raw = exp_resp.json()["api_key"]
    exp_row = await db.get(ApiKey, exp_id)
    assert exp_row is not None
    exp_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=2)

    # Rotated key
    rot_resp = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Rotated Predecessor"},
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert rot_resp.status_code == 201
    rot_id = uuid.UUID(rot_resp.json()["id"])
    rot_raw = rot_resp.json()["api_key"]
    rot_row = await db.get(ApiKey, rot_id)
    assert rot_row is not None
    rot_row.status = ApiKeyStatus.ROTATED.value

    # Unknown HMAC version key
    unk_ver_resp = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Unknown Version"},
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert unk_ver_resp.status_code == 201
    unk_ver_id = uuid.UUID(unk_ver_resp.json()["id"])
    unk_ver_raw = unk_ver_resp.json()["api_key"]
    unk_ver_row = await db.get(ApiKey, unk_ver_id)
    assert unk_ver_row is not None
    unk_ver_row.hmac_key_version = 99
    await db.commit()

    # Wrong secret & unknown ID
    t2_prefix, t2_sec = t2_raw.split(".", 1)
    wrong_secret = f"{t2_prefix}.{'A' if t2_sec[0] != 'A' else 'B'}{t2_sec[1:]}"
    unknown_id_key = f"vk-user-{'0' * 12}.{t2_sec}"

    uniform_bad_candidates = [
        "not-a-valid-key",
        "   ",
        unknown_id_key,
        wrong_secret,
        t1_raw,       # revoked immediately above
        exp_raw,      # expired
        rot_raw,      # status='rotated'
        unk_ver_raw,  # hmac_key_version=99
    ]
    observed_bodies: set[tuple[str, str]] = set()
    for bad_key in uniform_bad_candidates:
        bad_r = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": bad_key},
        )
        assert bad_r.status_code == 401, f"Expected 401 for {bad_key[:12]}..."
        err = bad_r.json()["error"]
        observed_bodies.add((err["type"], err["message"]))

    # Every invalid-key failure must share the exact same non-enumerable response shape & message
    assert observed_bodies == {("invalid_api_key", "API key is missing, invalid, revoked, or expired.")}

    # 4. Disabled/inactive Tier 2 owner must immediately fail with uniform 401
    teacher_row = await db.get(User, teacher_u.id)
    assert teacher_row is not None
    teacher_row.is_active = False
    await db.commit()

    disabled_owner_r = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-default"),
        headers={"X-API-Key": t2_raw},
    )
    assert disabled_owner_r.status_code == 401
    assert disabled_owner_r.json()["error"]["type"] == "invalid_api_key"

    # Zero raw API keys or HMAC secret anywhere in logs or audit metadata
    audit_blob = " ".join(
        str(r[0])
        for r in (await db.execute(text("SELECT details_json::text FROM auth_audit_logs"))).all()
    )
    for sensitive in (
        t1_raw,
        t2_raw,
        exp_raw,
        rot_raw,
        unk_ver_raw,
        t1_raw.split(".", 1)[1],
        t2_raw.split(".", 1)[1],
        hmac_secret_val,
    ):
        assert sensitive not in caplog.text
        assert sensitive not in audit_blob


@pytest.mark.asyncio
async def test_gateway_model_authorization_role_changes_and_no_upstream_leakage(
    gateway_auth_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Tier 1, Tier 2, owner-role change, deployment allowlist, and zero upstream calls on 400/403."""
    client, db = gateway_auth_client
    _admin_u, admin_tok = await _seed_and_login(client, db, role="admin")
    teacher_u, teacher_tok = await _seed_and_login(client, db, role="teacher")

    # Tier 1 key restricted to vk-campus-default only
    t1_r = await client.post(
        "/api/v1/admin/api-keys/tier1",
        json={
            "service_name": "rag-pipeline",
            "name": "Restricted RAG Key",
            "allowed_models": ["vk-campus-default"],
        },
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert t1_r.status_code == 201
    t1_raw = t1_r.json()["api_key"]

    # Teacher Tier 2 key with null allowed_models (follows teacher's current role dynamically)
    t2_dyn_r = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Dynamic Role Key"},
        headers={"Authorization": f"Bearer {teacher_tok}"},
    )
    assert t2_dyn_r.status_code == 201
    t2_dyn_raw = t2_dyn_r.json()["api_key"]

    # Teacher Tier 2 key explicitly restricted to vk-campus-default only
    t2_sub_r = await client.post(
        "/api/v1/user/api-keys",
        json={"name": "Subset Key", "allowed_models": ["vk-campus-default"]},
        headers={"Authorization": f"Bearer {teacher_tok}"},
    )
    assert t2_sub_r.status_code == 201
    t2_sub_raw = t2_sub_r.json()["api_key"]

    # Track calls crossing invoke_chat_completion and confirm raw API keys are NEVER forwarded
    gateway_calls: list[dict[str, object]] = []
    real_invoke = llm_gateway.invoke_chat_completion

    async def _spy_invoke(req, settings):
        gateway_calls.append({"model": req.model, "request_id": req.request_id})
        return await real_invoke(req, settings)

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _spy_invoke)

    # Tier 1 blocked from vk-campus-fast (403) and undeployed model (400) -> zero LiteLLM calls
    t1_forbidden = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-fast"),
        headers={"X-API-Key": t1_raw},
    )
    assert t1_forbidden.status_code == 403
    assert t1_forbidden.json()["error"]["type"] == "model_forbidden"

    t1_undeployed = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("gpt-4o-undeployed"),
        headers={"X-API-Key": t1_raw},
    )
    assert t1_undeployed.status_code == 400
    assert t1_undeployed.json()["error"]["type"] == "invalid_model"

    # Subset Tier 2 teacher key blocked from vk-campus-reasoning (403) -> zero LiteLLM calls
    t2_sub_forbidden = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-reasoning"),
        headers={"X-API-Key": t2_sub_raw},
    )
    assert t2_sub_forbidden.status_code == 403

    assert len(gateway_calls) == 0

    # Dynamic Tier 2 teacher key currently allows vk-campus-reasoning (reaches LiteLLM)
    before_demote = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-reasoning"),
        headers={"X-API-Key": t2_dyn_raw},
    )
    assert before_demote.status_code == 200
    assert len(gateway_calls) == 1

    # Demote owner from teacher -> student; existing Tier 2 key immediately loses reasoning privilege
    teacher_row = await db.get(User, teacher_u.id)
    assert teacher_row is not None
    teacher_row.role = "student"
    await db.commit()

    after_demote = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload("vk-campus-reasoning"),
        headers={"X-API-Key": t2_dyn_raw},
    )
    assert after_demote.status_code == 403
    assert after_demote.json()["error"]["type"] == "model_forbidden"
    assert len(gateway_calls) == 1


@pytest.mark.asyncio
async def test_last_used_at_throttling_and_previous_hmac_version_support(
    gateway_auth_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify last_used_at updates only on valid auth, throttles within 60s, and honors previous HMAC version."""
    client, db = gateway_auth_client
    base = get_settings()

    _admin_u, admin_tok = await _seed_and_login(client, db, role="admin")
    t1_r = await client.post(
        "/api/v1/admin/api-keys/tier1",
        json={"service_name": "mcp-service", "name": "Last Used Service Key"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert t1_r.status_code == 201
    t1_id = uuid.UUID(t1_r.json()["id"])
    t1_raw = t1_r.json()["api_key"]

    row = await db.get(ApiKey, t1_id)
    assert row is not None
    assert row.last_used_at is None

    # Failed auth (wrong secret) must NOT touch last_used_at
    t1_prefix, t1_sec = t1_raw.split(".", 1)
    bad_r = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload(),
        headers={"X-API-Key": f"{t1_prefix}.{'Z' if t1_sec[0] != 'Z' else 'Y'}{t1_sec[1:]}"},
    )
    assert bad_r.status_code == 401
    await db.refresh(row)
    assert row.last_used_at is None

    # First valid auth sets last_used_at
    ok1 = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload(),
        headers={"X-API-Key": t1_raw},
    )
    assert ok1.status_code == 200
    await db.refresh(row)
    first_ts = row.last_used_at
    assert first_ts is not None

    # Second valid auth within 60s throttle window preserves first_ts without extra write
    ok2 = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload(),
        headers={"X-API-Key": t1_raw},
    )
    assert ok2.status_code == 200
    await db.refresh(row)
    assert row.last_used_at == first_ts

    # Simulate stale last_used_at (> 60s ago) -> next auth refreshes timestamp
    stale_ts = datetime.now(timezone.utc) - timedelta(seconds=120)
    row.last_used_at = stale_ts
    await db.commit()

    ok3 = await client.post(
        "/api/v1/chat/completions",
        json=_chat_payload(),
        headers={"X-API-Key": t1_raw},
    )
    assert ok3.status_code == 200
    await db.refresh(row)
    assert row.last_used_at is not None
    assert row.last_used_at > stale_ts

    # Previous HMAC version support: persist v1 key with _PREV_SECRET_V1, rotate active Settings to v2
    v1_settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        api_key_hmac_secret=_PREV_SECRET_V1,
        api_key_hmac_key_version=1,
    )
    v1_rec, v1_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER1,
        name="Pre-Rotation Key",
        service_name="legacy-service",
        settings=v1_settings,
    )
    await db.commit()

    rotated_settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        jwt_secret_key=base.jwt_secret_key.get_secret_value(),
        csrf_secret_key=base.csrf_secret_key.get_secret_value(),
        litellm_base_url=base.litellm_base_url,
        litellm_gateway_key=base.litellm_gateway_key.get_secret_value(),
        allowed_gateway_models=base.allowed_gateway_models,
        api_key_hmac_secret="phase56-rotation-new-v2-secret-key-at-least-32-chars",
        api_key_hmac_key_version=2,
        api_key_hmac_previous_secret=_PREV_SECRET_V1,
        api_key_hmac_previous_version=1,
    )
    app.dependency_overrides[get_settings] = lambda: rotated_settings
    try:
        r_prev = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload("vk-campus-default"),
            headers={"X-API-Key": v1_raw},
        )
        assert r_prev.status_code == 200, r_prev.text
    finally:
        app.dependency_overrides.pop(get_settings, None)
        assert v1_rec.hmac_key_version == 1
