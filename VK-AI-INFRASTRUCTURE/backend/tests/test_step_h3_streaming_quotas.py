"""Phase H3A tests: Step 6 fixes, SSE streaming, heartbeat, and all 6 failure scenarios."""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
import json
import os
import uuid
from alembic import command
import httpx
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import chat as chat_api
from app.auth.api_keys import persist_generated_api_key
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session, init_db
from app.main import app
from app.models.api_keys import ApiKeyTier
from app.models.auth import User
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
from app.services import llm_gateway
from app.services.quota_engine import (
    QuotaDecisionStatus,
    QuotaSettlementInput,
    extend_quota_lease,
    quota_daily_key,
    quota_monthly_key,
    quota_reservation_key,
    reserve_quota,
    settle_quota,
)
from app.services.quota_policy import EffectiveQuotaScopePolicy
from app.services.quota_recovery import (
    create_inference_request,
    extend_reservation_lease,
    mark_request_inference_running,
    mark_request_reserved,
    mark_request_unknown_transactionally,
    settle_completed_request_transactionally,
    settle_zero_token_failure_transactionally,
    sweep_stale_inference_requests,
)
from app.services.token_estimator import TokenEstimate
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase H3A streaming tests.")
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head_h3a() -> str:
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")
    return test_db_url


@pytest_asyncio.fixture
async def h3a_client(
    ensure_test_db_head_h3a: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    test_db_url = ensure_test_db_head_h3a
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


async def _seed_tier1_and_policy(
    client: AsyncClient,
    db: AsyncSession,
    *,
    rpm_limit: int = 20,
    tpm_limit: int = 20_000,
    daily_limit: int = 50_000,
    monthly_limit: int = 500_000,
    max_output_tokens: int = 256,
) -> tuple[str, str]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    admin = User(
        email=f"h3a.admin.{uuid.uuid4().hex[:8]}@vk.edu",
        full_name="H3A Admin",
        role="admin",
        password_hash=pwd_svc.hash_password("CorrectHorse!123"),
        must_change_password=False,
        is_active=True,
    )
    db.add(admin)
    await db.commit()
    await db.refresh(admin)

    key_record, raw_key = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER1,
        name="H3A Stream Service",
        service_name=f"svc-{uuid.uuid4().hex[:8]}",
        owner_user_id=None,
        created_by_user_id=admin.id,
        allowed_models=["vk-campus-default"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        settings=settings,
    )
    scope_id = f"key:{key_record.id}"
    policy_key = f"api_key:{key_record.id}"
    client._tracked_scopes.add(scope_id)  # type: ignore[attr-defined]
    await db.execute(delete(QuotaPolicy).where(QuotaPolicy.scope_key == policy_key))
    db.add(
        QuotaPolicy(
            scope_type=QuotaPolicyScopeType.API_KEY_OVERRIDE.value,
            scope_key=policy_key,
            api_key_id=key_record.id,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            daily_token_limit=daily_limit,
            monthly_token_limit=monthly_limit,
            max_output_tokens=max_output_tokens,
            is_enabled=True,
        )
    )
    await db.commit()
    return raw_key, scope_id


class _ChunkedAsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes | Exception], delay_seconds: float = 0.0) -> None:
        self._chunks = chunks
        self._delay = delay_seconds
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for item in self._chunks:
            if self._delay > 0:
                await asyncio.sleep(self._delay)
            if isinstance(item, Exception):
                raise item
            yield item

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_step6_defects_fixed_unknown_settlement_extend_lease_and_idempotency(
    h3a_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify the 3 Step 6 fixes: lease heartbeat extension, UNKNOWN recovery settlement, and outbox lookup."""
    client, db = h3a_client
    settings = get_settings()
    redis = get_redis_client()
    raw_key, scope_id = await _seed_tier1_and_policy(client, db)
    assert raw_key

    scope = EffectiveQuotaScopePolicy(
        scope_id=scope_id,
        scope_kind="service",
        policy_source="explicit",
        rpm_limit=20,
        tpm_limit=20_000,
        daily_token_limit=50_000,
        monthly_token_limit=500_000,
        max_output_tokens=256,
    )
    rid = f"req-fix-{uuid.uuid4().hex[:12]}"
    client._tracked_rids.append(rid)  # type: ignore[attr-defined]
    now = datetime.now(timezone.utc)

    from app.auth.gateway_auth import GatewayCallerContext
    from app.models.api_keys import ApiKey
    from sqlalchemy import select as sa_select

    key_row = (await db.execute(sa_select(ApiKey).limit(1))).scalar_one()
    await create_inference_request(
        db,
        request_id=rid,
        caller=GatewayCallerContext(
            auth_method="api_key_tier1",
            caller_kind="service",
            user=None,
            api_key=key_row,
            actor_user_id=None,
            target_user_id=None,
            service_name="svc-test",
            allowed_models=["vk-campus-default"],
        ),
        model="vk-campus-default",
        reserved_input_tokens=40,
        reserved_output_tokens=200,
    )
    res = await reserve_quota(
        redis,
        request_id=rid,
        scopes=[scope],
        estimate=TokenEstimate(
            model="vk-campus-default",
            estimated_input_tokens=40,
            effective_max_output_tokens=200,
            reserved_total_tokens=240,
            estimation_method="test",
            estimator_version="v1",
            used_fallback=True,
            tokenizer_family="test",
        ),
        settings=settings,
        now=now,
    )
    assert res.allowed

    await mark_request_reserved(db, request_id=rid, lease_seconds=30, now=now)
    await mark_request_inference_running(db, request_id=rid, lease_seconds=30, now=now)

    # 1. Lease heartbeat extension succeeds while running/RESERVED
    later = now + timedelta(seconds=20)
    extended = await extend_reservation_lease(
        db,
        redis,
        request_id=rid,
        lease_seconds=60,
        expected_epoch=res.epoch,
        now=later,
    )
    assert extended is True
    row = (await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid))).scalar_one()
    assert row.lease_expires_at >= later + timedelta(seconds=59)

    # 2. Simulate sweeper marking request UNKNOWN; reserve remains intact in Redis
    await mark_request_unknown_transactionally(db, request_id=rid, error_type="worker_lease_expired", now=later)
    unk = await settle_quota(
        redis,
        settlement=QuotaSettlementInput(request_id=rid, outcome="unknown", expected_epoch=res.epoch),
        scopes=[scope],
        quota_day=res.quota_day,
        quota_month=res.quota_month,
        now=later,
    )
    assert unk.success and unk.status == QuotaDecisionStatus.MARKED_UNKNOWN
    # Lease extension is rejected once request transitioned to UNKNOWN
    assert await extend_quota_lease(redis, request_id=rid, lease_seconds=60, expected_epoch=res.epoch) is False

    # Strict settlement without allow_expired_recovery must fail STATE_CONFLICT on UNKNOWN
    strict_res = await settle_quota(
        redis,
        settlement=QuotaSettlementInput(
            request_id=rid,
            outcome="completed",
            actual_input_tokens=30,
            actual_output_tokens=20,
            actual_billed_total_tokens=50,
            expected_epoch=res.epoch,
            allow_expired_recovery=False,
        ),
        scopes=[scope],
        quota_day=res.quota_day,
        quota_month=res.quota_month,
        now=later,
    )
    assert not strict_res.success
    assert strict_res.conflict_reason == "STATE_CONFLICT"
    assert strict_res.settled_outcome == "UNKNOWN"

    # Authoritative settlement sets allow_expired_recovery=True cleanly and reconciles UNKNOWN -> RECONCILED
    row, ledger, outbox, replay = await settle_completed_request_transactionally(
        db,
        request_id=rid,
        actual_input_tokens=30,
        actual_output_tokens=20,
        actual_reasoning_tokens=0,
        reservation_epoch=res.epoch,
        scopes=[scope],
        quota_day=res.quota_day,
        quota_month=res.quota_month,
        now=later,
    )
    assert not replay
    assert outbox.payload["allow_expired_recovery"] is True
    rec = await settle_quota(
        redis,
        settlement=QuotaSettlementInput(
            request_id=rid,
            outcome="completed",
            actual_input_tokens=30,
            actual_output_tokens=20,
            actual_billed_total_tokens=50,
            expected_epoch=res.epoch,
            allow_expired_recovery=True,
        ),
        scopes=[scope],
        quota_day=res.quota_day,
        quota_month=res.quota_month,
        now=later,
    )
    assert rec.success and rec.status == QuotaDecisionStatus.RECONCILED
    daily_val = int(await redis.get(quota_daily_key(scope_id, res.quota_day)) or "0")
    assert daily_val == 50

    # 3. Conflicting zero-token settlement lookup never crashes with .scalar_one() NoResultFound
    row2, ledger2, outbox2, replay2 = await settle_zero_token_failure_transactionally(
        db,
        request_id=rid,
        error_type="late_error",
        reservation_epoch=res.epoch,
        scopes=[scope],
        quota_day=res.quota_day,
        quota_month=res.quota_month,
        now=later,
    )
    assert replay2 is True
    assert ledger2.id == ledger.id
    assert outbox2.id == outbox.id


@pytest.mark.asyncio
async def test_h3a_streaming_scenario1_normal_completion_and_settlement(
    h3a_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 1: Normal SSE completion forwards chunks + usage and settles exact tokens."""
    client, db = h3a_client
    redis = get_redis_client()
    raw_key, scope_id = await _seed_tier1_and_policy(client, db, max_output_tokens=100)

    sse_bytes = [
        b'data: {"id":"c1","object":"chat.completion.chunk","model":"internal-ollama-id","choices":[{"index":0,"delta":{"role":"assistant","content":"Hello "},"finish_reason":null}]}\n\n',
        b'data: {"id":"c1","object":"chat.completion.chunk","model":"internal-ollama-id","choices":[{"index":0,"delta":{"content":"campus!"},"finish_reason":"stop"}],"usage":{"prompt_tokens":25,"completion_tokens":15,"total_tokens":40,"completion_tokens_details":{"reasoning_tokens":5}}}\n\n',
        b"data: [DONE]\n\n",
    ]
    observed_payloads: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        observed_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, stream=_ChunkedAsyncStream(sse_bytes), headers={"content-type": "text/event-stream"})

    mock_client = httpx.AsyncClient(base_url="http://mock-litellm", transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: mock_client)

    rid = f"req-s1-{uuid.uuid4().hex[:10]}"
    client._tracked_rids.append(rid)  # type: ignore[attr-defined]
    async with client.stream(
        "POST",
        "/api/v1/chat/completions",
        headers={"X-API-Key": raw_key, "X-Request-ID": rid},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        assert "no-cache" in resp.headers["cache-control"]
        assert "no-store" in resp.headers["cache-control"]
        assert resp.headers["x-accel-buffering"] == "no"
        body_text = (await resp.aread()).decode("utf-8")

    await mock_client.aclose()
    assert observed_payloads[0]["stream"] is True
    assert observed_payloads[0]["stream_options"] == {"include_usage": True}
    assert "internal-ollama-id" not in body_text
    assert '"model":"vk-campus-default"' in body_text
    assert "data: [DONE]" in body_text

    row = (await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid))).scalar_one()
    assert row.status == InferenceRequestState.COMPLETED.value
    assert row.actual_total_tokens == 40  # reasoning_tokens=5 not double counted!
    q_day = utc_quota_period(datetime.now(timezone.utc))[0].isoformat()
    assert int(await redis.get(quota_daily_key(scope_id, q_day)) or "0") == 40


@pytest.mark.asyncio
async def test_h3a_streaming_scenario2_pre_inference_failure_refunds_zero_tokens(
    h3a_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 2: Pre-inference upstream ConnectError refunds 100% of reserved tokens."""
    client, db = h3a_client
    redis = get_redis_client()
    raw_key, scope_id = await _seed_tier1_and_policy(client, db, max_output_tokens=100)

    def _fail_connect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("upstream down", request=request)

    mock_client = httpx.AsyncClient(base_url="http://mock-litellm", transport=httpx.MockTransport(_fail_connect))
    monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: mock_client)

    rid = f"req-s2-{uuid.uuid4().hex[:10]}"
    client._tracked_rids.append(rid)  # type: ignore[attr-defined]
    resp = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}", "X-Request-ID": rid},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi"}], "stream": True},
    )
    await mock_client.aclose()
    assert resp.status_code == 503
    row = (await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid))).scalar_one()
    assert row.status == InferenceRequestState.FAILED.value
    assert row.actual_total_tokens == 0
    q_day = utc_quota_period(datetime.now(timezone.utc))[0].isoformat()
    assert int(await redis.get(quota_daily_key(scope_id, q_day)) or "0") == 0


@pytest.mark.asyncio
async def test_h3a_streaming_scenario3_midstream_disconnect_marks_unknown_retains_reserve(
    h3a_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 3: Mid-stream client disconnect closes upstream and retains full conservative reserve as UNKNOWN."""
    client, db = h3a_client
    redis = get_redis_client()
    raw_key, scope_id = await _seed_tier1_and_policy(client, db, max_output_tokens=100)

    chunk2_gate = asyncio.Event()

    class _GatedDisconnectStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"id":"c3","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"First chunk"},"finish_reason":null}]}\n\n'
            await chunk2_gate.wait()
            yield b'data: {"id":"c3","object":"chat.completion.chunk","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}\n\n'
            yield b"data: [DONE]\n\n"

        async def aclose(self) -> None:
            self.closed = True
            chunk2_gate.set()

    stream_obj = _GatedDisconnectStream()

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream_obj, headers={"content-type": "text/event-stream"})

    mock_client = httpx.AsyncClient(base_url="http://mock-litellm", transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: mock_client)

    rid = f"req-s3-{uuid.uuid4().hex[:10]}"
    client._tracked_rids.append(rid)  # type: ignore[attr-defined]
    req_body = json.dumps(
        {"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hello"}], "stream": True}
    ).encode("utf-8")

    recv_queue: asyncio.Queue[dict] = asyncio.Queue()
    await recv_queue.put({"type": "http.request", "body": req_body, "more_body": False})
    got_first_chunk = asyncio.Event()
    sent_bodies: list[bytes] = []

    async def _asgi_receive() -> dict:
        return await recv_queue.get()

    async def _asgi_send(message: dict) -> None:
        if message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                sent_bodies.append(body)
            if b"First chunk" in body and not got_first_chunk.is_set():
                got_first_chunk.set()
                await recv_queue.put({"type": "http.disconnect"})

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "headers": [
            (b"host", b"localhost:3001"),
            (b"authorization", f"Bearer {raw_key}".encode("utf-8")),
            (b"x-request-id", rid.encode("utf-8")),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(req_body)).encode("utf-8")),
        ],
        "client": ("127.0.0.1", 51234),
        "server": ("localhost", 3001),
    }

    await app(scope, _asgi_receive, _asgi_send)
    await asyncio.sleep(0.08)
    await mock_client.aclose()

    assert got_first_chunk.is_set()
    assert stream_obj.closed is True
    assert not any(b"[DONE]" in b for b in sent_bodies)
    row = (await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid))).scalar_one()
    assert row.status == InferenceRequestState.UNKNOWN.value
    assert int(row.reserved_total_tokens) > 0
    q_day = utc_quota_period(datetime.now(timezone.utc))[0].isoformat()
    assert int(await redis.get(quota_daily_key(scope_id, q_day)) or "0") == int(row.reserved_total_tokens)


@pytest.mark.asyncio
async def test_h3a_streaming_scenario4_timeout_or_truncation_retains_unknown(
    h3a_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 4: Upstream mid-stream ReadTimeout preserves UNKNOWN and conservative reservation."""
    client, db = h3a_client
    redis = get_redis_client()
    raw_key, scope_id = await _seed_tier1_and_policy(client, db, max_output_tokens=100)

    def _handler(request: httpx.Request) -> httpx.Response:
        stream_obj = _ChunkedAsyncStream(
            [
                b'data: {"id":"c4","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Partial"},"finish_reason":null}]}\n\n',
                httpx.ReadTimeout("stream stalled", request=request),
            ]
        )
        return httpx.Response(200, stream=stream_obj, headers={"content-type": "text/event-stream"})

    mock_client = httpx.AsyncClient(base_url="http://mock-litellm", transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: mock_client)

    rid = f"req-s4-{uuid.uuid4().hex[:10]}"
    client._tracked_rids.append(rid)  # type: ignore[attr-defined]
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}", "X-Request-ID": rid},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hello"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        text = (await resp.aread()).decode("utf-8")

    await mock_client.aclose()
    assert "gateway_timeout" in text
    row = (await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid))).scalar_one()
    assert row.status == InferenceRequestState.UNKNOWN.value
    q_day = utc_quota_period(datetime.now(timezone.utc))[0].isoformat()
    assert int(await redis.get(quota_daily_key(scope_id, q_day)) or "0") == int(row.reserved_total_tokens)


@pytest.mark.asyncio
async def test_h3a_streaming_scenario5_missing_final_usage_never_invents_tokens(
    h3a_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 5: Stream finishing [DONE] with missing usage transitions to UNKNOWN and never invents tokens."""
    client, db = h3a_client
    redis = get_redis_client()
    raw_key, scope_id = await _seed_tier1_and_policy(client, db, max_output_tokens=100)

    def _handler(_request: httpx.Request) -> httpx.Response:
        stream_obj = _ChunkedAsyncStream(
            [
                b'data: {"id":"c5","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Answer"},"finish_reason":"stop"}]}\n\n',
                b"data: [DONE]\n\n",
            ]
        )
        return httpx.Response(200, stream=stream_obj, headers={"content-type": "text/event-stream"})

    mock_client = httpx.AsyncClient(base_url="http://mock-litellm", transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: mock_client)

    rid = f"req-s5-{uuid.uuid4().hex[:10]}"
    client._tracked_rids.append(rid)  # type: ignore[attr-defined]
    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}", "X-Request-ID": rid},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hello"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        text = (await resp.aread()).decode("utf-8")

    await mock_client.aclose()
    assert "missing_stream_usage" in text
    row = (await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid))).scalar_one()
    assert row.status == InferenceRequestState.UNKNOWN.value
    assert (await db.execute(select(UsageLedgerEvent).where(UsageLedgerEvent.request_id == rid))).scalar_one_or_none() is None
    q_day = utc_quota_period(datetime.now(timezone.utc))[0].isoformat()
    assert int(await redis.get(quota_daily_key(scope_id, q_day)) or "0") == int(row.reserved_total_tokens)


@pytest.mark.asyncio
async def test_h3a_streaming_scenario6_long_stream_kept_alive_by_heartbeat(
    h3a_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 6: Active heartbeat renews lease during long stream so sweeper does not mark UNKNOWN."""
    client, db = h3a_client
    redis = get_redis_client()
    settings = get_settings()
    raw_key, scope_id = await _seed_tier1_and_policy(client, db, max_output_tokens=100)

    monkeypatch.setattr(chat_api, "_resolve_heartbeat_interval_seconds", lambda _s: 0.05)

    rid = f"req-s6-{uuid.uuid4().hex[:10]}"
    client._tracked_rids.append(rid)  # type: ignore[attr-defined]

    def _handler(_request: httpx.Request) -> httpx.Response:
        stream_obj = _ChunkedAsyncStream(
            [
                b'data: {"id":"c6","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Chunk 1"},"finish_reason":null}]}\n\n',
                b'data: {"id":"c6","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Chunk 2"},"finish_reason":null}]}\n\n',
                b'data: {"id":"c6","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"Chunk 3"},"finish_reason":"stop"}],"usage":{"prompt_tokens":20,"completion_tokens":10,"total_tokens":30}}\n\n',
                b"data: [DONE]\n\n",
            ],
            delay_seconds=0.12,
        )
        return httpx.Response(200, stream=stream_obj, headers={"content-type": "text/event-stream"})

    mock_client = httpx.AsyncClient(base_url="http://mock-litellm", transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(llm_gateway, "get_gateway_client", lambda: mock_client)

    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}", "X-Request-ID": rid},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Long stream"}], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        text = (await resp.aread()).decode("utf-8")

    await mock_client.aclose()
    assert "data: [DONE]" in text
    row = (await db.execute(select(InferenceRequest).where(InferenceRequest.request_id == rid))).scalar_one()
    assert row.status == InferenceRequestState.COMPLETED.value
    assert row.actual_total_tokens == 30
    assert row.inference_started_at is not None and row.lease_expires_at is not None
    initial_lease = row.inference_started_at + timedelta(seconds=settings.quota_reservation_lease_seconds)
    assert row.lease_expires_at > initial_lease
    q_day = utc_quota_period(datetime.now(timezone.utc))[0].isoformat()
    assert int(await redis.get(quota_daily_key(scope_id, q_day)) or "0") == 30
