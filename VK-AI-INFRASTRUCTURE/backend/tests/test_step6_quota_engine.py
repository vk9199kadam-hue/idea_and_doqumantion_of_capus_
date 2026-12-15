"""Phase 6.3 tests for Redis Lua atomic reservation, settlement, policies, UNKNOWN retention, and concurrency."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
import uuid
from alembic import command
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.gateway_auth import GatewayCallerContext
from app.core.config import Settings, get_settings
from app.models.quotas import calculate_billed_total_tokens, utc_quota_period
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.quota_engine import (
    QuotaAccountingError,
    QuotaDecisionStatus,
    QuotaSettlementInput,
    quota_daily_key,
    quota_epoch_key,
    quota_monthly_key,
    quota_reservation_key,
    quota_rpm_key,
    quota_tpm_sum_key,
    reserve_quota,
    settle_quota,
)
from app.services.quota_policy import (
    EffectiveQuotaScopePolicy,
    QuotaPolicyConfigurationError,
    resolve_caller_quota_scopes,
)
from app.services.token_estimator import estimate_chat_tokens_offline
from tests.test_migrations import _alembic_config


def _settings(**overrides: object) -> Settings:
    base = get_settings()
    params: dict[str, object] = {
        "_env_file": None,
        "database_url": base.database_url.get_secret_value(),
        "redis_url": base.redis_url.get_secret_value(),
    }
    params.update(overrides)
    return Settings(**params)


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 6.3 DB policy tests.")
    return url


def _scope(
    scope_id: str,
    *,
    scope_kind: str = "api_key",
    rpm: int = 10,
    tpm: int = 10000,
    daily: int = 50000,
    monthly: int = 500000,
    max_output: int = 1024,
) -> EffectiveQuotaScopePolicy:
    return EffectiveQuotaScopePolicy(
        scope_id=scope_id,
        scope_kind=scope_kind,
        policy_source="test",
        rpm_limit=rpm,
        tpm_limit=tpm,
        daily_token_limit=daily,
        monthly_token_limit=monthly,
        max_output_tokens=max_output,
    )


async def _cleanup_redis_namespace(redis, namespace: str) -> None:
    keys = [k async for k in redis.scan_iter(match=f"{namespace}:*")]
    if keys:
        await redis.delete(*keys)


@pytest.mark.asyncio
async def test_atomic_reservation_limits_rollovers_and_zero_partial_mutations() -> None:
    settings = _settings()
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testq_{uuid.uuid4().hex[:12]}"
    t0 = datetime(2026, 12, 15, 23, 59, 50, tzinfo=timezone.utc)

    est = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=100,
        policy_max_output_tokens=1024,
        settings=settings,
    )
    req_cost = est.reserved_total_tokens  # input + 100

    try:
        key_scope = _scope(f"key:{uuid.uuid4()}", rpm=2, tpm=req_cost * 3, daily=req_cost * 4, monthly=req_cost * 5)
        user_scope = _scope(f"user:{uuid.uuid4()}", scope_kind="user", rpm=5, tpm=req_cost * 3, daily=req_cost * 2, monthly=req_cost * 2)

        # 1. Two reservations succeed cleanly on Scope 1 (RPM=2) & Scope 2 (Daily=2*cost)
        r1 = await reserve_quota(
            redis,
            request_id=f"r1-{uuid.uuid4().hex[:8]}",
            scopes=[key_scope, user_scope],
            estimate=est,
            settings=settings,
            now=t0,
            namespace=ns,
        )
        assert r1.allowed is True
        assert r1.status == QuotaDecisionStatus.RESERVED
        assert r1.epoch == 1
        assert r1.reserved_total_tokens == req_cost

        # Duplicate request_id must be rejected cleanly without adding RPM or tokens
        r1_dup = await reserve_quota(
            redis,
            request_id=r1.request_id,
            scopes=[key_scope, user_scope],
            estimate=est,
            settings=settings,
            now=t0,
            namespace=ns,
        )
        assert r1_dup.allowed is False
        assert r1_dup.status == QuotaDecisionStatus.DUPLICATE_REQUEST

        r2 = await reserve_quota(
            redis,
            request_id=f"r2-{uuid.uuid4().hex[:8]}",
            scopes=[key_scope, user_scope],
            estimate=est,
            settings=settings,
            now=t0 + timedelta(seconds=1),
            namespace=ns,
        )
        assert r2.allowed is True

        # 2. RPM exceeded on key_scope (limit=2); preflight rejection must not add an RPM member
        r_rpm = await reserve_quota(
            redis,
            request_id=f"rrpm-{uuid.uuid4().hex[:8]}",
            scopes=[key_scope, user_scope],
            estimate=est,
            settings=settings,
            now=t0 + timedelta(seconds=2),
            namespace=ns,
        )
        assert r_rpm.allowed is False
        assert r_rpm.status == QuotaDecisionStatus.RPM_EXCEEDED
        assert r_rpm.retry_after_seconds >= 1
        assert await redis.zcard(quota_rpm_key(key_scope.scope_id, ns)) == 2
        assert await redis.exists(quota_reservation_key(r_rpm.request_id, ns)) == 0

        # 3. Critical multi-scope atomicity: advance 61s so RPM resets, allow key_scope high daily,
        #    while user_scope fails Daily (daily=2*cost already full) -> key_scope MUST have ZERO mutation!
        t_roll = t0 + timedelta(seconds=61)  # 2026-12-16T00:00:51Z -> wait: also rolls day! Keep same day first:
        t_same_day = t0 + timedelta(seconds=5)
        high_rpm_key_scope = _scope(key_scope.scope_id, rpm=10, tpm=100000, daily=100000, monthly=100000)
        q_day_str = t_same_day.date().isoformat()
        q_month_str = t_same_day.strftime("%Y-%m")
        before_key_rpm = await redis.zcard(quota_rpm_key(high_rpm_key_scope.scope_id, ns))
        before_key_daily = int(await redis.get(quota_daily_key(high_rpm_key_scope.scope_id, q_day_str, ns)) or "0")
        before_key_monthly = int(await redis.get(quota_monthly_key(high_rpm_key_scope.scope_id, q_month_str, ns)) or "0")

        r_fail_scope2 = await reserve_quota(
            redis,
            request_id=f"failscope2-{uuid.uuid4().hex[:8]}",
            scopes=[high_rpm_key_scope, user_scope],
            estimate=est,
            settings=settings,
            now=t_same_day,
            namespace=ns,
        )
        assert r_fail_scope2.allowed is False
        assert r_fail_scope2.status == QuotaDecisionStatus.DAILY_BUDGET_EXCEEDED
        assert r_fail_scope2.rejected_scope == user_scope.scope_id
        assert r_fail_scope2.reset_at is not None

        # Zero partial mutations on Scope 1!
        assert await redis.zcard(quota_rpm_key(high_rpm_key_scope.scope_id, ns)) == before_key_rpm
        assert int(await redis.get(quota_daily_key(high_rpm_key_scope.scope_id, q_day_str, ns)) or "0") == before_key_daily
        assert int(await redis.get(quota_monthly_key(high_rpm_key_scope.scope_id, q_month_str, ns)) or "0") == before_key_monthly

        # 4. TPM exceeded & Monthly exceeded checks + UTC Day rollover (t_roll is next UTC day 2026-12-16)
        tpm_tight = _scope(f"key:{uuid.uuid4()}", rpm=10, tpm=req_cost, daily=req_cost * 10, monthly=req_cost * 10)
        rt1 = await reserve_quota(
            redis, request_id=f"tpm1-{uuid.uuid4().hex[:8]}", scopes=[tpm_tight], estimate=est, settings=settings, now=t0, namespace=ns
        )
        assert rt1.allowed is True
        rt2 = await reserve_quota(
            redis, request_id=f"tpm2-{uuid.uuid4().hex[:8]}", scopes=[tpm_tight], estimate=est, settings=settings, now=t0 + timedelta(seconds=10), namespace=ns
        )
        assert rt2.allowed is False
        assert rt2.status == QuotaDecisionStatus.TPM_EXCEEDED

        # 61s later: old TPM entry expired AND UTC day rolled over -> succeeds on clean next day!
        rt3 = await reserve_quota(
            redis, request_id=f"tpm3-{uuid.uuid4().hex[:8]}", scopes=[tpm_tight], estimate=est, settings=settings, now=t_roll, namespace=ns
        )
        assert rt3.allowed is True
        assert rt3.quota_day == "2026-12-16"

        # Monthly budget exceeded
        monthly_tight = _scope(f"key:{uuid.uuid4()}", rpm=10, tpm=req_cost * 10, daily=req_cost, monthly=req_cost)
        rm1 = await reserve_quota(
            redis, request_id=f"mon1-{uuid.uuid4().hex[:8]}", scopes=[monthly_tight], estimate=est, settings=settings, now=t0, namespace=ns
        )
        assert rm1.allowed is True
        rm2 = await reserve_quota(
            redis, request_id=f"mon2-{uuid.uuid4().hex[:8]}", scopes=[monthly_tight], estimate=est, settings=settings, now=t_roll, namespace=ns
        )
        assert rm2.allowed is False
        assert rm2.status == QuotaDecisionStatus.MONTHLY_BUDGET_EXCEEDED

        # UTC month rollover (2027-01) resets monthly bucket cleanly
        t_next_month = datetime(2027, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
        rm3 = await reserve_quota(
            redis, request_id=f"mon3-{uuid.uuid4().hex[:8]}", scopes=[monthly_tight], estimate=est, settings=settings, now=t_next_month, namespace=ns
        )
        assert rm3.allowed is True
        assert rm3.quota_month == "2027-01"

        # Output-token limit rejection when strict clamp_output_tokens=False
        out_res = await reserve_quota(
            redis,
            request_id=f"out-{uuid.uuid4().hex[:8]}",
            scopes=[_scope(f"key:{uuid.uuid4()}", max_output=50)],
            estimate=est,
            settings=settings,
            requested_output_tokens=100,
            clamp_output_tokens=False,
            now=t0,
            namespace=ns,
        )
        assert out_res.allowed is False
        assert out_res.status == QuotaDecisionStatus.OUTPUT_LIMIT_EXCEEDED

        # Fail-closed when Redis unavailable
        res_none = await reserve_quota(
            None, request_id=f"none-{uuid.uuid4().hex[:8]}", scopes=[tpm_tight], estimate=est, settings=settings, namespace=ns
        )
        assert res_none.allowed is False
        assert res_none.status == QuotaDecisionStatus.REDIS_UNAVAILABLE

        class BrokenRedis:
            async def eval(self, *args, **kwargs):
                raise RedisConnectionError("redis down")

        res_err = await reserve_quota(
            BrokenRedis(), request_id=f"err-{uuid.uuid4().hex[:8]}", scopes=[tpm_tight], estimate=est, settings=settings, namespace=ns
        )
        assert res_err.allowed is False
        assert res_err.status == QuotaDecisionStatus.REDIS_UNAVAILABLE
    finally:
        await _cleanup_redis_namespace(redis, ns)
        await close_redis()


@pytest.mark.asyncio
async def test_settlement_refunds_unknown_retention_idempotency_and_epoch_safety() -> None:
    settings = _settings(quota_reservation_lease_seconds=120)
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testq_{uuid.uuid4().hex[:12]}"
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
    est = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=200,
        policy_max_output_tokens=1024,
        settings=settings,
    )
    reserved = est.reserved_total_tokens  # input + 200

    try:
        sc = _scope(f"key:{uuid.uuid4()}", rpm=20, tpm=50000, daily=50000, monthly=500000)
        q_day, q_month = utc_quota_period(t0)
        d_key = quota_daily_key(sc.scope_id, q_day.isoformat(), ns)
        m_key = quota_monthly_key(sc.scope_id, q_month, ns)
        tpm_sum_k = quota_tpm_sum_key(sc.scope_id, ns)
        rpm_k = quota_rpm_key(sc.scope_id, ns)

        # 1. Actual usage BELOW reservation -> unused tokens refunded cleanly, RPM kept
        req1 = f"s1-{uuid.uuid4().hex[:8]}"
        res1 = await reserve_quota(redis, request_id=req1, scopes=[sc], estimate=est, settings=settings, now=t0, namespace=ns)
        assert res1.allowed is True
        set1 = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(
                request_id=req1,
                outcome="completed",
                actual_input_tokens=20,
                actual_output_tokens=30,
                actual_reasoning_tokens=10,
                actual_billed_total_tokens=calculate_billed_total_tokens(20, 30),
                expected_epoch=res1.epoch,
            ),
            scopes=[sc],
            now=t0 + timedelta(seconds=1),
            namespace=ns,
        )
        assert set1.success is True
        assert set1.status == QuotaDecisionStatus.RECONCILED
        assert set1.actual_billed_total_tokens == 50
        assert int(await redis.get(d_key)) == 50
        assert int(await redis.get(m_key)) == 50
        assert int(await redis.get(tpm_sum_k)) == 50
        assert await redis.zcard(rpm_k) == 1

        # Duplicate settlement is idempotent (zero changes)
        set1_dup = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(
                request_id=req1,
                outcome="completed",
                actual_input_tokens=20,
                actual_output_tokens=30,
                actual_reasoning_tokens=10,
                actual_billed_total_tokens=50,
                expected_epoch=res1.epoch,
            ),
            scopes=[sc],
            now=t0 + timedelta(seconds=2),
            namespace=ns,
        )
        assert set1_dup.success is True
        assert set1_dup.status == QuotaDecisionStatus.ALREADY_RECONCILED
        assert set1_dup.idempotent_replay is True
        assert int(await redis.get(d_key)) == 50

        # 2. Actual usage EQUAL to & EXCEEDING reservation
        req2 = f"s2-{uuid.uuid4().hex[:8]}"
        res2 = await reserve_quota(redis, request_id=req2, scopes=[sc], estimate=est, settings=settings, now=t0 + timedelta(seconds=3), namespace=ns)
        set2 = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(
                request_id=req2,
                outcome="completed",
                actual_input_tokens=100,
                actual_output_tokens=reserved,  # 100 + reserved > reserved
                actual_billed_total_tokens=100 + reserved,
                expected_epoch=res2.epoch,
            ),
            scopes=[sc],
            now=t0 + timedelta(seconds=4),
            namespace=ns,
        )
        assert set2.success is True
        assert int(await redis.get(d_key)) == 50 + 100 + reserved

        # 3. Confirmed zero-token failure refund restores reserved tokens while preserving RPM
        req3 = f"s3-{uuid.uuid4().hex[:8]}"
        before_d = int(await redis.get(d_key))
        before_rpm = await redis.zcard(rpm_k)
        res3 = await reserve_quota(redis, request_id=req3, scopes=[sc], estimate=est, settings=settings, now=t0 + timedelta(seconds=5), namespace=ns)
        assert int(await redis.get(d_key)) == before_d + reserved
        set3 = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(
                request_id=req3,
                outcome="failed_refund",
                actual_input_tokens=0,
                actual_output_tokens=0,
                actual_reasoning_tokens=0,
                actual_billed_total_tokens=0,
                expected_epoch=res3.epoch,
            ),
            scopes=[sc],
            now=t0 + timedelta(seconds=6),
            namespace=ns,
        )
        assert set3.success is True
        assert set3.status == QuotaDecisionStatus.RECONCILED
        assert int(await redis.get(d_key)) == before_d
        assert await redis.zcard(rpm_k) == before_rpm + 1  # RPM preserved

        # 4. UNKNOWN reservation retained and NOT auto-refunded
        req4 = f"s4-{uuid.uuid4().hex[:8]}"
        res4 = await reserve_quota(redis, request_id=req4, scopes=[sc], estimate=est, settings=settings, now=t0 + timedelta(seconds=7), namespace=ns)
        before_unknown_d = int(await redis.get(d_key))
        set4_unk = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(request_id=req4, outcome="unknown", expected_epoch=res4.epoch),
            scopes=[sc],
            now=t0 + timedelta(seconds=8),
            namespace=ns,
        )
        assert set4_unk.success is True
        assert set4_unk.status == QuotaDecisionStatus.MARKED_UNKNOWN
        assert int(await redis.get(d_key)) == before_unknown_d  # Reservation stays held!

        # Attempting automatic failed_refund on UNKNOWN is rejected cleanly
        set4_refund_try = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(request_id=req4, outcome="failed_refund", expected_epoch=res4.epoch),
            scopes=[sc],
            now=t0 + timedelta(seconds=9),
            namespace=ns,
        )
        assert set4_refund_try.success is False
        assert set4_refund_try.status == QuotaDecisionStatus.RESERVATION_STATE_CONFLICT
        assert int(await redis.get(d_key)) == before_unknown_d

        # 5. Stale/expired lease rejected; Epoch mismatch rejected; Reasoning double-counting rejected
        req5 = f"s5-{uuid.uuid4().hex[:8]}"
        res5 = await reserve_quota(redis, request_id=req5, scopes=[sc], estimate=est, settings=settings, now=t0 + timedelta(seconds=10), namespace=ns)
        set5_expired = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(request_id=req5, outcome="completed", actual_input_tokens=10, actual_output_tokens=10, actual_billed_total_tokens=20, expected_epoch=res5.epoch),
            scopes=[sc],
            now=t0 + timedelta(seconds=135),  # > 120s lease
            namespace=ns,
        )
        assert set5_expired.success is False
        assert set5_expired.status == QuotaDecisionStatus.RESERVATION_STATE_CONFLICT

        # Epoch mismatch (bump epoch key as Phase 6.4 rebuild would)
        await redis.incr(quota_epoch_key(ns))
        set5_epoch = await settle_quota(
            redis,
            settlement=QuotaSettlementInput(request_id=req5, outcome="completed", actual_input_tokens=10, actual_output_tokens=10, actual_billed_total_tokens=20, expected_epoch=res5.epoch),
            scopes=[sc],
            now=t0 + timedelta(seconds=12),
            namespace=ns,
        )
        assert set5_epoch.success is False
        assert set5_epoch.status == QuotaDecisionStatus.RESERVATION_STATE_CONFLICT

        with pytest.raises(QuotaAccountingError):
            QuotaSettlementInput(
                request_id=req5,
                outcome="completed",
                actual_input_tokens=40,
                actual_output_tokens=60,
                actual_reasoning_tokens=25,
                actual_billed_total_tokens=125,  # double-counting forbidden
            )
    finally:
        await _cleanup_redis_namespace(redis, ns)
        await close_redis()


@pytest.mark.asyncio
async def test_tier1_tier2_shared_user_and_portal_policy_resolution_and_ceilings() -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    settings = _settings(step6_ceiling_max_rpm=200, quota_tier1_default_rpm=150, quota_role_admin_rpm=120)
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testq_{uuid.uuid4().hex[:12]}"

    engine = create_async_engine(test_db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    student_id = uuid.uuid4()
    key_a_id = uuid.uuid4()
    key_b_id = uuid.uuid4()
    t1_key_id = uuid.uuid4()

    try:
        async with session_factory() as db:
            await db.execute(
                text(
                    "INSERT INTO users (id, email, full_name, role, password_hash) "
                    "VALUES (:uid, :email, 'Student Quota', 'student', 'h')"
                ),
                {"uid": student_id, "email": f"stu-{uuid.uuid4().hex[:8]}@vk.edu"},
            )
            await db.execute(
                text(
                    "INSERT INTO api_keys (id, key_hash, hmac_key_version, key_prefix, tier, owner_user_id, name) "
                    "VALUES (:ka, :ha, 1, 'vk-user-111111111111', 'tier2', :uid, 'Key A'), "
                    "(:kb, :hb, 1, 'vk-user-222222222222', 'tier2', :uid, 'Key B')"
                ),
                {"ka": key_a_id, "ha": uuid.uuid4().hex * 2, "kb": key_b_id, "hb": uuid.uuid4().hex * 2, "uid": student_id},
            )
            await db.execute(
                text(
                    "INSERT INTO api_keys (id, key_hash, hmac_key_version, key_prefix, tier, service_name, name) "
                    "VALUES (:kt1, :ht1, 1, 'vk-campus-333333333333', 'tier1', 'rag-pipeline', 'RAG Key')"
                ),
                {"kt1": t1_key_id, "ht1": uuid.uuid4().hex * 2},
            )
            # Tighten student user override daily budget to 1000 tokens
            await db.execute(
                text(
                    "INSERT INTO quota_policies (scope_type, scope_key, user_id, rpm_limit, tpm_limit, daily_token_limit, monthly_token_limit, max_output_tokens) "
                    "VALUES ('user_override', :skey, :uid, 20, 20000, 1000, 50000, 1024)"
                ),
                {"skey": f"user:{student_id}", "uid": student_id},
            )
            await db.commit()

            student_obj = SimpleNamespace(id=student_id, role="student")
            ctx_t1 = GatewayCallerContext(
                auth_method="api_key_tier1", caller_kind="service", user=None, api_key=SimpleNamespace(id=t1_key_id), actor_user_id=None, target_user_id=None, service_name="rag-pipeline", allowed_models=["vk-campus-default"]
            )
            ctx_ka = GatewayCallerContext(
                auth_method="api_key_tier2", caller_kind="user", user=student_obj, api_key=SimpleNamespace(id=key_a_id), actor_user_id=student_id, target_user_id=student_id, service_name=None, allowed_models=["vk-campus-default"]
            )
            ctx_kb = GatewayCallerContext(
                auth_method="api_key_tier2", caller_kind="user", user=student_obj, api_key=SimpleNamespace(id=key_b_id), actor_user_id=student_id, target_user_id=student_id, service_name=None, allowed_models=["vk-campus-default"]
            )
            ctx_jwt = GatewayCallerContext(
                auth_method="jwt", caller_kind="user", user=student_obj, api_key=None, actor_user_id=student_id, target_user_id=student_id, service_name=None, allowed_models=["vk-campus-default"]
            )

            s_t1 = await resolve_caller_quota_scopes(ctx_t1, db=db, settings=settings)
            assert [s.scope_id for s in s_t1] == [f"key:{t1_key_id}"]
            assert s_t1[0].rpm_limit == 150

            s_ka = await resolve_caller_quota_scopes(ctx_ka, db=db, settings=settings)
            s_kb = await resolve_caller_quota_scopes(ctx_kb, db=db, settings=settings)
            s_jwt = await resolve_caller_quota_scopes(ctx_jwt, db=db, settings=settings)
            assert [s.scope_id for s in s_ka] == [f"key:{key_a_id}", f"user:{student_id}"]
            assert [s.scope_id for s in s_kb] == [f"key:{key_b_id}", f"user:{student_id}"]
            assert [s.scope_id for s in s_jwt] == [f"user:{student_id}"]
            assert s_ka[1].daily_token_limit == 1000

            # Key A consumes ~700 tokens; Key B attempting 600 tokens MUST fail on shared user budget!
            est_700 = estimate_chat_tokens_offline(
                model="vk-campus-default", messages=[{"role": "user", "content": "Hi"}], requested_max_tokens=600, policy_max_output_tokens=1024, settings=settings
            )
            r_a = await reserve_quota(
                redis, request_id=f"ka-{uuid.uuid4().hex[:8]}", scopes=s_ka, estimate=est_700, settings=settings, namespace=ns
            )
            assert r_a.allowed is True

            r_b = await reserve_quota(
                redis, request_id=f"kb-{uuid.uuid4().hex[:8]}", scopes=s_kb, estimate=est_700, settings=settings, namespace=ns
            )
            assert r_b.allowed is False
            assert r_b.status == QuotaDecisionStatus.DAILY_BUDGET_EXCEEDED
            assert r_b.rejected_scope == f"user:{student_id}"

            # Ceiling enforcement: a DB override exceeding tightened STEP6_CEILING_MAX_RPM (200) must be rejected
            await db.execute(
                text("UPDATE quota_policies SET rpm_limit = 500 WHERE scope_key = :skey"),
                {"skey": f"user:{student_id}"},
            )
            await db.commit()
            with pytest.raises(QuotaPolicyConfigurationError):
                await resolve_caller_quota_scopes(ctx_jwt, db=db, settings=settings)
    finally:
        # Clean test DB rows cleanly in order (policies cascade or delete first, then api_keys, then user)
        async with session_factory() as db:
            await db.execute(text("DELETE FROM quota_policies WHERE scope_key = :skey"), {"skey": f"user:{student_id}"})
            await db.execute(text("DELETE FROM api_keys WHERE id IN (:k1, :k2, :k3)"), {"k1": key_a_id, "k2": key_b_id, "k3": t1_key_id})
            await db.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": student_id})
            await db.commit()
        await _cleanup_redis_namespace(redis, ns)
        await close_redis()
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_redis_parallel_concurrency_and_idempotency() -> None:
    settings = _settings()
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testq_{uuid.uuid4().hex[:12]}"
    t0 = datetime(2026, 12, 15, 14, 0, 0, tzinfo=timezone.utc)
    est = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=300,
        policy_max_output_tokens=1024,
        settings=settings,
    )
    cost = est.reserved_total_tokens

    try:
        # 1. Parallel RPM race: 25 concurrent calls vs 5 RPM limit -> exact 5 allowed
        rpm_scope = _scope(f"key:{uuid.uuid4()}", rpm=5, tpm=cost * 100, daily=cost * 100, monthly=cost * 100)
        rpm_results = await asyncio.gather(
            *[
                reserve_quota(
                    redis,
                    request_id=f"crpm-{i}-{uuid.uuid4().hex[:6]}",
                    scopes=[rpm_scope],
                    estimate=est,
                    settings=settings,
                    now=t0,
                    namespace=ns,
                )
                for i in range(25)
            ]
        )
        allowed_rpm = [r for r in rpm_results if r.allowed]
        rejected_rpm = [r for r in rpm_results if not r.allowed]
        assert len(allowed_rpm) == 5
        assert len(rejected_rpm) == 20
        assert all(r.status == QuotaDecisionStatus.RPM_EXCEEDED for r in rejected_rpm)

        # 2. Parallel multi-scope Daily token race: 15 Tier 2 calls sharing owner cap = 3 * cost
        key_a = _scope(f"key:{uuid.uuid4()}", rpm=50, tpm=cost * 50, daily=cost * 10, monthly=cost * 20)
        key_b = _scope(f"key:{uuid.uuid4()}", rpm=50, tpm=cost * 50, daily=cost * 10, monthly=cost * 20)
        shared_user = _scope(f"user:{uuid.uuid4()}", scope_kind="user", rpm=50, tpm=cost * 50, daily=cost * 3, monthly=cost * 10)
        daily_results = await asyncio.gather(
            *[
                reserve_quota(
                    redis,
                    request_id=f"cdaily-{i}-{uuid.uuid4().hex[:6]}",
                    scopes=[key_a if i % 2 == 0 else key_b, shared_user],
                    estimate=est,
                    settings=settings,
                    now=t0,
                    namespace=ns,
                )
                for i in range(15)
            ]
        )
        allowed_daily = [r for r in daily_results if r.allowed]
        assert len(allowed_daily) == 3
        q_day, q_month = utc_quota_period(t0)
        user_daily_total = int(await redis.get(quota_daily_key(shared_user.scope_id, q_day.isoformat(), ns)))
        assert user_daily_total == cost * 3

        # 3. Parallel duplicate request_id retries + parallel concurrent settlements
        dup_id = f"dup-{uuid.uuid4().hex[:8]}"
        race_scope = _scope(f"key:{uuid.uuid4()}", rpm=20, tpm=cost * 20, daily=cost * 20, monthly=cost * 20)
        dup_results = await asyncio.gather(
            *[
                reserve_quota(
                    redis, request_id=dup_id, scopes=[race_scope], estimate=est, settings=settings, now=t0, namespace=ns
                )
                for _ in range(10)
            ]
        )
        assert sum(1 for r in dup_results if r.allowed) == 1
        assert sum(1 for r in dup_results if r.status == QuotaDecisionStatus.DUPLICATE_REQUEST) == 9
        epoch = next(r.epoch for r in dup_results if r.allowed)

        # Parallel settlements on the exact same request_id -> settled exactly once!
        settle_results = await asyncio.gather(
            *[
                settle_quota(
                    redis,
                    settlement=QuotaSettlementInput(
                        request_id=dup_id,
                        outcome="completed",
                        actual_input_tokens=15,
                        actual_output_tokens=25,
                        actual_billed_total_tokens=40,
                        expected_epoch=epoch,
                    ),
                    scopes=[race_scope],
                    now=t0 + timedelta(seconds=1),
                    namespace=ns,
                )
                for _ in range(10)
            ]
        )
        assert sum(1 for s in settle_results if s.status == QuotaDecisionStatus.RECONCILED) == 1
        assert sum(1 for s in settle_results if s.status == QuotaDecisionStatus.ALREADY_RECONCILED) == 9
        assert int(await redis.get(quota_daily_key(race_scope.scope_id, q_day.isoformat(), ns))) == 40
        assert int(await redis.get(quota_monthly_key(race_scope.scope_id, q_month, ns))) == 40
    finally:
        await _cleanup_redis_namespace(redis, ns)
        await close_redis()
