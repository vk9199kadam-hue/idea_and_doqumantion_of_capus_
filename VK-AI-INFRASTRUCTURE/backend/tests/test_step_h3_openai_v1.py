"""Phase H3B tests: OpenAI-compatible /v1/* auth boundary, /v1/models, and /v1/chat/completions."""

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
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import persist_generated_api_key
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session, init_db
from app.main import app
from app.models.api_keys import ApiKeyTier
from app.models.auth import User
from app.models.model_registry import ModelProviderType, ModelRegistry, ModelScope, ModelSyncStatus
from app.models.quotas import QuotaPolicy, QuotaPolicyScopeType
from app.redis.client import close_redis, get_redis_client, init_redis
from app.schemas.gateway import GatewayChatRequest, GatewayChatResponse, GatewayUsage
from app.api import chat as chat_api
from app.services import llm_gateway
from app.services.quota_engine import quota_reservation_key
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase H3B OpenAI /v1 tests.")
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head_h3b() -> str:
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")
    return test_db_url


@pytest_asyncio.fixture
async def h3b_client(
    ensure_test_db_head_h3b: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    test_db_url = ensure_test_db_head_h3b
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


async def _seed_callers(client: AsyncClient, db: AsyncSession) -> dict[str, object]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)

    admin = User(
        email=f"h3b.admin.{uuid.uuid4().hex[:8]}@vk.edu",
        full_name="H3B Admin",
        role="admin",
        password_hash=pwd_svc.hash_password("CorrectHorse!123"),
        must_change_password=False,
        is_active=True,
    )
    student = User(
        email=f"h3b.student.{uuid.uuid4().hex[:8]}@vk.edu",
        full_name="H3B Student",
        role="student",
        password_hash=pwd_svc.hash_password("CorrectHorse!123"),
        must_change_password=False,
        is_active=True,
    )
    db.add_all([admin, student])
    await db.commit()
    await db.refresh(admin)
    await db.refresh(student)

    login_resp = await client.post(
        "/api/v1/auth/login",
        json={"email": student.email, "password": "CorrectHorse!123", "client_mode": "api"},
    )
    assert login_resp.status_code == 200
    student_jwt = login_resp.json()["access_token"]

    t1_record, t1_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER1,
        name="LibreChat Campus",
        service_name=f"librechat-{uuid.uuid4().hex[:8]}",
        owner_user_id=None,
        created_by_user_id=admin.id,
        allowed_models=["vk-campus-default", "vk-campus-fast"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        settings=settings,
    )
    t2_record, t2_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER2,
        name="Student Personal Key",
        service_name=None,
        owner_user_id=student.id,
        created_by_user_id=student.id,
        allowed_models=["vk-campus-default", "vk-campus-reasoning"],
        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
        settings=settings,
    )

    t1_scope = f"key:{t1_record.id}"
    t2_scope = f"key:{t2_record.id}"
    t1_policy_key = f"api_key:{t1_record.id}"
    t2_policy_key = f"api_key:{t2_record.id}"
    u_scope = f"user:{student.id}"
    client._tracked_scopes.update({t1_scope, t2_scope, u_scope})  # type: ignore[attr-defined]

    await db.execute(delete(QuotaPolicy).where(QuotaPolicy.scope_key.in_([t1_policy_key, t2_policy_key, u_scope])))
    db.add_all(
        [
            QuotaPolicy(
                scope_type=QuotaPolicyScopeType.API_KEY_OVERRIDE.value,
                scope_key=t1_policy_key,
                api_key_id=t1_record.id,
                rpm_limit=10,
                tpm_limit=10_000,
                daily_token_limit=50_000,
                monthly_token_limit=500_000,
                max_output_tokens=256,
                is_enabled=True,
            ),
            QuotaPolicy(
                scope_type=QuotaPolicyScopeType.API_KEY_OVERRIDE.value,
                scope_key=t2_policy_key,
                user_id=None,
                api_key_id=t2_record.id,
                rpm_limit=2,
                tpm_limit=10_000,
                daily_token_limit=50_000,
                monthly_token_limit=500_000,
                max_output_tokens=256,
                is_enabled=True,
            ),
            QuotaPolicy(
                scope_type=QuotaPolicyScopeType.USER_OVERRIDE.value,
                scope_key=u_scope,
                user_id=student.id,
                rpm_limit=10,
                tpm_limit=20_000,
                daily_token_limit=50_000,
                monthly_token_limit=500_000,
                max_output_tokens=256,
                is_enabled=True,
            ),
        ]
    )
    await db.commit()
    return {
        "admin": admin,
        "student": student,
        "student_jwt": student_jwt,
        "tier1_raw": t1_raw,
        "tier2_raw": t2_raw,
    }


@pytest.mark.asyncio
async def test_h3b_auth_isolation_surface(
    h3b_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """/v1/* accepts Bearer API keys and X-API-Key, rejects JWTs/conflicts/missing auth; /api/v1 still rejects Bearer API keys."""
    client, db = h3b_client
    seeded = await _seed_callers(client, db)
    tier1_raw = str(seeded["tier1_raw"])
    tier2_raw = str(seeded["tier2_raw"])
    student_jwt = str(seeded["student_jwt"])

    # Missing auth -> 401 OpenAI error format
    r_missing = await client.get("/v1/models")
    assert r_missing.status_code == 401
    assert r_missing.json()["error"]["type"] == "authentication_error"
    assert r_missing.headers.get("cache-control") == "no-store"

    # Bearer JWT on /v1/models -> rejected 401
    r_jwt = await client.get("/v1/models", headers={"Authorization": f"Bearer {student_jwt}"})
    assert r_jwt.status_code == 401
    assert r_jwt.json()["error"]["type"] == "authentication_error"

    # Simultaneous conflicting headers -> rejected 401
    r_conflict = await client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {tier1_raw}", "X-API-Key": tier1_raw},
    )
    assert r_conflict.status_code == 401
    assert r_conflict.json()["error"]["code"] == "conflicting_credentials"

    # Bearer Tier 1 API key -> accepted on /v1/models
    r_b_t1 = await client.get("/v1/models", headers={"Authorization": f"Bearer {tier1_raw}"})
    assert r_b_t1.status_code == 200
    assert r_b_t1.json()["object"] == "list"

    # Bearer Tier 2 API key -> accepted on /v1/models
    r_b_t2 = await client.get("/v1/models", headers={"Authorization": f"Bearer {tier2_raw}"})
    assert r_b_t2.status_code == 200

    # X-API-Key also works on /v1/models
    r_x_t1 = await client.get("/v1/models", headers={"X-API-Key": tier1_raw})
    assert r_x_t1.status_code == 200

    # Existing /api/v1/chat/completions STILL rejects Bearer API keys!
    r_portal_bearer_key = await client.post(
        "/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {tier1_raw}"},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_portal_bearer_key.status_code == 401


@pytest.mark.asyncio
async def test_h3b_models_filtering_and_no_secret_leakage(
    h3b_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """GET /v1/models honors active synced registry + key allowlist + student role and leaks no internal upstream details."""
    client, db = h3b_client
    seeded = await _seed_callers(client, db)
    admin = seeded["admin"]
    tier1_raw = str(seeded["tier1_raw"])
    tier2_raw = str(seeded["tier2_raw"])

    # Deactivate vk-campus-fast in ModelRegistry
    db.add(
        ModelRegistry(
            alias="vk-campus-fast",
            display_name="Fast",
            provider_type=ModelProviderType.MOCK_LLM.value,
            upstream_model_id="secret-upstream-fast-id",
            api_base="http://mock_llm:8000",
            secret_ref="LITELLM_INTERNAL_TEST_SECRET",
            context_length=8192,
            max_output_tokens=2048,
            supports_streaming=True,
            supports_reasoning=False,
            supports_tools=False,
            student_allowed=True,
            scope=ModelScope.CAMPUS.value,
            is_active=False,
            is_default=False,
            config_version=1,
            sync_status=ModelSyncStatus.SYNCED.value,
            created_by_user_id=admin.id,  # type: ignore[attr-defined]
            updated_by_user_id=admin.id,  # type: ignore[attr-defined]
        )
    )
    await db.commit()

    # Tier 1 key had ["vk-campus-default", "vk-campus-fast"]; vk-campus-fast deactivated -> only default returned
    r1 = await client.get("/v1/models", headers={"Authorization": f"Bearer {tier1_raw}"})
    assert r1.status_code == 200
    body1 = r1.json()
    ids1 = [item["id"] for item in body1["data"]]
    assert ids1 == ["vk-campus-default"]
    raw_dump = json.dumps(body1)
    assert "secret-upstream-fast-id" not in raw_dump
    assert "mock_llm" not in raw_dump
    assert "LITELLM_INTERNAL_TEST_SECRET" not in raw_dump

    # Student Tier 2 key had ["vk-campus-default", "vk-campus-reasoning"]; student blocked from reasoning -> only default returned
    r2 = await client.get("/v1/models", headers={"Authorization": f"Bearer {tier2_raw}"})
    assert r2.status_code == 200
    assert [item["id"] for item in r2.json()["data"]] == ["vk-campus-default"]


@pytest.mark.asyncio
async def test_h3b_chat_completions_sync_validation_rbac_and_429_headers(
    h3b_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /v1/chat/completions validates OpenAI schema, forbids unauthorized params/models, and enforces quota 429."""
    client, db = h3b_client
    seeded = await _seed_callers(client, db)
    tier2_raw = str(seeded["tier2_raw"])

    # Unsupported parameters rejected with HTTP 400 OpenAI invalid_request_error
    r_tools = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tier2_raw}"},
        json={
            "model": "vk-campus-default",
            "messages": [{"role": "user", "content": "Hello"}],
            "tools": [{"type": "function", "function": {"name": "exec"}}],
        },
    )
    assert r_tools.status_code == 400
    assert r_tools.json()["error"]["type"] == "invalid_request_error"

    r_multi_n = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tier2_raw}"},
        json={
            "model": "vk-campus-default",
            "messages": [{"role": "user", "content": "Hello"}],
            "n": 2,
        },
    )
    assert r_multi_n.status_code == 400
    assert r_multi_n.json()["error"]["type"] == "invalid_request_error"

    r_bad_stop = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tier2_raw}"},
        json={
            "model": "vk-campus-default",
            "messages": [{"role": "user", "content": "Hello"}],
            "stop": [""],
        },
    )
    assert r_bad_stop.status_code == 400
    assert r_bad_stop.json()["error"]["type"] == "invalid_request_error"

    # Model forbidden for student Tier 2 caller -> 403 OpenAI permission_error
    r_forbidden = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tier2_raw}"},
        json={
            "model": "vk-campus-reasoning",
            "messages": [{"role": "user", "content": "Hello"}],
        },
    )
    assert r_forbidden.status_code == 403
    assert r_forbidden.json()["error"]["type"] == "permission_error"

    async def _fake_invoke(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        return GatewayChatResponse(
            request_id=req.request_id or "req-fake",
            model=req.model,
            content="OpenAI v1 ok",
            usage=GatewayUsage(prompt_tokens=12, completion_tokens=8, reasoning_tokens=0, total_tokens=20),
        )

    monkeypatch.setattr(chat_api, "invoke_chat_completion", _fake_invoke)

    # First two calls within RPM=2 succeed with standard OpenAI format + no-store
    for idx in range(2):
        rid = f"req-oai-{idx}-{uuid.uuid4().hex[:8]}"
        client._tracked_rids.append(rid)  # type: ignore[attr-defined]
        ok = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {tier2_raw}", "X-Request-ID": rid},
            json={
                "model": "vk-campus-default",
                "messages": [{"role": "user", "content": "Hello"}],
                "temperature": 0.2,
                "top_p": 0.9,
                "stop": ["\n\n"],
                "presence_penalty": 0.0,
                "frequency_penalty": 0.0,
            },
        )
        assert ok.status_code == 200
        assert ok.headers["cache-control"] == "no-store"
        data = ok.json()
        assert data["object"] == "chat.completion"
        assert data["id"] == f"chatcmpl-{rid}"
        assert data["model"] == "vk-campus-default"
        assert data["choices"][0]["message"]["content"] == "OpenAI v1 ok"
        assert data["usage"]["total_tokens"] == 20

    # 3rd call hits RPM=2 -> HTTP 429 OpenAI error + X-RateLimit-* + Retry-After
    rid_over = f"req-oai-over-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.append(rid_over)  # type: ignore[attr-defined]
    r429 = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {tier2_raw}", "X-Request-ID": rid_over},
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Over limit"}]},
    )
    assert r429.status_code == 429
    assert r429.json()["error"]["type"] == "rate_limit_exceeded"
    assert r429.headers.get("retry-after") is not None
    assert r429.headers.get("x-ratelimit-limit-rpm") == "2"
    assert r429.headers.get("x-ratelimit-remaining-rpm") == "0"
