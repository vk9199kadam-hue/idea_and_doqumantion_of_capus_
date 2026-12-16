"""Phase H2 tests for dynamic model_registry DB constraints, audit immutability, RBAC, and runtime gateway integration."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
import os
import uuid

from alembic import command
from httpx import ASGITransport, AsyncClient, MockTransport, Response
import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import close_db, get_db_session, init_db
from app.main import app
from app.models.auth import User
from app.models.model_registry import (
    ModelAuditAction,
    ModelHealthStatus,
    ModelProviderType,
    ModelRegistry,
    ModelRegistryAuditLog,
    ModelScope,
    ModelSyncStatus,
)
from app.redis.client import close_redis, get_redis_client, init_redis
from app.schemas.model_registry import ModelRegistryCreateRequest
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from app.services.model_registry import (
    activate_registered_model,
    deactivate_registered_model,
    register_model,
    run_model_health_check,
    set_default_registered_model,
)
from app.services.quota_policy import resolve_caller_quota_scopes
from app.services.quota_recovery import (
    create_inference_request,
    mark_request_inference_running,
    mark_request_reserved,
    settle_completed_request_transactionally,
)
from app.models.quotas import utc_quota_period
from app.auth.gateway_auth import GatewayCallerContext
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase H2 DB tests on vk_ai_test.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url, "TEST_DATABASE_URL must be isolated from runtime DATABASE_URL."
    return url


@pytest.fixture(scope="module")
def ensure_h2_db_head() -> str:
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")
    return test_db_url


@pytest_asyncio.fixture
async def h2_client(
    ensure_h2_db_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    test_db_url = ensure_h2_db_head
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOWED_CIDRS", "10.240.0.0/16")
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOWED_PORTS", "443,8443")
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOW_HTTP", "false")
    get_settings.cache_clear()
    settings = get_settings()

    init_db(settings)
    init_redis(settings)
    init_gateway_client(settings)
    redis = get_redis_client()
    for pattern in ("auth:rl:*", "quota:*"):
        for key in [k async for k in redis.scan_iter(pattern)]:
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
            async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                yield client, setup_db
        finally:
            app.dependency_overrides.clear()
            await setup_db.close()
            await outer_tx.rollback()
            await close_gateway_client()
            await close_redis()
            await close_db()
            get_settings.cache_clear()
    await engine.dispose()


async def _seed_user(db: AsyncSession, *, email: str, role: str) -> User:
    settings = get_settings()
    pwd_hash = password_service_from_settings(settings).hash_password("ValidPass#2026")
    user = User(
        id=uuid.uuid4(),
        email=email,
        campus_id=f"CID-{uuid.uuid4().hex[:8]}",
        full_name=f"{role.title()} Test User",
        department="CS",
        role=role,
        password_hash=pwd_hash,
        is_active=True,
        is_locked=False,
        must_change_password=False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


async def _login_bearer(client: AsyncClient, email: str) -> str:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "ValidPass#2026"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


@pytest.mark.asyncio
async def test_h2_admin_endpoints_rbac_secret_ref_and_audit_immutability(
    h2_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, db = h2_client
    admin = await _seed_user(db, email="h2-admin@vk.edu", role="admin")
    student = await _seed_user(db, email="h2-student@vk.edu", role="student")

    admin_token = await _login_bearer(client, admin.email)
    student_token = await _login_bearer(client, student.email)

    # Unauthenticated & non-admin callers are rejected
    assert (await client.get("/api/v1/admin/models")).status_code == 401
    assert (
        await client.get(
            "/api/v1/admin/models",
            headers={"Authorization": f"Bearer {student_token}"},
        )
    ).status_code == 403
    # X-API-Key header on admin model endpoint must be rejected even with admin JWT
    assert (
        await client.get(
            "/api/v1/admin/models",
            headers={"Authorization": f"Bearer {admin_token}", "X-API-Key": "vk-campus-deadbeefcafe.secret"},
        )
    ).status_code == 401

    # Raw secret strings in secret_ref are strictly rejected (422)
    bad_secret_resp = await client.post(
        "/api/v1/admin/models",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "alias": "vk-campus-bad-secret",
            "display_name": "Bad Secret Ref",
            "provider_type": "external_vllm",
            "upstream_model_id": "Qwen/Qwen4-35B-A3B",
            "api_base": "https://10.240.1.10:8443/v1",
            "secret_ref": "sk-live-do-not-accept-raw",
            "context_length": 4096,
            "max_output_tokens": 1024,
            "scope": "campus",
        },
    )
    assert bad_secret_resp.status_code == 422

    # Valid registration succeeds, starts inactive + pending, never stores raw secret
    create_resp = await client.post(
        "/api/v1/admin/models",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "alias": "vk-campus-qwen-ext",
            "display_name": "Qwen 4 External Server",
            "provider_type": "external_vllm",
            "upstream_model_id": "Qwen/Qwen4-35B-A3B",
            "api_base": "https://10.240.1.10:8443/v1",
            "secret_ref": "VLLM_API_KEY",
            "context_length": 8192,
            "max_output_tokens": 2048,
            "student_allowed": True,
            "scope": "campus",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    assert created["alias"] == "vk-campus-qwen-ext"
    assert created["is_active"] is False
    assert created["is_default"] is False
    assert created["sync_status"] == "pending"
    assert created["secret_ref"] == "VLLM_API_KEY"
    assert created["has_secret_ref"] is True
    model_id = uuid.UUID(created["id"])

    # Duplicate alias returns 409
    dup_resp = await client.post(
        "/api/v1/admin/models",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "alias": "vk-campus-qwen-ext",
            "display_name": "Duplicate",
            "provider_type": "mock_llm",
            "upstream_model_id": "vk-campus-default",
            "api_base": "http://mock_llm:8001/v1",
            "context_length": 4096,
            "max_output_tokens": 1024,
            "scope": "campus",
        },
    )
    assert dup_resp.status_code == 409

    # Audit trail exists and database trigger enforces immutability
    audit_resp = await client.get(
        f"/api/v1/admin/models/{model_id}/audit",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert audit_resp.status_code == 200
    assert audit_resp.json()["total"] == 1
    assert audit_resp.json()["items"][0]["action"] == ModelAuditAction.REGISTERED.value

    await db.execute(text("SAVEPOINT audit_immutability_test"))
    with pytest.raises(Exception):
        await db.execute(
            text("UPDATE model_registry_audit_logs SET action = 'hacked' WHERE model_id = :mid"),
            {"mid": str(model_id)},
        )
    await db.execute(text("ROLLBACK TO SAVEPOINT audit_immutability_test"))

    await db.execute(text("SAVEPOINT audit_delete_test"))
    with pytest.raises(Exception):
        await db.execute(
            text("DELETE FROM model_registry_audit_logs WHERE model_id = :mid"),
            {"mid": str(model_id)},
        )
    await db.execute(text("ROLLBACK TO SAVEPOINT audit_delete_test"))

    # Verify vk_monitoring_user has ZERO privileges on H2 tables
    mon_pw = os.environ.get("POSTGRES_EXPORTER_PASSWORD", "").strip()
    if mon_pw:
        from urllib.parse import quote_plus, urlparse, urlunparse
        from sqlalchemy.exc import ProgrammingError

        parsed = urlparse(_get_test_db_url())
        mon_user = os.environ.get("POSTGRES_EXPORTER_USER", "vk_monitoring_user").strip() or "vk_monitoring_user"
        host_part = f"{parsed.hostname or 'postgres'}:{parsed.port}" if parsed.port else (parsed.hostname or "postgres")
        mon_url = urlunparse(parsed._replace(netloc=f"{quote_plus(mon_user)}:{quote_plus(mon_pw)}@{host_part}"))
        mon_engine = create_async_engine(mon_url)
        try:
            async with mon_engine.connect() as mconn:
                for tbl in ("model_registry", "model_registry_audit_logs"):
                    with pytest.raises(ProgrammingError) as exc_info:
                        await mconn.execute(text(f"SELECT COUNT(*) FROM public.{tbl}"))
                    assert getattr(exc_info.value.orig, "sqlstate", None) == "42501"
                    await mconn.rollback()
        finally:
            await mon_engine.dispose()


@pytest.mark.asyncio
async def test_h2_default_uniqueness_and_bounded_health_check(
    h2_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, db = h2_client
    admin = await _seed_user(db, email="h2-health-admin@vk.edu", role="admin")
    settings = get_settings()

    m1 = await register_model(
        db,
        body=ModelRegistryCreateRequest(
            alias="vk-campus-m1",
            display_name="Model One",
            provider_type=ModelProviderType.MOCK_LLM,
            upstream_model_id="vk-campus-default",
            api_base="http://mock_llm:8001/v1",
            scope=ModelScope.CAMPUS,
        ),
        actor_user_id=admin.id,
        settings=settings,
    )
    m2 = await register_model(
        db,
        body=ModelRegistryCreateRequest(
            alias="vk-campus-m2",
            display_name="Model Two",
            provider_type=ModelProviderType.MOCK_LLM,
            upstream_model_id="vk-campus-fast",
            api_base="http://mock_llm:8001/v1",
            scope=ModelScope.CAMPUS,
        ),
        actor_user_id=admin.id,
        settings=settings,
    )

    m1 = await activate_registered_model(db, model_id=m1.id, actor_user_id=admin.id, settings=settings)
    m2 = await activate_registered_model(db, model_id=m2.id, actor_user_id=admin.id, settings=settings)
    m1 = await set_default_registered_model(db, model_id=m1.id, actor_user_id=admin.id)
    assert m1.is_default is True

    # Switching default clears m1.is_default atomically within the same scope
    m2 = await set_default_registered_model(db, model_id=m2.id, actor_user_id=admin.id)
    await db.refresh(m1)
    assert m2.is_default is True
    assert m1.is_default is False

    # Bounded health check succeeds with mock transport and obeys cooldown without repeating probe
    calls = 0

    def _handler(request):
        nonlocal calls
        calls += 1
        assert request.url.path.endswith(("/models", "/health"))
        return Response(200, json={"data": [{"id": "vk-campus-default"}]})

    first = await run_model_health_check(
        db,
        model_id=m1.id,
        actor_user_id=admin.id,
        settings=settings,
        transport_override=MockTransport(_handler),
    )
    assert first.rate_limited is False
    assert first.probe_status_code == 200
    assert first.model.health_status == ModelHealthStatus.HEALTHY.value
    assert calls == 1

    second = await run_model_health_check(
        db,
        model_id=m1.id,
        actor_user_id=admin.id,
        settings=settings,
        transport_override=MockTransport(_handler),
        force=False,
    )
    assert second.rate_limited is True
    assert calls == 1


@pytest.mark.asyncio
async def test_h2_runtime_gateway_and_in_flight_settlement_on_deactivation(
    h2_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = h2_client
    admin = await _seed_user(db, email="h2-runtime-admin@vk.edu", role="admin")
    student = await _seed_user(db, email="h2-runtime-student@vk.edu", role="student")
    settings = get_settings()

    admin_token = await _login_bearer(client, admin.email)
    student_token = await _login_bearer(client, student.email)

    # Register and activate a teacher/admin-only dynamic model (student_allowed=False)
    reg = await register_model(
        db,
        body=ModelRegistryCreateRequest(
            alias="vk-campus-dynamic-lab",
            display_name="Dynamic Lab Model",
            provider_type=ModelProviderType.MOCK_LLM,
            upstream_model_id="vk-campus-default",
            api_base="http://mock_llm:8001/v1",
            student_allowed=False,
            scope=ModelScope.CAMPUS,
        ),
        actor_user_id=admin.id,
        settings=settings,
    )
    reg = await activate_registered_model(db, model_id=reg.id, actor_user_id=admin.id, settings=settings)

    # Active but NOT yet synced -> blocked at chat gateway!
    unsynced_resp = await client.post(
        "/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "model": "vk-campus-dynamic-lab",
            "messages": [{"role": "user", "content": "Hello dynamic"}],
        },
    )
    assert unsynced_resp.status_code == 400

    # Mark synced as isolated litellm_sync would
    reg.sync_status = ModelSyncStatus.SYNCED.value
    reg.synced_config_version = reg.config_version
    reg.litellm_model_id = "litellm-dyn-1"
    await db.commit()

    # Portal overview includes dynamic model for admin, hides from student (student_allowed=False)
    admin_ov = await client.get(
        "/api/v1/portal/overview",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    student_ov = await client.get(
        "/api/v1/portal/overview",
        headers={"Authorization": f"Bearer {student_token}"},
    )
    assert "vk-campus-dynamic-lab" in admin_ov.json()["allowed_models"]
    assert "vk-campus-dynamic-lab" not in student_ov.json()["allowed_models"]

    # Chat gateway executes dynamic model seamlessly once synced
    async def _fake_invoke(req, cfg):
        from app.services.llm_gateway import _RUNTIME_ALLOWED_MODELS_CTX
        scoped = _RUNTIME_ALLOWED_MODELS_CTX.get()
        assert scoped is not None and "vk-campus-dynamic-lab" in scoped
        from app.schemas.gateway import GatewayChatResponse, GatewayUsage

        return GatewayChatResponse(
            request_id=req.request_id,
            model=req.model,
            content="Dynamic ok",
            usage=GatewayUsage(prompt_tokens=8, completion_tokens=4, total_tokens=12),
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fake_invoke)
    ok_chat = await client.post(
        "/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "model": "vk-campus-dynamic-lab",
            "messages": [{"role": "user", "content": "Hello dynamic"}],
        },
    )
    assert ok_chat.status_code == 200, ok_chat.text
    assert ok_chat.json()["model"] == "vk-campus-dynamic-lab"

    # Seed an in-flight Step 6 reservation BEFORE deactivating the model
    caller_ctx = GatewayCallerContext(
        auth_method="jwt",
        caller_kind="user",
        user=admin,
        api_key=None,
        actor_user_id=admin.id,
        target_user_id=admin.id,
        service_name=None,
        allowed_models=["vk-campus-dynamic-lab"],
    )
    scopes = await resolve_caller_quota_scopes(caller_ctx, db=db, settings=settings)
    now = datetime.now(timezone.utc)
    q_day, q_month = utc_quota_period(now)
    inflight_req_id = f"h2-inflight-{uuid.uuid4().hex[:8]}"
    await create_inference_request(
        db,
        request_id=inflight_req_id,
        caller=caller_ctx,
        model="vk-campus-dynamic-lab",
        reserved_input_tokens=10,
        reserved_output_tokens=20,
    )
    await mark_request_reserved(
        db,
        request_id=inflight_req_id,
        lease_seconds=settings.quota_reservation_lease_seconds,
        now=now,
    )
    await mark_request_inference_running(
        db,
        request_id=inflight_req_id,
        lease_seconds=settings.quota_reservation_lease_seconds,
        now=now,
    )

    # Deactivate model -> new requests blocked immediately, Step 6 in-flight settlement still finishes!
    await deactivate_registered_model(db, model_id=reg.id, actor_user_id=admin.id)

    blocked_chat = await client.post(
        "/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {admin_token}"},
        json={
            "model": "vk-campus-dynamic-lab",
            "messages": [{"role": "user", "content": "Should be blocked"}],
        },
    )
    assert blocked_chat.status_code == 400
    assert "deactivated" in blocked_chat.json()["detail"].lower()

    req_row, ledger_row, outbox_row, already_settled = await settle_completed_request_transactionally(
        db,
        request_id=inflight_req_id,
        actual_input_tokens=10,
        actual_output_tokens=12,
        actual_reasoning_tokens=0,
        reservation_epoch=1,
        scopes=scopes,
        quota_day=q_day.isoformat(),
        quota_month=q_month,
        now=datetime.now(timezone.utc),
    )
    assert already_settled is False
    assert req_row.status == "COMPLETED"
    assert req_row.model == "vk-campus-dynamic-lab"
    assert ledger_row.total_tokens == 22
    assert outbox_row is not None
