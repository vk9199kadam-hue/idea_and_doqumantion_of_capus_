"""Phase 6.5 integration tests for quota-enforced POST /api/v1/chat/completions."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
import os
import uuid
from alembic import command
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import persist_generated_api_key
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session, init_db
from app.main import app
from app.models.api_keys import ApiKeyTier
from app.models.auth import AuthAuditLog, User, UserRole
from app.models.quotas import (
    InferenceRequest,
    InferenceRequestState,
    QuotaOutboxEvent,
    QuotaOutboxStatus,
    QuotaPolicy,
    QuotaPolicyScopeType,
    UsageLedgerEvent,
    UsageLedgerOutcome,
    utc_quota_period,
)
from app.redis.client import close_redis, get_redis_client, init_redis
from app.schemas.gateway import GatewayChatRequest, GatewayChatResponse, GatewayUsage
from app.services import llm_gateway
from app.services.llm_gateway import GatewayError, invoke_chat_completion
from app.services.quota_engine import quota_daily_key, quota_monthly_key, quota_reservation_key
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 6.5 chat quota tests.")
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head_p65() -> str:
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")
    return test_db_url


@pytest_asyncio.fixture
async def chat_quota_client(
    ensure_test_db_head_p65: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Savepoint-isolated FastAPI client against vk_ai_test + real Redis with targeted cleanup."""
    test_db_url = ensure_test_db_head_p65
    get_settings.cache_clear()
    settings = get_settings()

    init_db(settings)
    init_redis(settings)
    llm_gateway.init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    created_request_ids: list[str] = []
    created_scope_ids: set[str] = set()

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
                # Attach tracking helpers onto client instance via attributes
                client._tracked_rids = created_request_ids  # type: ignore[attr-defined]
                client._tracked_scopes = created_scope_ids  # type: ignore[attr-defined]
                yield client, setup_db
        finally:
            app.dependency_overrides.clear()
            await setup_db.close()
            if outer_tx.is_active:
                await outer_tx.rollback()

            for rid in created_request_ids:
                await redis.delete(quota_reservation_key(rid))
            for sid in created_scope_ids:
                for pattern in (
                    f"quota:rpm:{sid}",
                    f"quota:tpm:{sid}",
                    f"quota:tpm_tokens:{sid}",
                    f"quota:tpm_sum:{sid}",
                    f"quota:daily:{sid}:*",
                    f"quota:monthly:{sid}:*",
                ):
                    keys = [k async for k in redis.scan_iter(match=pattern)]
                    if keys:
                        await redis.delete(*keys)

            await llm_gateway.close_gateway_client()
            await close_redis()
            await engine.dispose()
            get_settings.cache_clear()


async def _seed_and_login(
    client: AsyncClient,
    db: AsyncSession,
    *,
    role: str,
) -> tuple[User, dict[str, str]]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    email = f"p65.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"Phase65 {role.title()}",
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


async def _seed_scope_policy(
    db: AsyncSession,
    *,
    scope_type: QuotaPolicyScopeType,
    scope_id: str,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
    role_name: str | None = None,
    rpm_limit: int,
    tpm_limit: int,
    daily_token_limit: int,
    monthly_token_limit: int,
    max_output_tokens: int,
) -> None:
    await db.execute(delete(QuotaPolicy).where(QuotaPolicy.scope_key == scope_id))
    db.add(
        QuotaPolicy(
            scope_type=scope_type.value,
            scope_key=scope_id,
            user_id=user_id,
            api_key_id=api_key_id,
            role_name=role_name,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            daily_token_limit=daily_token_limit,
            monthly_token_limit=monthly_token_limit,
            max_output_tokens=max_output_tokens,
            is_enabled=True,
        )
    )
    await db.commit()


@pytest.mark.asyncio
async def test_chat_jwt_tier1_tier2_enforcement_clamping_headers_and_ledger(
    chat_quota_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = chat_quota_client
    settings = get_settings()
    admin, _ = await _seed_and_login(client, db, role="admin")
    student, student_jwt = await _seed_and_login(client, db, role="student")

    t1, t1_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER1,
        name="P65 Chatbot",
        description=None,
        service_name=f"svc-{uuid.uuid4().hex[:8]}",
        owner_user_id=None,
        allowed_models=["vk-campus-default"],
        expires_at=None,
        created_by_user_id=admin.id,
        settings=settings,
    )
    t2, t2_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER2,
        name="P65 Student CLI",
        description=None,
        service_name=None,
        owner_user_id=student.id,
        allowed_models=["vk-campus-default"],
        expires_at=None,
        created_by_user_id=student.id,
        settings=settings,
    )
    await db.commit()

    client._tracked_scopes.update({f"user:{student.id}", f"key:{t1.id}", f"key:{t2.id}"})  # type: ignore[attr-defined]

    # Set student user max_output_tokens=300 so max_tokens=2000 gets clamped down before LiteLLM.
    await _seed_scope_policy(
        db,
        scope_type=QuotaPolicyScopeType.USER_OVERRIDE,
        scope_id=f"user:{student.id}",
        user_id=student.id,
        rpm_limit=10,
        tpm_limit=10_000,
        daily_token_limit=20_000,
        monthly_token_limit=100_000,
        max_output_tokens=300,
    )

    observed_calls: list[GatewayChatRequest] = []

    async def _fake_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        observed_calls.append(req)
        return GatewayChatResponse(
            request_id=req.request_id or "missing",
            model=req.model,
            content="Mocked ok",
            usage=GatewayUsage(
                prompt_tokens=15,
                completion_tokens=45,
                reasoning_tokens=10,
                total_tokens=60,
            ),
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fake_gateway)

    # 1. Student JWT request with oversized max_tokens -> clamped to 300, telemetry headers returned
    rid_jwt = f"p65-jwt-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_jwt)  # type: ignore[attr-defined]
    jwt_headers = {**student_jwt, "X-Request-ID": rid_jwt}
    r_jwt = await client.post(
        "/api/v1/chat/completions",
        headers=jwt_headers,
        json={
            "model": "vk-campus-default",
            "messages": [{"role": "user", "content": "Hello quota"}],
            "max_tokens": 2000,
        },
    )
    assert r_jwt.status_code == 200
    assert r_jwt.headers["X-Request-ID"] == rid_jwt
    assert r_jwt.headers["X-RateLimit-Scope"] == f"user:{student.id}"
    assert r_jwt.headers["X-RateLimit-Limit-RPM"] == "10"
    assert r_jwt.headers["X-RateLimit-Remaining-RPM"] == "9"
    assert r_jwt.headers["X-Quota-Daily-Limit"] == "20000"
    assert r_jwt.headers["X-Quota-Daily-Remaining"] == str(20000 - 60)
    assert observed_calls[-1].max_tokens == 300

    # Verify PostgreSQL durable state (COMPLETED + UsageLedgerEvent=60 + Outbox=published)
    inf_row = (
        await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_jwt))
    ).scalar_one()
    assert inf_row.status == InferenceRequestState.COMPLETED.value
    assert inf_row.actual_total_tokens == 60
    led_row = (
        await db.execute(select(UsageLedgerEvent).where(UsageLedgerEvent.request_id == rid_jwt))
    ).scalar_one()
    assert led_row.outcome == UsageLedgerOutcome.COMPLETED.value
    assert led_row.total_tokens == 60
    ob_row = (
        await db.execute(select(QuotaOutboxEvent).where(QuotaOutboxEvent.request_id == rid_jwt))
    ).scalar_one()
    assert ob_row.status == QuotaOutboxStatus.PUBLISHED.value

    # 2. Tier 2 API key shares the same student user quota (RPM remaining drops to 8, daily drops by 60 more)
    rid_t2 = f"p65-t2-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_t2)  # type: ignore[attr-defined]
    r_t2 = await client.post(
        "/api/v1/chat/completions",
        headers={"X-API-Key": t2_raw, "X-Request-ID": rid_t2},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "From Tier 2"}], "max_tokens": 120},
    )
    assert r_t2.status_code == 200
    assert r_t2.headers["X-RateLimit-Remaining-RPM"] == "8"
    assert r_t2.headers["X-Quota-Daily-Remaining"] == str(20000 - 120)

    # 3. Tier 1 service API key enforces independent key:{t1.id} scope (service_name recorded, no user_id)
    rid_t1 = f"p65-t1-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_t1)  # type: ignore[attr-defined]
    r_t1 = await client.post(
        "/api/v1/chat/completions",
        headers={"X-API-Key": t1_raw, "X-Request-ID": rid_t1},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "From Tier 1"}], "max_tokens": 100},
    )
    assert r_t1.status_code == 200
    assert r_t1.headers["X-RateLimit-Scope"] == f"key:{t1.id}"
    inf_t1 = (
        await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_t1))
    ).scalar_one()
    assert inf_t1.user_id is None
    assert inf_t1.service_name == t1.service_name


@pytest.mark.asyncio
async def test_429_contracts_shared_budget_blocking_and_litellm_never_called(
    chat_quota_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = chat_quota_client
    settings = get_settings()
    student, student_jwt = await _seed_and_login(client, db, role="student")
    k1, k1_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER2,
        name="Key One",
        description=None,
        service_name=None,
        owner_user_id=student.id,
        allowed_models=["vk-campus-default"],
        expires_at=None,
        created_by_user_id=student.id,
        settings=settings,
    )
    k2, k2_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER2,
        name="Key Two",
        description=None,
        service_name=None,
        owner_user_id=student.id,
        allowed_models=["vk-campus-default"],
        expires_at=None,
        created_by_user_id=student.id,
        settings=settings,
    )
    await db.commit()
    client._tracked_scopes.update({f"user:{student.id}", f"key:{k1.id}", f"key:{k2.id}"})  # type: ignore[attr-defined]

    # Case A: RPM = 1 on user scope; Key One consumes RPM, Key Two gets 429 rate_limit_exceeded without hitting LiteLLM
    await _seed_scope_policy(
        db,
        scope_type=QuotaPolicyScopeType.USER_OVERRIDE,
        scope_id=f"user:{student.id}",
        user_id=student.id,
        rpm_limit=1,
        tpm_limit=10_000,
        daily_token_limit=50_000,
        monthly_token_limit=200_000,
        max_output_tokens=500,
    )
    gateway_calls = 0

    async def _fake_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        nonlocal gateway_calls
        gateway_calls += 1
        return GatewayChatResponse(
            request_id=req.request_id or "x",
            model=req.model,
            content="ok",
            usage=GatewayUsage(prompt_tokens=10, completion_tokens=20, reasoning_tokens=0, total_tokens=30),
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fake_gateway)

    rid1 = f"p65-rpm1-{uuid.uuid4().hex[:8]}"
    rid2 = f"p65-rpm2-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.extend([rid1, rid2])  # type: ignore[attr-defined]

    r1 = await client.post(
        "/api/v1/chat/completions",
        headers={"X-API-Key": k1_raw, "X-Request-ID": rid1},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "One"}], "max_tokens": 50},
    )
    assert r1.status_code == 200
    assert gateway_calls == 1

    r2 = await client.post(
        "/api/v1/chat/completions",
        headers={"X-API-Key": k2_raw, "X-Request-ID": rid2},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Two"}], "max_tokens": 50},
    )
    assert r2.status_code == 429
    assert gateway_calls == 1  # LiteLLM NOT called on 429!
    err = r2.json()["error"]
    assert err["type"] == "rate_limit_exceeded"
    assert err["scope"] == f"user:{student.id}"
    assert err["dimension"] == "rpm"
    assert err["limit"] == 1
    assert err["used"] == 1
    assert err["remaining"] == 0
    assert err["retry_after_seconds"] >= 1
    assert err["reset_at"]
    assert err["request_id"] == rid2
    assert "Retry-After" in r2.headers
    assert r2.headers["X-RateLimit-Scope"] == f"user:{student.id}"
    assert r2.headers["X-RateLimit-Limit-RPM"] == "1"

    # Case B: Daily token budget exceeded on Key Two / JWT after raising RPM limit
    await _seed_scope_policy(
        db,
        scope_type=QuotaPolicyScopeType.USER_OVERRIDE,
        scope_id=f"user:{student.id}",
        user_id=student.id,
        rpm_limit=50,
        tpm_limit=10_000,
        daily_token_limit=100,
        monthly_token_limit=200_000,
        max_output_tokens=500,
    )
    rid3 = f"p65-day-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid3)  # type: ignore[attr-defined]
    jwt_headers = {**student_jwt, "X-Request-ID": rid3}
    r3 = await client.post(
        "/api/v1/chat/completions",
        headers=jwt_headers,
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Too big for daily"}], "max_tokens": 90},
    )
    assert r3.status_code == 429
    assert gateway_calls == 1
    err3 = r3.json()["error"]
    assert err3["type"] == "token_limit_exceeded"
    assert err3["dimension"] == "daily_tokens"
    assert err3["limit"] == 100

    audit_rows = (
        await db.execute(
            select(AuthAuditLog).where(
                AuthAuditLog.request_id.in_([rid2, rid3]),
                AuthAuditLog.event_type == "quota_exceeded",
            )
        )
    ).scalars().all()
    assert len(audit_rows) == 2
    assert {row.request_id for row in audit_rows} == {rid2, rid3}


@pytest.mark.asyncio
async def test_upstream_failures_unknown_vs_refund_redis_503_duplicate_and_overage(
    chat_quota_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = chat_quota_client
    redis = get_redis_client()
    teacher, jwt_headers = await _seed_and_login(client, db, role="teacher")
    scope_id = f"user:{teacher.id}"
    client._tracked_scopes.add(scope_id)  # type: ignore[attr-defined]
    await _seed_scope_policy(
        db,
        scope_type=QuotaPolicyScopeType.USER_OVERRIDE,
        scope_id=scope_id,
        user_id=teacher.id,
        rpm_limit=20,
        tpm_limit=50_000,
        daily_token_limit=5_000,
        monthly_token_limit=50_000,
        max_output_tokens=1_000,
    )
    q_day, q_month = utc_quota_period(datetime.now(timezone.utc))
    daily_k = quota_daily_key(scope_id, q_day.isoformat())
    monthly_k = quota_monthly_key(scope_id, q_month)

    # 1. Upstream 503 ConnectError -> clean zero-token FAILED + FULL token refund
    async def _fail_503(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        raise GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="Connect failed",
            request_id=req.request_id or "x",
            ambiguous_upstream_outcome=False,
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fail_503)
    rid_503 = f"p65-503-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_503)  # type: ignore[attr-defined]
    resp_503 = await client.post(
        "/api/v1/chat/completions",
        headers={**jwt_headers, "X-Request-ID": rid_503},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 100},
    )
    assert resp_503.status_code == 503
    assert int(await redis.get(daily_k) or 0) == 0
    assert int(await redis.get(monthly_k) or 0) == 0
    inf_503 = (
        await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_503))
    ).scalar_one()
    assert inf_503.status == InferenceRequestState.FAILED.value

    # 2. Duplicate request_id -> 409 duplicate_request_id
    resp_dup = await client.post(
        "/api/v1/chat/completions",
        headers={**jwt_headers, "X-Request-ID": rid_503},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 100},
    )
    assert resp_dup.status_code == 409
    assert resp_dup.json()["error"]["type"] == "duplicate_request_id"

    # 3. Upstream 504 ReadTimeout -> UNKNOWN, reservation HELD (NO refund)
    async def _fail_504(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        raise GatewayError(
            status_code=504,
            error_type="gateway_timeout",
            message="Timed out",
            request_id=req.request_id or "x",
            ambiguous_upstream_outcome=True,
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fail_504)
    rid_504 = f"p65-504-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_504)  # type: ignore[attr-defined]
    resp_504 = await client.post(
        "/api/v1/chat/completions",
        headers={**jwt_headers, "X-Request-ID": rid_504},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Timeout test"}], "max_tokens": 100},
    )
    assert resp_504.status_code == 504
    inf_504 = (
        await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_504))
    ).scalar_one()
    assert inf_504.status == InferenceRequestState.UNKNOWN.value
    held_after_504 = int(await redis.get(daily_k) or 0)
    assert held_after_504 == inf_504.reserved_total_tokens

    # 4. Real invoke_chat_completion missing usage on 200 OK -> 502 + UNKNOWN (never silent 0!)
    async def _missing_usage_transport(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code=200,
            json={"model": "vk-campus-default", "choices": [{"message": {"content": "No usage here"}}]},
        )

    fake_http = httpx.AsyncClient(
        base_url="http://litellm.invalid:4000",
        transport=httpx.MockTransport(_missing_usage_transport),
    )
    monkeypatch.setattr(llm_gateway, "invoke_chat_completion", invoke_chat_completion)
    monkeypatch.setattr("app.api.chat.invoke_chat_completion", invoke_chat_completion)
    monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: fake_http)
    rid_no_usage = f"p65-nou-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_no_usage)  # type: ignore[attr-defined]
    try:
        resp_no_usage = await client.post(
            "/api/v1/chat/completions",
            headers={**jwt_headers, "X-Request-ID": rid_no_usage},
            json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Missing usage"}], "max_tokens": 100},
        )
    finally:
        await fake_http.aclose()

    assert resp_no_usage.status_code == 502
    inf_nou = (
        await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_no_usage))
    ).scalar_one()
    assert inf_nou.status == InferenceRequestState.UNKNOWN.value
    held_after_nou = int(await redis.get(daily_k) or 0)
    assert held_after_nou == held_after_504 + inf_nou.reserved_total_tokens

    # 5. Actual usage > reserved settlement charges full actual billed tokens accurately
    async def _overage_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        return GatewayChatResponse(
            request_id=req.request_id or "x",
            model=req.model,
            content="Large response",
            usage=GatewayUsage(prompt_tokens=150, completion_tokens=250, reasoning_tokens=0, total_tokens=400),
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _overage_gateway)
    rid_over = f"p65-over-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_over)  # type: ignore[attr-defined]
    resp_over = await client.post(
        "/api/v1/chat/completions",
        headers={**jwt_headers, "X-Request-ID": rid_over},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 50},
    )
    assert resp_over.status_code == 200
    assert int(await redis.get(daily_k) or 0) == held_after_nou + 400

    # 6. Redis unavailable -> fail-closed 503 quota_backend_unavailable, LiteLLM never called
    monkeypatch.setattr("app.api.chat.get_redis_client", lambda: None)
    rid_down = f"p65-down-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_down)  # type: ignore[attr-defined]
    resp_down = await client.post(
        "/api/v1/chat/completions",
        headers={**jwt_headers, "X-Request-ID": rid_down},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Redis down"}], "max_tokens": 50},
    )
    assert resp_down.status_code == 503
    assert resp_down.json()["error"]["type"] == "quota_backend_unavailable"
    inf_down = (
        await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid_down))
    ).scalar_one()
    assert inf_down.status == InferenceRequestState.REJECTED_QUOTA.value


@pytest.mark.asyncio
async def test_live_mock_llm_end_to_end_with_quota_accounting(
    chat_quota_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify full stack POST /api/v1/chat/completions -> LiteLLM -> mock_llm compatibility."""
    client, db = chat_quota_client
    student, student_jwt = await _seed_and_login(client, db, role="student")
    client._tracked_scopes.add(f"user:{student.id}")  # type: ignore[attr-defined]
    rid_live = f"p65-live-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_live)  # type: ignore[attr-defined]

    jwt_headers = {**student_jwt, "X-Request-ID": rid_live}
    resp = await client.post(
        "/api/v1/chat/completions",
        headers=jwt_headers,
        json={
            "model": "vk-campus-default",
            "messages": [{"role": "user", "content": "Hello live mock"}],
            "max_tokens": 64,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["request_id"] == rid_live
    assert body["usage"]["prompt_tokens"] > 0
    assert body["usage"]["completion_tokens"] > 0
    assert "X-RateLimit-Remaining-RPM" in resp.headers
    assert "X-Quota-Daily-Remaining" in resp.headers
