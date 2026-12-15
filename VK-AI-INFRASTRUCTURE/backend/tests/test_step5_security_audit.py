"""Phase 5.7 tests for Redis invalid API-key brute-force throttling, trusted proxies, and audit hardening."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
import logging
import os
import uuid
from alembic import command
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.audit import sanitize_audit_details
from app.auth.passwords import password_service_from_settings
from app.auth.rate_limit import (
    _api_key_fail_redis_key,
    check_api_key_rate_limit,
    record_failed_api_key_attempt,
)
from app.core.config import Settings, get_settings
from app.database.session import close_db, get_db_session, init_db
from app.main import app
from app.models import ApiKey, AuthAuditLog, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 5.7 tests on vk_ai_test.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url, "TEST_DATABASE_URL must be isolated from live vk_ai_db DATABASE_URL."
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head_p57() -> str:
    """Ensure vk_ai_test is migrated to head synchronously before async event loops start."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")
    return test_db_url


@pytest_asyncio.fixture
async def security_client(
    ensure_test_db_head_p57: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Provide savepoint-isolated AsyncClient + AsyncSession running exclusively against vk_ai_test."""
    test_db_url = ensure_test_db_head_p57
    get_settings.cache_clear()
    settings = get_settings()

    init_db(settings)
    init_redis(settings)
    init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)
    for key in [k async for k in redis.scan_iter("quota:res:audit-*")]:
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
            for key in [k async for k in redis.scan_iter("auth:rl:*")]:
                await redis.delete(key)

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
    email = f"p57.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"P57 {role.title()}",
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


def _chat_payload(model: str = "vk-campus-default") -> dict[str, object]:
    return {"model": model, "messages": [{"role": "user", "content": "security check"}]}


def test_audit_details_sanitization_scrubs_keys_and_inline_credentials() -> None:
    """Verify key markers and inline credential patterns are redacted without altering safe fields."""
    sample_t1 = f"vk-campus-0123456789ab.{'A' * 43}"
    sample_t2 = f"vk-user-fedcba987654.{'B' * 43}"
    sample_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MSJ9.signaturexyz123"
    cleaned = sanitize_audit_details(
        {
            "key_id": "11111111-1111-1111-1111-111111111111",
            "key_prefix": "vk-campus-0123456789ab",
            "key_hash": "deadbeef" * 8,
            "api_key": sample_t1,
            "hmac_secret": "top-secret-value",
            "authorization": f"Bearer {sample_jwt}",
            "headers": {"X-API-Key": sample_t2},
            "reason": f"rejected {sample_t1} and Bearer {sample_jwt} and {sample_t2}",
        }
    )
    assert cleaned["key_id"] == "11111111-1111-1111-1111-111111111111"
    assert cleaned["key_prefix"] == "vk-campus-0123456789ab"
    assert cleaned["key_hash"] == "[REDACTED]"
    assert cleaned["api_key"] == "[REDACTED]"
    assert cleaned["hmac_secret"] == "[REDACTED]"
    assert cleaned["authorization"] == "[REDACTED]"
    assert cleaned["headers"] == "[REDACTED]"
    assert sample_t1 not in cleaned["reason"]
    assert sample_t2 not in cleaned["reason"]
    assert sample_jwt not in cleaned["reason"]


@pytest.mark.asyncio
async def test_real_redis_api_key_throttling_proxy_isolation_expiry_and_fail_closed(
    security_client: tuple[AsyncClient, AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify threshold, 429+Retry-After, window reset, valid exclusion, proxy spoofing, and Redis outage."""
    client, db = security_client
    caplog.set_level(logging.DEBUG)
    redis = get_redis_client()
    base = get_settings()

    admin_u, admin_tok = await _seed_and_login(client, db, role="admin")
    stu_u, stu_tok = await _seed_and_login(client, db, role="student")

    t1_r = await client.post(
        "/api/v1/admin/api-keys/tier1",
        json={"service_name": "college-chatbot", "name": "Throttle Check Key"},
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert t1_r.status_code == 201
    t1_raw = t1_r.json()["api_key"]

    # Configure bounded test threshold=3, window=2s, trusted proxy=127.0.0.1/32
    test_settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        jwt_secret_key=base.jwt_secret_key.get_secret_value(),
        csrf_secret_key=base.csrf_secret_key.get_secret_value(),
        litellm_base_url=base.litellm_base_url,
        litellm_gateway_key=base.litellm_gateway_key.get_secret_value(),
        allowed_gateway_models=base.allowed_gateway_models,
        api_key_hmac_secret=base.api_key_hmac_secret.get_secret_value(),
        api_key_hmac_key_version=base.api_key_hmac_key_version,
        trusted_proxy_cidrs="127.0.0.1/32",
        api_key_fail_limit_max=3,
        api_key_fail_window_seconds=2,
        api_key_throttle_fail_closed=True,
    )
    app.dependency_overrides[get_settings] = lambda: test_settings
    try:
        ip_a = "198.51.100.10"
        ip_b = "198.51.100.20"
        bad_key = f"vk-campus-{'0' * 12}.{'Z' * 43}"

        # 1. Successful requests do NOT increment invalid counter
        for _ in range(4):
            ok = await client.post(
                "/api/v1/chat/completions",
                json=_chat_payload(),
                headers={"X-API-Key": t1_raw, "X-Forwarded-For": f"1.2.3.4, {ip_a}"},
            )
            assert ok.status_code == 200
        key_a = _api_key_fail_redis_key(ip_a, test_settings)
        assert await redis.get(key_a) is None

        # 2. First 3 invalid attempts from ip_a return uniform 401; Redis key uses hashed fingerprint + TTL > 0
        for idx in range(3):
            r = await client.post(
                "/api/v1/chat/completions",
                json=_chat_payload(),
                headers={"X-API-Key": bad_key, "X-Forwarded-For": f"9.9.9.9, {ip_a}"},
            )
            assert r.status_code == 401
            assert r.json()["error"]["type"] == "invalid_api_key"
            assert int(await redis.get(key_a) or 0) == idx + 1
            assert 0 < await redis.ttl(key_a) <= 2

        # Confirm neither raw API key nor raw IP is stored in Redis keys/values
        redis_keys = [k async for k in redis.scan_iter("auth:rl:*")]
        assert all(ip_a not in k and bad_key not in k for k in redis_keys)

        # 3. 4th attempt exceeds threshold -> HTTP 429 + Retry-After
        blocked = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": bad_key, "X-Forwarded-For": ip_a},
        )
        assert blocked.status_code == 429
        assert blocked.json()["error"]["type"] == "rate_limited"
        assert int(blocked.headers["Retry-After"]) >= 1

        # 4. Different client IP (ip_b) is NOT blocked, and valid JWT remains functional
        other_ip_valid = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": t1_raw, "X-Forwarded-For": ip_b},
        )
        assert other_ip_valid.status_code == 200

        jwt_ok = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"Authorization": f"Bearer {stu_tok}", "X-Forwarded-For": ip_a},
        )
        assert jwt_ok.status_code == 200

        # 5. Wait for 2s TTL window expiration -> counter resets cleanly
        await asyncio.sleep(2.3)
        after_expiry = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": bad_key, "X-Forwarded-For": ip_a},
        )
        assert after_expiry.status_code == 401

        # 6. Untrusted peer cannot spoof X-Forwarded-For (empty trusted_proxy_cidrs ignores headers)
        no_proxy_settings = test_settings.model_copy(update={"trusted_proxy_cidrs": ""})
        app.dependency_overrides[get_settings] = lambda: no_proxy_settings
        for _ in range(3):
            r = await client.post(
                "/api/v1/chat/completions",
                json=_chat_payload(),
                headers={"X-API-Key": bad_key, "X-Forwarded-For": f"203.0.113.{_ + 1}"},
            )
            assert r.status_code == 401
        spoof_blocked = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": bad_key, "X-Forwarded-For": "203.0.113.99"},
        )
        assert spoof_blocked.status_code == 429

        # 7. Redis unavailable fails closed with sanitized 503 (zero Redis exception leaked)
        await close_redis()
        outage = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": bad_key, "X-Forwarded-For": ip_b},
        )
        assert outage.status_code == 503
        assert outage.json()["error"]["type"] == "auth_backend_unavailable"
        assert "redis" not in outage.text.lower() or "temporarily unavailable" in outage.text.lower()
        assert base.redis_url.get_secret_value() not in outage.text
        assert base.redis_url.get_secret_value() not in caplog.text

        # Unit check against broken Redis client directly
        class _BrokenRedis:
            async def get(self, *_args):
                raise RedisConnectionError("redis://:secret_pw@redis:6379/0 down")

            async def eval(self, *_args):
                raise RedisConnectionError("redis://:secret_pw@redis:6379/0 down")

        dec1 = await check_api_key_rate_limit(
            _BrokenRedis(), client_ip=ip_b, settings=no_proxy_settings  # type: ignore[arg-type]
        )
        assert dec1.allowed is False
        assert dec1.degraded is True
        dec2 = await record_failed_api_key_attempt(
            _BrokenRedis(), client_ip=ip_b, settings=no_proxy_settings  # type: ignore[arg-type]
        )
        assert dec2.allowed is False
        assert dec2.degraded is True
        assert "secret_pw" not in caplog.text
    finally:
        app.dependency_overrides.pop(get_settings, None)
        init_redis(base)


def test_concurrent_invalid_api_key_attempts_respect_atomic_threshold_on_test_db() -> None:
    """Prove atomic Lua throttling enforces threshold cleanly under concurrent invalid bursts."""
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")

    async def _run() -> tuple[list[int], int, int]:
        get_settings.cache_clear()
        base = get_settings()
        burst_settings = Settings(
            _env_file=None,
            database_url=base.database_url.get_secret_value(),
            redis_url=base.redis_url.get_secret_value(),
            jwt_secret_key=base.jwt_secret_key.get_secret_value(),
            csrf_secret_key=base.csrf_secret_key.get_secret_value(),
            litellm_base_url=base.litellm_base_url,
            litellm_gateway_key=base.litellm_gateway_key.get_secret_value(),
            allowed_gateway_models=base.allowed_gateway_models,
            api_key_hmac_secret=base.api_key_hmac_secret.get_secret_value(),
            api_key_hmac_key_version=base.api_key_hmac_key_version,
            trusted_proxy_cidrs="127.0.0.1/32",
            api_key_fail_limit_max=5,
            api_key_fail_window_seconds=60,
            api_key_throttle_fail_closed=True,
        )
        init_redis(base)
        init_gateway_client(base)
        redis = get_redis_client()
        burst_ip = f"198.51.100.{uuid.uuid4().int % 200 + 30}"
        rl_key = _api_key_fail_redis_key(burst_ip, burst_settings)
        await redis.delete(rl_key)

        engine = create_async_engine(test_db_url)
        session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

        async def _override_db() -> AsyncIterator[AsyncSession]:
            async with session_factory() as s:
                yield s

        app.dependency_overrides[get_db_session] = _override_db
        app.dependency_overrides[get_settings] = lambda: burst_settings
        try:
            transport = ASGITransport(app=app)
            bad_key = f"vk-user-{'1' * 12}.{'C' * 43}"
            async with AsyncClient(transport=transport, base_url="http://localhost:3001") as c:
                responses = await asyncio.gather(
                    *[
                        c.post(
                            "/api/v1/chat/completions",
                            json=_chat_payload(),
                            headers={"X-API-Key": bad_key, "X-Forwarded-For": burst_ip},
                        )
                        for _ in range(12)
                    ]
                )
            statuses = sorted(r.status_code for r in responses)
            count_val = int(await redis.get(rl_key) or 0)
            ttl_val = int(await redis.ttl(rl_key))
            await redis.delete(rl_key)
            return statuses, count_val, ttl_val
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()
            await close_gateway_client()
            await close_redis()

    try:
        statuses, count_val, ttl_val = asyncio.run(_run())
        assert statuses.count(401) == 5, f"Expected 5x401, got {statuses}"
        assert statuses.count(429) == 7, f"Expected 7x429, got {statuses}"
        assert count_val == 12
        assert 0 < ttl_val <= 60
    finally:
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


@pytest.mark.asyncio
async def test_hardened_audit_events_coverage_and_no_duplicates_or_leaks(
    security_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify full lifecycle & gateway audit event types, single-event semantics, and zero secret leaks."""
    client, db = security_client
    base = get_settings()
    hmac_secret_val = base.api_key_hmac_secret.get_secret_value()
    redis = get_redis_client()

    admin_u, admin_tok = await _seed_and_login(client, db, role="admin")
    tea_u, tea_tok = await _seed_and_login(client, db, role="teacher")
    stu_u, stu_tok = await _seed_and_login(client, db, role="student")

    # Configure limit=2 for deterministic throttled event capture
    audit_settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        jwt_secret_key=base.jwt_secret_key.get_secret_value(),
        csrf_secret_key=base.csrf_secret_key.get_secret_value(),
        litellm_base_url=base.litellm_base_url,
        litellm_gateway_key=base.litellm_gateway_key.get_secret_value(),
        allowed_gateway_models=base.allowed_gateway_models,
        api_key_hmac_secret=hmac_secret_val,
        api_key_hmac_key_version=base.api_key_hmac_key_version,
        trusted_proxy_cidrs="127.0.0.1/32",
        api_key_fail_limit_max=2,
        api_key_fail_window_seconds=60,
        api_key_throttle_fail_closed=True,
    )
    app.dependency_overrides[get_settings] = lambda: audit_settings
    try:
        # 1. Create Tier 1 and Tier 2 keys -> api_key_created
        t1_r = await client.post(
            "/api/v1/admin/api-keys/tier1",
            json={"service_name": "rag-pipeline", "name": "Audit T1 Key"},
            headers={"Authorization": f"Bearer {admin_tok}"},
        )
        assert t1_r.status_code == 201
        t1_id = t1_r.json()["id"]
        t1_raw = t1_r.json()["api_key"]

        t2_r = await client.post(
            "/api/v1/user/api-keys",
            json={"name": "Audit T2 Key"},
            headers={"Authorization": f"Bearer {tea_tok}"},
        )
        assert t2_r.status_code == 201
        t2_id = t2_r.json()["id"]
        t2_raw = t2_r.json()["api_key"]

        # Create an expired key -> api_key_auth_rejected (expired)
        exp_r = await client.post(
            "/api/v1/user/api-keys",
            json={"name": "Audit Expired Key", "expires_in_days": 3},
            headers={"Authorization": f"Bearer {stu_tok}"},
        )
        assert exp_r.status_code == 201
        exp_id = uuid.UUID(exp_r.json()["id"])
        exp_raw = exp_r.json()["api_key"]
        exp_row = await db.get(ApiKey, exp_id)
        assert exp_row is not None
        exp_row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        await db.commit()

        # 2. Successful Tier 1 and Tier 2 auth (from distinct clean IPs)
        ok_t1 = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": t1_raw, "X-Forwarded-For": "198.51.100.51", "X-Request-ID": "audit-t1-ok"},
        )
        assert ok_t1.status_code == 200

        ok_t2 = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": t2_raw, "X-Forwarded-For": "198.51.100.52", "X-Request-ID": "audit-t2-ok"},
        )
        assert ok_t2.status_code == 200

        # 3. Revoke Tier 1 key -> api_key_revoked, then attempt auth -> api_key_auth_rejected (revoked)
        rev_r = await client.post(
            f"/api/v1/admin/api-keys/{t1_id}/revoke",
            json={"reason": "audit revoke"},
            headers={"Authorization": f"Bearer {admin_tok}"},
        )
        assert rev_r.status_code == 200

        rej_rev = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": t1_raw, "X-Forwarded-For": "198.51.100.53", "X-Request-ID": "audit-rev"},
        )
        assert rej_rev.status_code == 401

        rej_exp = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": exp_raw, "X-Forwarded-For": "198.51.100.54", "X-Request-ID": "audit-exp"},
        )
        assert rej_exp.status_code == 401

        # 4. Trigger invalid key failure + throttle from 198.51.100.55 (2x 401, 3rd -> 429)
        bad_key = f"vk-campus-{'2' * 12}.{'D' * 43}"
        for i in range(2):
            inv = await client.post(
                "/api/v1/chat/completions",
                json=_chat_payload(),
                headers={"X-API-Key": bad_key, "X-Forwarded-For": "198.51.100.55", "X-Request-ID": f"audit-inv-{i}"},
            )
            assert inv.status_code == 401
        thr = await client.post(
            "/api/v1/chat/completions",
            json=_chat_payload(),
            headers={"X-API-Key": bad_key, "X-Forwarded-For": "198.51.100.55", "X-Request-ID": "audit-thr"},
        )
        assert thr.status_code == 429

        # Inspect persisted audit logs on vk_ai_test
        all_rows = list((await db.execute(select(AuthAuditLog))).scalars().all())
        events = {r.event_type for r in all_rows}
        assert {
            "api_key_created",
            "api_key_revoked",
            "api_key_auth_success",
            "api_key_auth_rejected",
            "api_key_auth_failed",
            "api_key_auth_throttled",
            "chat_completion",
        }.issubset(events)

        # Verify single auth event per request_id (no duplicate api_key_auth_* rows)
        for req_id, expected_event in (
            ("audit-t1-ok", "api_key_auth_success"),
            ("audit-t2-ok", "api_key_auth_success"),
            ("audit-rev", "api_key_auth_rejected"),
            ("audit-exp", "api_key_auth_rejected"),
            ("audit-inv-0", "api_key_auth_failed"),
            ("audit-thr", "api_key_auth_throttled"),
        ):
            matching = [
                r for r in all_rows if r.request_id == req_id and r.event_type.startswith("api_key_auth_")
            ]
            assert len(matching) == 1, f"Expected 1 auth audit event for {req_id}, got {matching}"
            assert matching[0].event_type == expected_event

        # Verify key_id UUID preserved for lifecycle & valid/rejected key events
        t1_create_logs = [
            r for r in all_rows if r.event_type == "api_key_created" and r.details_json.get("key_id") == t1_id
        ]
        assert len(t1_create_logs) == 1
        t2_auth_logs = [
            r
            for r in all_rows
            if r.event_type == "api_key_auth_success" and r.details_json.get("key_id") == t2_id
        ]
        assert len(t2_auth_logs) == 1
        assert t2_auth_logs[0].actor_user_id == tea_u.id

        # Verify zero raw keys, secrets, hashes, or JWTs leaked in auth_audit_logs
        full_audit_text = " ".join(str(r.details_json) + " " + (r.user_agent or "") for r in all_rows)
        for secret_val in (
            t1_raw,
            t2_raw,
            exp_raw,
            bad_key,
            t1_raw.split(".", 1)[1],
            t2_raw.split(".", 1)[1],
            admin_tok,
            tea_tok,
            stu_tok,
            hmac_secret_val,
        ):
            assert secret_val not in full_audit_text
    finally:
        app.dependency_overrides.pop(get_settings, None)
        for k in [k async for k in redis.scan_iter("auth:rl:*")]:
            await redis.delete(k)
