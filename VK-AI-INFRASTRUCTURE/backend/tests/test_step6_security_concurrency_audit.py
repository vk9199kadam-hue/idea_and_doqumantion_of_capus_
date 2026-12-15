"""Phase 6.7 security, concurrency, recovery, epoch safety, and log-redaction audit tests."""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
import uuid
from alembic import command
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import persist_generated_api_key
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import close_db, get_db_session, init_db
from app.main import app
from app.models.api_keys import ApiKeyTier
from app.models.auth import AuthAuditLog, User
from app.models.quotas import (
    InferenceRequest,
    InferenceRequestState,
    QuotaOutboxEvent,
    QuotaOutboxStatus,
    QuotaPolicy,
    QuotaPolicyScopeType,
    UsageLedgerEvent,
    utc_quota_period,
)
from app.redis.client import close_redis, get_redis_client, init_redis
from app.schemas.gateway import GatewayChatRequest, GatewayChatResponse, GatewayUsage
from app.services import llm_gateway
from app.services.llm_gateway import invoke_chat_completion
from app.services.quota_engine import (
    QuotaDecisionStatus,
    QuotaSettlementInput,
    quota_daily_key,
    quota_monthly_key,
    quota_reservation_key,
    reserve_quota,
    settle_quota,
)
from app.services.quota_policy import EffectiveQuotaScopePolicy
from app.services.quota_recovery import (
    process_pending_outbox_batch,
    rebuild_redis_quotas_from_postgres,
    settle_completed_request_transactionally,
    sweep_stale_inference_requests,
)
from app.services.token_estimator import estimate_chat_tokens_offline
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 6.7 audit tests.")
    return url


def _make_pool_client_and_session(test_db_url: str):
    """Create independent multi-connection engine & session factory on vk_ai_test for true concurrency."""
    engine = create_async_engine(test_db_url, pool_size=20, max_overflow=10)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = _override_db
    return engine, session_factory


async def _seed_user_and_login(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    role: str,
) -> tuple[User, dict[str, str]]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    email = f"p67.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    async with session_factory() as db:
        user = User(
            email=email,
            full_name=f"P67 {role.title()}",
            role=role,
            password_hash=pwd_svc.hash_password("CorrectHorse!123"),
            must_change_password=False,
            is_active=True,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "CorrectHorse!123", "client_mode": "api"},
    )
    assert resp.status_code == 200
    return user, {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _cleanup_redis_keys(redis, rids: list[str], scopes: set[str]) -> None:
    for rid in rids:
        await redis.delete(quota_reservation_key(rid))
    for sid in scopes:
        for pat in (
            f"quota:rpm:{sid}",
            f"quota:tpm:{sid}",
            f"quota:tpm_tokens:{sid}",
            f"quota:tpm_sum:{sid}",
            f"quota:daily:{sid}:*",
            f"quota:monthly:{sid}:*",
        ):
            keys = [k async for k in redis.scan_iter(match=pat)]
            if keys:
                await redis.delete(*keys)


async def _retire_test_outbox(session_factory: async_sessionmaker[AsyncSession], uids: list[uuid.UUID]) -> None:
    if not uids:
        return
    async with session_factory() as db:
        await db.execute(
            text(
                "UPDATE quota_outbox_events SET status = 'dead_letter' "
                "WHERE status = 'pending' AND request_id IN ("
                "  SELECT request_id FROM inference_requests WHERE user_id = ANY(:uids)"
                ")"
            ),
            {"uids": uids},
        )
        await db.commit()


@pytest.mark.asyncio
async def test_concurrent_http_reservations_rpm_tpm_monthly_and_tier2_shared_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    get_settings.cache_clear()
    settings = get_settings()
    init_db(settings)
    init_redis(settings)
    llm_gateway.init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    engine, session_factory = _make_pool_client_and_session(test_db_url)
    tracked_rids: list[str] = []
    tracked_scopes: set[str] = set()
    seeded_uids: list[uuid.UUID] = []

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost:3001") as client:
            student_rpm, _ = await _seed_user_and_login(client, session_factory, role="student")
            student_tpm, tpm_jwt = await _seed_user_and_login(client, session_factory, role="student")
            student_mon, _ = await _seed_user_and_login(client, session_factory, role="student")
            seeded_uids.extend([student_rpm.id, student_tpm.id, student_mon.id])

            async with session_factory() as db:
                # RPM user + 2 Tier 2 keys sharing owner budget
                k1, k1_raw = await persist_generated_api_key(
                    db, tier=ApiKeyTier.TIER2, name="ConcKey1", owner_user_id=student_rpm.id,
                    allowed_models=["vk-campus-default"], created_by_user_id=student_rpm.id, settings=settings,
                )
                k2, k2_raw = await persist_generated_api_key(
                    db, tier=ApiKeyTier.TIER2, name="ConcKey2", owner_user_id=student_rpm.id,
                    allowed_models=["vk-campus-default"], created_by_user_id=student_rpm.id, settings=settings,
                )
                # Monthly shared budget Tier 2 keys
                km1, km1_raw = await persist_generated_api_key(
                    db, tier=ApiKeyTier.TIER2, name="MonKey1", owner_user_id=student_mon.id,
                    allowed_models=["vk-campus-default"], created_by_user_id=student_mon.id, settings=settings,
                )
                km2, km2_raw = await persist_generated_api_key(
                    db, tier=ApiKeyTier.TIER2, name="MonKey2", owner_user_id=student_mon.id,
                    allowed_models=["vk-campus-default"], created_by_user_id=student_mon.id, settings=settings,
                )

                # Compute exact offline reservation per message ("Ping") with max_tokens=40
                sample_est = estimate_chat_tokens_offline(
                    model="vk-campus-default",
                    messages=[{"role": "user", "content": "Ping"}],
                    requested_max_tokens=40,
                    policy_max_output_tokens=100,
                    settings=settings,
                )
                per_req_res = sample_est.reserved_total_tokens

                db.add_all(
                    [
                        QuotaPolicy(
                            scope_type=QuotaPolicyScopeType.USER_OVERRIDE.value,
                            scope_key=f"user:{student_rpm.id}",
                            user_id=student_rpm.id,
                            rpm_limit=3,
                            tpm_limit=50_000,
                            daily_token_limit=50_000,
                            monthly_token_limit=100_000,
                            max_output_tokens=100,
                            is_enabled=True,
                        ),
                        QuotaPolicy(
                            scope_type=QuotaPolicyScopeType.USER_OVERRIDE.value,
                            scope_key=f"user:{student_tpm.id}",
                            user_id=student_tpm.id,
                            rpm_limit=50,
                            tpm_limit=per_req_res * 2 + 5,  # strictly allows 2 concurrent TPM reservations
                            daily_token_limit=50_000,
                            monthly_token_limit=100_000,
                            max_output_tokens=100,
                            is_enabled=True,
                        ),
                        QuotaPolicy(
                            scope_type=QuotaPolicyScopeType.USER_OVERRIDE.value,
                            scope_key=f"user:{student_mon.id}",
                            user_id=student_mon.id,
                            rpm_limit=50,
                            tpm_limit=50_000,
                            daily_token_limit=per_req_res * 2 + 5,
                            monthly_token_limit=per_req_res * 2 + 5,
                            max_output_tokens=100,
                            is_enabled=True,
                        ),
                    ]
                )
                await db.commit()

            tracked_scopes.update(
                {
                    f"user:{student_rpm.id}",
                    f"key:{k1.id}",
                    f"key:{k2.id}",
                    f"user:{student_tpm.id}",
                    f"user:{student_mon.id}",
                    f"key:{km1.id}",
                    f"key:{km2.id}",
                }
            )

            call_counter = 0

            async def _fake_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
                nonlocal call_counter
                call_counter += 1
                await asyncio.sleep(0.03)  # maximize in-flight overlap
                return GatewayChatResponse(
                    request_id=req.request_id or "x",
                    model=req.model,
                    content="Concurrent ok",
                    usage=GatewayUsage(prompt_tokens=15, completion_tokens=20, reasoning_tokens=5, total_tokens=35),
                )

            monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fake_gateway)

            # A. 8 concurrent Tier 2 shared-owner calls against RPM=3
            rpm_rids = [f"p67-rpm-{i}-{uuid.uuid4().hex[:6]}" for i in range(8)]
            tracked_rids.extend(rpm_rids)
            rpm_resps = await asyncio.gather(
                *[
                    client.post(
                        "/api/v1/chat/completions",
                        headers={"X-API-Key": k1_raw if i % 2 == 0 else k2_raw, "X-Request-ID": rpm_rids[i]},
                        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Ping"}], "max_tokens": 40},
                    )
                    for i in range(8)
                ]
            )
            assert sum(1 for r in rpm_resps if r.status_code == 200) == 3
            assert sum(1 for r in rpm_resps if r.status_code == 429) == 5
            assert call_counter == 3  # LiteLLM never reached on 429

            # B. 6 concurrent calls against strict TPM cap (2 allowed max)
            tpm_rids = [f"p67-tpm-{i}-{uuid.uuid4().hex[:6]}" for i in range(6)]
            tracked_rids.extend(tpm_rids)
            tpm_resps = await asyncio.gather(
                *[
                    client.post(
                        "/api/v1/chat/completions",
                        headers={**tpm_jwt, "X-Request-ID": tpm_rids[i]},
                        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Ping"}], "max_tokens": 40},
                    )
                    for i in range(6)
                ]
            )
            assert sum(1 for r in tpm_resps if r.status_code == 200) == 2
            assert sum(1 for r in tpm_resps if r.status_code == 429) == 4

            # C. 6 concurrent calls alternating km1/km2 against shared monthly budget (2 allowed max)
            mon_rids = [f"p67-mon-{i}-{uuid.uuid4().hex[:6]}" for i in range(6)]
            tracked_rids.extend(mon_rids)
            mon_resps = await asyncio.gather(
                *[
                    client.post(
                        "/api/v1/chat/completions",
                        headers={"X-API-Key": km1_raw if i % 2 == 0 else km2_raw, "X-Request-ID": mon_rids[i]},
                        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Ping"}], "max_tokens": 40},
                    )
                    for i in range(6)
                ]
            )
            assert sum(1 for r in mon_resps if r.status_code == 200) == 2
            assert sum(1 for r in mon_resps if r.status_code == 429) == 4
            assert call_counter == 7

            q_day, q_month = utc_quota_period(datetime.now(timezone.utc))
            # Check zero negative counters & exact billed total=70 for student_mon (2 * 35)
            assert int(await redis.get(quota_monthly_key(f"user:{student_mon.id}", q_month)) or 0) == 70
            assert int(await redis.get(quota_daily_key(f"user:{student_rpm.id}", q_day.isoformat())) or 0) == 105
    finally:
        app.dependency_overrides.clear()
        await _retire_test_outbox(session_factory, seeded_uids)
        await _cleanup_redis_keys(redis, tracked_rids, tracked_scopes)
        await llm_gateway.close_gateway_client()
        await close_redis()
        await close_db()
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_concurrent_duplicate_request_id_and_overage_settlement_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    get_settings.cache_clear()
    settings = get_settings()
    init_db(settings)
    init_redis(settings)
    llm_gateway.init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    engine, session_factory = _make_pool_client_and_session(test_db_url)
    tracked_rids: list[str] = []
    tracked_scopes: set[str] = set()
    seeded_uids: list[uuid.UUID] = []

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost:3001") as client:
            teacher, teacher_jwt = await _seed_user_and_login(client, session_factory, role="teacher")
            seeded_uids.append(teacher.id)
            tracked_scopes.add(f"user:{teacher.id}")

            calls = 0

            async def _overage_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.02)
                # Actual exceeds low reserved_output=40; reasoning_tokens=50 MUST NOT be double-counted!
                return GatewayChatResponse(
                    request_id=req.request_id or "x",
                    model=req.model,
                    content="Big reasoned response",
                    usage=GatewayUsage(prompt_tokens=120, completion_tokens=280, reasoning_tokens=50, total_tokens=400),
                )

            monkeypatch.setattr("app.api.chat.invoke_chat_completion", _overage_gateway)

            dup_rid = f"p67-dup-{uuid.uuid4().hex[:8]}"
            tracked_rids.append(dup_rid)
            resps = await asyncio.gather(
                *[
                    client.post(
                        "/api/v1/chat/completions",
                        headers={**teacher_jwt, "X-Request-ID": dup_rid},
                        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Short"}], "max_tokens": 40},
                    )
                    for _ in range(5)
                ]
            )
            statuses = sorted(r.status_code for r in resps)
            assert statuses == [200, 409, 409, 409, 409]
            assert calls == 1

            q_day, q_month = utc_quota_period(datetime.now(timezone.utc))
            assert int(await redis.get(quota_daily_key(f"user:{teacher.id}", q_day.isoformat())) or 0) == 400
            assert int(await redis.get(quota_monthly_key(f"user:{teacher.id}", q_month)) or 0) == 400

            # Duplicate outbox / settlement calls remain strictly idempotent (total stays 400)
            scope = EffectiveQuotaScopePolicy(
                scope_id=f"user:{teacher.id}", scope_kind="user", policy_source="test",
                rpm_limit=30, tpm_limit=60_000, daily_token_limit=250_000, monthly_token_limit=2_500_000, max_output_tokens=2048,
            )
            async with session_factory() as db:
                _inf, led, ob, replay = await settle_completed_request_transactionally(
                    db, request_id=dup_rid, actual_input_tokens=120, actual_output_tokens=280,
                    actual_reasoning_tokens=50, reservation_epoch=1, scopes=[scope],
                    quota_day=q_day.isoformat(), quota_month=q_month,
                )
                assert replay is True
                assert led.total_tokens == 400
                r_dup = await settle_quota(
                    redis,
                    settlement=QuotaSettlementInput(
                        request_id=dup_rid, outcome="completed", actual_input_tokens=120,
                        actual_output_tokens=280, actual_reasoning_tokens=50, actual_billed_total_tokens=400,
                        expected_epoch=1,
                    ),
                    scopes=[scope],
                    quota_day=q_day.isoformat(),
                    quota_month=q_month,
                )
                assert r_dup.status == QuotaDecisionStatus.ALREADY_RECONCILED
                assert ob.status == QuotaOutboxStatus.PUBLISHED.value
            assert int(await redis.get(quota_daily_key(f"user:{teacher.id}", q_day.isoformat())) or 0) == 400
    finally:
        app.dependency_overrides.clear()
        await _retire_test_outbox(session_factory, seeded_uids)
        await _cleanup_redis_keys(redis, tracked_rids, tracked_scopes)
        await llm_gateway.close_gateway_client()
        await close_redis()
        await close_db()
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_postgres_interruption_recovery_outbox_replay_and_live_rebuild_epoch_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    get_settings.cache_clear()
    settings = get_settings()
    init_db(settings)
    init_redis(settings)
    llm_gateway.init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    engine, session_factory = _make_pool_client_and_session(test_db_url)
    tracked_rids: list[str] = []
    tracked_scopes: set[str] = set()
    seeded_uids: list[uuid.UUID] = []

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost:3001") as client:
            teacher, teacher_jwt = await _seed_user_and_login(client, session_factory, role="teacher")
            seeded_uids.append(teacher.id)
            scope_id = f"user:{teacher.id}"
            tracked_scopes.add(scope_id)

            # 1. Simulate DB interruption after Redis reserve_quota -> stale sweeper + outbox recovers reservation
            async def _db_fail_reserve(*_args, **_kwargs):
                raise OperationalError("SELECT 1", {}, Exception("PG connection lost"))

            monkeypatch.setattr("app.api.chat.mark_request_reserved", _db_fail_reserve)
            rid_pg_drop = f"p67-pgdrop-{uuid.uuid4().hex[:8]}"
            tracked_rids.append(rid_pg_drop)
            with pytest.raises(OperationalError):
                await client.post(
                    "/api/v1/chat/completions",
                    headers={**teacher_jwt, "X-Request-ID": rid_pg_drop},
                    json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "PG crash"}], "max_tokens": 50},
                )

            q_day, q_month = utc_quota_period(datetime.now(timezone.utc))
            # Verify Redis DID hold reservation before recovery
            reserved_held = int(await redis.get(quota_daily_key(scope_id, q_day.isoformat())) or 0)
            assert reserved_held > 0

            # Transition stalled CREATED row to RESERVED past lease expiry (simulating pre-inference lease loss) & sweep
            async with session_factory() as db:
                row = (
                    await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_pg_drop))
                ).scalar_one()
                row.status = InferenceRequestState.RESERVED.value
                row.reserved_at = datetime.now(timezone.utc) - timedelta(seconds=600)
                row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
                await db.commit()

                sw = await sweep_stale_inference_requests(db, redis, settings=settings)
                assert sw["refunded_pre_inference"] >= 1
                await process_pending_outbox_batch(db, redis, settings=settings)

            assert int(await redis.get(quota_daily_key(scope_id, q_day.isoformat())) or 0) == 0

            # 2. Restore mark_request_reserved and run live concurrent traffic during Redis epoch rebuild
            monkeypatch.undo()
            async def _fast_ok(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
                await asyncio.sleep(0.02)
                return GatewayChatResponse(
                    request_id=req.request_id or "x",
                    model=req.model,
                    content="During rebuild",
                    usage=GatewayUsage(prompt_tokens=10, completion_tokens=20, reasoning_tokens=0, total_tokens=30),
                )

            monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fast_ok)

            live_rids = [f"p67-live-rb-{i}-{uuid.uuid4().hex[:6]}" for i in range(4)]
            tracked_rids.extend(live_rids)

            async def _run_rebuild() -> int:
                async with session_factory() as rdb:
                    rep = await rebuild_redis_quotas_from_postgres(rdb, redis, settings=settings)
                    assert rep.executed is True
                    return rep.epoch

            rb_epoch, *live_resps = await asyncio.gather(
                _run_rebuild(),
                *[
                    client.post(
                        "/api/v1/chat/completions",
                        headers={**teacher_jwt, "X-Request-ID": live_rids[i]},
                        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 30},
                    )
                    for i in range(4)
                ],
            )
            assert all(r.status_code == 200 for r in live_resps)
            assert int(await redis.get(quota_daily_key(scope_id, q_day.isoformat())) or 0) == 120

            # 3. Stale epoch settlement from pre-rebuild reservation is blocked with EPOCH_MISMATCH
            stale_rid = f"p67-stale-ep-{uuid.uuid4().hex[:8]}"
            tracked_rids.append(stale_rid)
            scope = EffectiveQuotaScopePolicy(
                scope_id=scope_id, scope_kind="user", policy_source="test",
                rpm_limit=50, tpm_limit=50_000, daily_token_limit=200_000, monthly_token_limit=2_000_000, max_output_tokens=1000,
            )
            est = estimate_chat_tokens_offline(
                model="vk-campus-default", messages=[{"role": "user", "content": "x"}],
                requested_max_tokens=20, policy_max_output_tokens=1000, settings=settings,
            )
            await reserve_quota(redis, request_id=stale_rid, scopes=[scope], estimate=est, settings=settings)
            stale_res = await settle_quota(
                redis,
                settlement=QuotaSettlementInput(
                    request_id=stale_rid, outcome="completed", actual_input_tokens=5,
                    actual_output_tokens=5, actual_reasoning_tokens=0, actual_billed_total_tokens=10,
                    expected_epoch=max(1, rb_epoch - 1),
                ),
                scopes=[scope],
            )
            assert stale_res.success is False
            assert stale_res.status == QuotaDecisionStatus.RESERVATION_STATE_CONFLICT
            assert stale_res.conflict_reason == "EPOCH_MISMATCH"
    finally:
        app.dependency_overrides.clear()
        await _retire_test_outbox(session_factory, seeded_uids)
        await _cleanup_redis_keys(redis, tracked_rids, tracked_scopes)
        await llm_gateway.close_gateway_client()
        await close_redis()
        await close_db()
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_malformed_upstream_usage_log_redaction_and_ownership_audit(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    get_settings.cache_clear()
    settings = get_settings()
    init_db(settings)
    init_redis(settings)
    llm_gateway.init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    engine, session_factory = _make_pool_client_and_session(test_db_url)
    tracked_rids: list[str] = []
    tracked_scopes: set[str] = set()
    seeded_uids: list[uuid.UUID] = []
    caplog.set_level(logging.DEBUG)

    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://localhost:3001") as client:
            admin, admin_jwt = await _seed_user_and_login(client, session_factory, role="admin")
            student_a, a_jwt = await _seed_user_and_login(client, session_factory, role="student")
            student_b, b_jwt = await _seed_user_and_login(client, session_factory, role="student")
            seeded_uids.extend([admin.id, student_a.id, student_b.id])

            async with session_factory() as db:
                t1, t1_raw = await persist_generated_api_key(
                    db, tier=ApiKeyTier.TIER1, name="AuditSvc", service_name=f"svc-{uuid.uuid4().hex[:6]}",
                    allowed_models=["vk-campus-default"], created_by_user_id=admin.id, settings=settings,
                )
                t2, t2_raw = await persist_generated_api_key(
                    db, tier=ApiKeyTier.TIER2, name="StudentAKey", owner_user_id=student_a.id,
                    allowed_models=["vk-campus-default"], created_by_user_id=student_a.id, settings=settings,
                )
                await db.commit()
            tracked_scopes.update({f"key:{t1.id}", f"key:{t2.id}", f"user:{student_a.id}", f"user:{student_b.id}"})

            # 1. Negative / malformed usage on upstream 200 OK -> 502 + UNKNOWN (no silent 0 or refund)
            async def _bad_usage_transport(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    status_code=200,
                    json={"model": "vk-campus-default", "choices": [{"message": {"content": "ok"}}], "usage": {"prompt_tokens": -5, "completion_tokens": "NaN"}},
                )

            fake_http = httpx.AsyncClient(
                base_url="http://litellm.invalid:4000",
                transport=httpx.MockTransport(_bad_usage_transport),
            )
            monkeypatch.setattr("app.api.chat.invoke_chat_completion", invoke_chat_completion)
            monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: fake_http)
            rid_bad = f"p67-badu-{uuid.uuid4().hex[:8]}"
            tracked_rids.append(rid_bad)
            canary_prompt = f"SECRET_CANARY_PROMPT_{uuid.uuid4().hex[:8]}"
            try:
                bad_resp = await client.post(
                    "/api/v1/chat/completions",
                    headers={"X-API-Key": t2_raw, "X-Request-ID": rid_bad},
                    json={"model": "vk-campus-default", "messages": [{"role": "user", "content": canary_prompt}], "max_tokens": 50},
                )
            finally:
                await fake_http.aclose()
            assert bad_resp.status_code == 502

            async with session_factory() as db:
                row_bad = (
                    await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_bad))
                ).scalar_one()
                assert row_bad.status == InferenceRequestState.UNKNOWN.value

            # 2. Tier 1 call + ownership check + log hygiene scan
            async def _good_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
                return GatewayChatResponse(
                    request_id=req.request_id or "x",
                    model=req.model,
                    content="Safe",
                    usage=GatewayUsage(prompt_tokens=10, completion_tokens=15, reasoning_tokens=0, total_tokens=25),
                )

            monkeypatch.setattr("app.api.chat.invoke_chat_completion", _good_gateway)
            rid_t1 = f"p67-t1-{uuid.uuid4().hex[:8]}"
            tracked_rids.append(rid_t1)
            assert (
                await client.post(
                    "/api/v1/chat/completions",
                    headers={"X-API-Key": t1_raw, "X-Request-ID": rid_t1},
                    json={"model": "vk-campus-default", "messages": [{"role": "user", "content": canary_prompt}], "max_tokens": 50},
                )
            ).status_code == 200

            # Student B cannot read Student A's key usage; Student A cannot access admin policies/reconcile
            assert (await client.get(f"/api/v1/user/api-keys/{t2.id}/usage", headers=b_jwt)).status_code == 404
            assert (await client.get("/api/v1/admin/quotas/policies", headers=a_jwt)).status_code == 403
            assert (await client.post("/api/v1/admin/quotas/reconcile", headers=a_jwt, json={})).status_code == 403
            assert (await client.get("/api/v1/admin/usage/summary", headers=admin_jwt)).status_code == 200

            # Verify zero secrets or canary prompt in Python logs or AuthAuditLog
            all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
            jwt_secret_token = a_jwt["Authorization"].split(" ", 1)[1]
            for forbidden in (
                t1_raw,
                t2_raw,
                jwt_secret_token,
                canary_prompt,
                settings.api_key_hmac_secret.get_secret_value(),
                settings.litellm_gateway_key.get_secret_value(),
            ):
                assert forbidden not in all_logs

            async with session_factory() as db:
                audit_rows = (
                    await db.execute(select(AuthAuditLog).where(AuthAuditLog.request_id.in_([rid_bad, rid_t1])))
                ).scalars().all()
                serialized_audit = "\n".join(str(r.details_json) for r in audit_rows)
                assert canary_prompt not in serialized_audit
                assert t1_raw not in serialized_audit
                assert t2_raw not in serialized_audit
    finally:
        app.dependency_overrides.clear()
        await _retire_test_outbox(session_factory, seeded_uids)
        await _cleanup_redis_keys(redis, tracked_rids, tracked_scopes)
        await llm_gateway.close_gateway_client()
        await close_redis()
        await close_db()
        await engine.dispose()
        get_settings.cache_clear()
