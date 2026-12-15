"""Phase 6.4 checkpoint tests for durable lifecycle, outbox worker, UNKNOWN sweep, and concurrency-safe Redis rebuild."""

import asyncio
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
import uuid
from alembic import command
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.gateway_auth import GatewayCallerContext
from app.core.config import Settings, get_settings
from app.models.auth import AuthAuditLog
from app.models.quotas import (
    InferenceRequest,
    InferenceRequestState,
    QuotaOutboxEvent,
    QuotaOutboxStatus,
    UsageLedgerEvent,
)
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.quota_engine import (
    QuotaDecisionStatus,
    quota_daily_key,
    quota_epoch_key,
    quota_monthly_key,
    quota_rebuild_active_key,
    quota_reservation_key,
    quota_rpm_key,
    reserve_quota,
)
from app.services.quota_policy import EffectiveQuotaScopePolicy
from app.services.quota_recovery import (
    DuplicateInferenceRequestError,
    _BEGIN_REBUILD_LUA,
    _FINALIZE_REBUILD_LUA,
    apply_outbox_event_to_redis,
    create_inference_request,
    mark_request_inference_running,
    mark_request_reserved,
    mark_request_unknown_transactionally,
    process_pending_outbox_batch,
    rebuild_redis_quotas_from_postgres,
    settle_completed_request_transactionally,
    settle_zero_token_failure_transactionally,
    sweep_stale_inference_requests,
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
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 6.4 recovery tests.")
    return url


async def _cleanup_redis_ns(redis, ns: str) -> None:
    keys = [k async for k in redis.scan_iter(match=f"{ns}:*")]
    if keys:
        await redis.delete(*keys)


async def _seed_user_and_clean_helpers(session_factory, uid: uuid.UUID) -> None:
    async with session_factory() as db:
        await db.execute(
            text(
                "UPDATE quota_outbox_events SET status = 'dead_letter' "
                "WHERE status = 'pending'"
            )
        )
        await db.execute(
            text(
                "INSERT INTO users (id, email, full_name, role, password_hash) "
                "VALUES (:uid, :email, 'Recovery User', 'teacher', 'h')"
            ),
            {"uid": uid, "email": f"rec-{uuid.uuid4().hex[:8]}@vk.edu"},
        )
        await db.commit()


async def _delete_test_user_rows(test_db_url: str, uid: uuid.UUID) -> None:
    # usage_ledger_events and auth_audit_logs are append-only immutable in vk_ai_test;
    # keep committed test rows isolated via unique per-test uid/request_id and settle/mark any
    # leftover pending outbox rows dead_letter only if still pending so subsequent tests start clean.
    engine = create_async_engine(test_db_url)
    try:
        async with engine.begin() as conn:
            req_ids = (
                await conn.execute(
                    text("SELECT request_id FROM inference_requests WHERE user_id = :uid"),
                    {"uid": uid},
                )
            ).scalars().all()
            if req_ids:
                await conn.execute(
                    text(
                        "UPDATE quota_outbox_events SET status = 'dead_letter' "
                        "WHERE request_id = ANY(:rids) AND status = 'pending'"
                    ),
                    {"rids": list(req_ids)},
                )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_lifecycle_settlement_outbox_idempotency_and_unknown_retention() -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    settings = _settings()
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testrec_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(test_db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    uid = uuid.uuid4()
    await _seed_user_and_clean_helpers(session_factory, uid)

    scope = EffectiveQuotaScopePolicy(
        scope_id=f"user:{uid}",
        scope_kind="user",
        policy_source="test",
        rpm_limit=20,
        tpm_limit=50000,
        daily_token_limit=50000,
        monthly_token_limit=500000,
        max_output_tokens=1024,
    )
    est = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=200,
        policy_max_output_tokens=1024,
        settings=settings,
    )
    caller = GatewayCallerContext(
        auth_method="jwt",
        caller_kind="user",
        user=SimpleNamespace(id=uid, role="teacher"),
        api_key=None,
        actor_user_id=uid,
        target_user_id=uid,
        service_name=None,
        allowed_models=["vk-campus-default"],
    )

    try:
        async with session_factory() as db:
            # 1. Completed lifecycle: CREATED -> RESERVED -> INFERENCE_RUNNING -> COMPLETED + Ledger + Outbox
            rid1 = f"rec1-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db,
                request_id=rid1,
                caller=caller,
                model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens,
                reserved_output_tokens=est.effective_max_output_tokens,
            )
            with pytest.raises(DuplicateInferenceRequestError):
                await create_inference_request(
                    db,
                    request_id=rid1,
                    caller=caller,
                    model="vk-campus-default",
                    reserved_input_tokens=10,
                    reserved_output_tokens=10,
                )

            r_res = await reserve_quota(redis, request_id=rid1, scopes=[scope], estimate=est, settings=settings, namespace=ns)
            assert r_res.allowed is True
            await mark_request_reserved(db, request_id=rid1, lease_seconds=settings.quota_reservation_lease_seconds)
            await mark_request_inference_running(db, request_id=rid1, lease_seconds=settings.quota_reservation_lease_seconds)

            inf, ledger, outbox, replay1 = await settle_completed_request_transactionally(
                db,
                request_id=rid1,
                actual_input_tokens=20,
                actual_output_tokens=30,
                actual_reasoning_tokens=10,
                reservation_epoch=r_res.epoch,
                scopes=[scope],
                quota_day=r_res.quota_day,
                quota_month=r_res.quota_month,
            )
            assert replay1 is False
            assert inf.status == InferenceRequestState.COMPLETED.value
            assert ledger.total_tokens == 50  # 20 + 30 (reasoning 10 not double-counted)
            assert outbox.status == QuotaOutboxStatus.PENDING.value

            # Re-calling settlement is idempotent in PostgreSQL (zero duplicate ledger/outbox)
            _inf2, ledger2, outbox2, replay2 = await settle_completed_request_transactionally(
                db,
                request_id=rid1,
                actual_input_tokens=20,
                actual_output_tokens=30,
                actual_reasoning_tokens=10,
                reservation_epoch=r_res.epoch,
                scopes=[scope],
                quota_day=r_res.quota_day,
                quota_month=r_res.quota_month,
            )
            assert replay2 is True
            assert ledger2.id == ledger.id
            assert outbox2.id == outbox.id

            ok = await apply_outbox_event_to_redis(db, redis, outbox=outbox, settings=settings, namespace=ns)
            assert ok is True
            assert outbox.status == QuotaOutboxStatus.PUBLISHED.value
            assert int(await redis.get(quota_daily_key(scope.scope_id, r_res.quota_day, ns))) == 50

            # 2. Ambiguous UNKNOWN request holds reservation and creates audit log without refund
            rid_unk = f"recunk-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db, request_id=rid_unk, caller=caller, model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens, reserved_output_tokens=est.effective_max_output_tokens,
            )
            r_unk = await reserve_quota(redis, request_id=rid_unk, scopes=[scope], estimate=est, settings=settings, namespace=ns)
            await mark_request_reserved(db, request_id=rid_unk, lease_seconds=300)
            await mark_request_inference_running(db, request_id=rid_unk, lease_seconds=300)
            unk_row = await mark_request_unknown_transactionally(db, request_id=rid_unk, error_type="gateway_timeout")
            assert unk_row.status == InferenceRequestState.UNKNOWN.value
            assert int(await redis.get(quota_daily_key(scope.scope_id, r_unk.quota_day, ns))) == 50 + est.reserved_total_tokens
            unk_audit = (
                await db.execute(
                    select(AuthAuditLog).where(
                        AuthAuditLog.request_id == rid_unk,
                        AuthAuditLog.event_type == "quota_unknown_request_detected",
                    )
                )
            ).scalar_one_or_none()
            assert unk_audit is not None
    finally:
        await _cleanup_redis_ns(redis, ns)
        await close_redis()
        await engine.dispose()
        await _delete_test_user_rows(test_db_url, uid)


@pytest.mark.asyncio
async def test_outbox_worker_exponential_backoff_retry_and_dead_letter() -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    settings = _settings(quota_outbox_retry_base_seconds=5, quota_outbox_retry_max_seconds=20, quota_outbox_max_attempts=3)
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testrec_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(test_db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    uid = uuid.uuid4()
    await _seed_user_and_clean_helpers(session_factory, uid)

    scope = EffectiveQuotaScopePolicy(
        scope_id=f"user:{uid}", scope_kind="user", policy_source="test",
        rpm_limit=20, tpm_limit=50000, daily_token_limit=50000, monthly_token_limit=500000, max_output_tokens=1024,
    )
    est = estimate_chat_tokens_offline(
        model="vk-campus-default", messages=[{"role": "user", "content": "Hi"}],
        requested_max_tokens=150, policy_max_output_tokens=1024, settings=settings,
    )
    caller = GatewayCallerContext(
        auth_method="jwt", caller_kind="user", user=SimpleNamespace(id=uid, role="teacher"),
        api_key=None, actor_user_id=uid, target_user_id=uid, service_name=None, allowed_models=["vk-campus-default"],
    )

    try:
        async with session_factory() as db:
            # Scenario A: Outbox fails when Redis=None -> retries with exponential backoff -> dead_letter at attempt 3
            rid_dl = f"dl-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db, request_id=rid_dl, caller=caller, model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens, reserved_output_tokens=est.effective_max_output_tokens,
            )
            await mark_request_reserved(db, request_id=rid_dl, lease_seconds=300)
            await mark_request_inference_running(db, request_id=rid_dl, lease_seconds=300)
            _, _, ob_dl, _ = await settle_completed_request_transactionally(
                db, request_id=rid_dl, actual_input_tokens=10, actual_output_tokens=20, actual_reasoning_tokens=0,
                reservation_epoch=1, scopes=[scope], quota_day="2026-12-15", quota_month="2026-12",
            )
            t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
            s1 = await process_pending_outbox_batch(db, None, settings=settings, namespace=ns, now=t0)
            assert s1["retried"] == 1
            await db.refresh(ob_dl)
            assert ob_dl.attempt_count == 1
            assert ob_dl.status == QuotaOutboxStatus.PENDING.value
            assert ob_dl.next_retry_at == t0 + timedelta(seconds=5)

            s2 = await process_pending_outbox_batch(db, None, settings=settings, namespace=ns, now=t0 + timedelta(seconds=6))
            assert s2["retried"] == 1
            await db.refresh(ob_dl)
            assert ob_dl.attempt_count == 2
            assert ob_dl.next_retry_at == t0 + timedelta(seconds=16)  # +10s backoff

            s3 = await process_pending_outbox_batch(db, None, settings=settings, namespace=ns, now=t0 + timedelta(seconds=20))
            assert s3["dead_letter"] == 1
            await db.refresh(ob_dl)
            assert ob_dl.attempt_count == 3
            assert ob_dl.status == QuotaOutboxStatus.DEAD_LETTER.value

            # Scenario B: Redis briefly unavailable during initial commit, then worker reconciles when Redis recovers
            rid_ok = f"obok-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db, request_id=rid_ok, caller=caller, model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens, reserved_output_tokens=est.effective_max_output_tokens,
            )
            r_ok = await reserve_quota(redis, request_id=rid_ok, scopes=[scope], estimate=est, settings=settings, namespace=ns)
            await mark_request_reserved(db, request_id=rid_ok, lease_seconds=300)
            await mark_request_inference_running(db, request_id=rid_ok, lease_seconds=300)
            _, _, ob_ok, _ = await settle_completed_request_transactionally(
                db, request_id=rid_ok, actual_input_tokens=15, actual_output_tokens=25, actual_reasoning_tokens=0,
                reservation_epoch=r_ok.epoch, scopes=[scope], quota_day=r_ok.quota_day, quota_month=r_ok.quota_month,
            )
            s_recover = await process_pending_outbox_batch(db, redis, settings=settings, namespace=ns)
            assert s_recover["published"] == 1
            await db.refresh(ob_ok)
            assert ob_ok.status == QuotaOutboxStatus.PUBLISHED.value
            assert int(await redis.get(quota_daily_key(scope.scope_id, r_ok.quota_day, ns))) == 40
    finally:
        await _cleanup_redis_ns(redis, ns)
        await close_redis()
        await engine.dispose()
        await _delete_test_user_rows(test_db_url, uid)


@pytest.mark.asyncio
async def test_stale_lease_sweeper_pre_inference_refund_vs_post_transmission_unknown() -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    settings = _settings(quota_reservation_lease_seconds=60)
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testrec_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(test_db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    uid = uuid.uuid4()
    await _seed_user_and_clean_helpers(session_factory, uid)

    scope = EffectiveQuotaScopePolicy(
        scope_id=f"user:{uid}", scope_kind="user", policy_source="test",
        rpm_limit=20, tpm_limit=50000, daily_token_limit=50000, monthly_token_limit=500000, max_output_tokens=1024,
    )
    est = estimate_chat_tokens_offline(
        model="vk-campus-default", messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=100, policy_max_output_tokens=1024, settings=settings,
    )
    caller = GatewayCallerContext(
        auth_method="jwt", caller_kind="user", user=SimpleNamespace(id=uid, role="teacher"),
        api_key=None, actor_user_id=uid, target_user_id=uid, service_name=None, allowed_models=["vk-campus-default"],
    )
    t0 = datetime.now(timezone.utc) - timedelta(seconds=180)

    try:
        async with session_factory() as db:
            # 1. Stale RESERVED (never entered INFERENCE_RUNNING)
            rid_pre = f"swpre-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db, request_id=rid_pre, caller=caller, model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens, reserved_output_tokens=est.effective_max_output_tokens,
            )
            r_pre = await reserve_quota(redis, request_id=rid_pre, scopes=[scope], estimate=est, settings=settings, now=t0, namespace=ns)
            await mark_request_reserved(db, request_id=rid_pre, lease_seconds=60, now=t0)

            # 2. Stale INFERENCE_RUNNING (worker crashed after transmission)
            rid_run = f"swrun-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db, request_id=rid_run, caller=caller, model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens, reserved_output_tokens=est.effective_max_output_tokens,
            )
            r_run = await reserve_quota(redis, request_id=rid_run, scopes=[scope], estimate=est, settings=settings, now=t0, namespace=ns)
            await mark_request_reserved(db, request_id=rid_run, lease_seconds=60, now=t0)
            await mark_request_inference_running(db, request_id=rid_run, lease_seconds=60, now=t0)

            before_daily = int(await redis.get(quota_daily_key(scope.scope_id, r_pre.quota_day, ns)))
            assert before_daily == 2 * est.reserved_total_tokens

            sweep_res = await sweep_stale_inference_requests(db, redis, settings=settings, namespace=ns)
            assert sweep_res["refunded_pre_inference"] == 1
            assert sweep_res["marked_unknown"] == 1

            # Process outbox refund for pre-inference expiration
            ob_res = await process_pending_outbox_batch(db, redis, settings=settings, namespace=ns)
            assert ob_res["published"] == 1

            # Pre-inference was refunded, while INFERENCE_RUNNING -> UNKNOWN stays reserved!
            after_daily = int(await redis.get(quota_daily_key(scope.scope_id, r_run.quota_day, ns)))
            assert after_daily == est.reserved_total_tokens
            assert await redis.hget(quota_reservation_key(rid_run, ns), "status") == "UNKNOWN"
            assert await redis.zcard(quota_rpm_key(scope.scope_id, ns)) == 2  # RPM preserved

            # Second sweep is a clean idempotent no-op
            sweep_res2 = await sweep_stale_inference_requests(db, redis, settings=settings, namespace=ns)
            assert sweep_res2["swept"] == 0
    finally:
        await _cleanup_redis_ns(redis, ns)
        await close_redis()
        await engine.dispose()
        await _delete_test_user_rows(test_db_url, uid)


@pytest.mark.asyncio
async def test_concurrency_safe_redis_rebuild_unknown_retention_stale_outbox_and_live_traffic() -> None:
    test_db_url = _get_test_db_url()
    await asyncio.to_thread(command.upgrade, _alembic_config(test_db_url), "head")
    settings = _settings()
    init_redis(settings)
    redis = get_redis_client()
    ns = f"testrec_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(test_db_url)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    uid = uuid.uuid4()
    await _seed_user_and_clean_helpers(session_factory, uid)

    scope = EffectiveQuotaScopePolicy(
        scope_id=f"user:{uid}", scope_kind="user", policy_source="test",
        rpm_limit=50, tpm_limit=100000, daily_token_limit=100000, monthly_token_limit=1000000, max_output_tokens=1024,
    )
    est = estimate_chat_tokens_offline(
        model="vk-campus-default", messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=200, policy_max_output_tokens=1024, settings=settings,
    )
    caller = GatewayCallerContext(
        auth_method="jwt", caller_kind="user", user=SimpleNamespace(id=uid, role="teacher"),
        api_key=None, actor_user_id=uid, target_user_id=uid, service_name=None, allowed_models=["vk-campus-default"],
    )
    now = datetime.now(timezone.utc)
    q_day_str = now.date().isoformat()
    q_month = now.strftime("%Y-%m")

    try:
        async with session_factory() as db:
            # 1. Completed request persisted to PG with pending stale outbox event (75 billed tokens)
            rid_done = f"rbd-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db, request_id=rid_done, caller=caller, model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens, reserved_output_tokens=est.effective_max_output_tokens,
            )
            await mark_request_reserved(db, request_id=rid_done, lease_seconds=300, now=now)
            await mark_request_inference_running(db, request_id=rid_done, lease_seconds=300, now=now)
            _, _, stale_ob, _ = await settle_completed_request_transactionally(
                db, request_id=rid_done, actual_input_tokens=25, actual_output_tokens=50, actual_reasoning_tokens=10,
                reservation_epoch=1, scopes=[scope], quota_day=q_day_str, quota_month=q_month, now=now,
            )

            # 2. UNKNOWN request in PG holding reserved_total_tokens
            rid_unk = f"rbu-{uuid.uuid4().hex[:8]}"
            await create_inference_request(
                db, request_id=rid_unk, caller=caller, model="vk-campus-default",
                reserved_input_tokens=est.estimated_input_tokens, reserved_output_tokens=est.effective_max_output_tokens,
            )
            await mark_request_reserved(db, request_id=rid_unk, lease_seconds=300, now=now)
            await mark_request_inference_running(db, request_id=rid_unk, lease_seconds=300, now=now)
            await mark_request_unknown_transactionally(db, request_id=rid_unk, error_type="timeout", now=now)

            # Corrupt/wipe Redis keys (e.g. cold restart + drifted garbage)
            await _cleanup_redis_ns(redis, ns)
            await redis.set(quota_daily_key(scope.scope_id, q_day_str, ns), 999999)

            # Rebuild Redis from PostgreSQL
            rep1 = await rebuild_redis_quotas_from_postgres(
                db, redis, settings=settings, actor_user_id=uid, namespace=ns, now=now
            )
            assert rep1.executed is True
            assert rep1.epoch == 2
            expected_base = 75 + est.reserved_total_tokens
            assert int(await redis.get(quota_daily_key(scope.scope_id, q_day_str, ns))) == expected_base
            assert int(await redis.get(quota_monthly_key(scope.scope_id, q_month, ns))) == expected_base

            # Stale pending outbox event from epoch 1 was marked superseded -> worker does NOT corrupt counters
            await db.refresh(stale_ob)
            assert stale_ob.status == QuotaOutboxStatus.PUBLISHED.value
            assert stale_ob.last_error_type == "reconciled_by_snapshot"
            ob_stats = await process_pending_outbox_batch(db, redis, settings=settings, namespace=ns)
            assert ob_stats["claimed"] == 0
            assert int(await redis.get(quota_daily_key(scope.scope_id, q_day_str, ns))) == expected_base

            # Repeated rebuild is idempotent
            rep2 = await rebuild_redis_quotas_from_postgres(
                db, redis, settings=settings, actor_user_id=uid, namespace=ns, now=now
            )
            assert rep2.executed is True
            assert int(await redis.get(quota_daily_key(scope.scope_id, q_day_str, ns))) == expected_base

            # 3. Real end-to-end concurrent DB + Redis traffic running simultaneously WITH live rebuild!
            live_reqs = [f"live-{i}-{uuid.uuid4().hex[:6]}" for i in range(6)]

            async def _simulate_concurrent_traffic():
                from app.services.quota_engine import QuotaSettlementInput, settle_quota

                async def _one_request(idx: int, rid: str) -> None:
                    async with session_factory() as task_db:
                        await create_inference_request(
                            task_db,
                            request_id=rid,
                            caller=caller,
                            model="vk-campus-default",
                            reserved_input_tokens=est.estimated_input_tokens,
                            reserved_output_tokens=est.effective_max_output_tokens,
                        )
                        r_live = await reserve_quota(
                            redis,
                            request_id=rid,
                            scopes=[scope],
                            estimate=est,
                            settings=settings,
                            now=now,
                            namespace=ns,
                        )
                        assert r_live.allowed is True
                        await mark_request_reserved(task_db, request_id=rid, lease_seconds=300, now=now)
                        if idx < 2:
                            await mark_request_inference_running(task_db, request_id=rid, lease_seconds=300, now=now)
                            _, _, ob_live, _ = await settle_completed_request_transactionally(
                                task_db,
                                request_id=rid,
                                actual_input_tokens=20,
                                actual_output_tokens=40,
                                actual_reasoning_tokens=0,
                                reservation_epoch=r_live.epoch,
                                scopes=[scope],
                                quota_day=q_day_str,
                                quota_month=q_month,
                                now=now,
                            )
                            s_live = await settle_quota(
                                redis,
                                settlement=QuotaSettlementInput(
                                    request_id=rid,
                                    outcome="completed",
                                    actual_input_tokens=20,
                                    actual_output_tokens=40,
                                    actual_billed_total_tokens=60,
                                    expected_epoch=r_live.epoch,
                                ),
                                scopes=[scope],
                                now=now,
                                namespace=ns,
                            )
                            if s_live.success:
                                ob_live.status = QuotaOutboxStatus.PUBLISHED.value
                                ob_live.published_at = now
                                await task_db.commit()

                await asyncio.gather(*[_one_request(i, rid) for i, rid in enumerate(live_reqs)])

            concurrent_tasks = await asyncio.gather(
                rebuild_redis_quotas_from_postgres(db, redis, settings=settings, actor_user_id=uid, namespace=ns, now=now),
                _simulate_concurrent_traffic(),
            )
            rep3 = concurrent_tasks[0]
            assert rep3.executed is True
            # Settle any outbox rows whose epoch shifted mid-rebuild via final rebuild / worker verification
            await process_pending_outbox_batch(db, redis, settings=settings, namespace=ns, now=now)
            final_daily = int(await redis.get(quota_daily_key(scope.scope_id, q_day_str, ns)))
            expected_after_concurrent = expected_base + (2 * 60) + (4 * est.reserved_total_tokens)
            assert final_daily == expected_after_concurrent
    finally:
        await _cleanup_redis_ns(redis, ns)
        await close_redis()
        await engine.dispose()
        await _delete_test_user_rows(test_db_url, uid)
