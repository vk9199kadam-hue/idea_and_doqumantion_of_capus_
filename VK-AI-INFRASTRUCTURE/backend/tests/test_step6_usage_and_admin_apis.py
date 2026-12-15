"""Phase 6.6 tests for user usage APIs, portal overview integration, and admin quota policies."""

from collections.abc import AsyncIterator
import os
import uuid
from alembic import command
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import persist_generated_api_key
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session, init_db
from app.main import app
from app.models.api_keys import ApiKeyTier
from app.models.auth import AuthAuditLog, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.schemas.gateway import GatewayChatRequest, GatewayChatResponse, GatewayUsage
from app.services import llm_gateway
from app.services.quota_engine import quota_rebuild_lock_key, quota_reservation_key
from tests.test_migrations import _alembic_config


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase 6.6 API tests.")
    return url


@pytest.fixture(scope="module")
def ensure_test_db_head_p66() -> str:
    test_db_url = _get_test_db_url()
    command.upgrade(_alembic_config(test_db_url), "head")
    return test_db_url


@pytest_asyncio.fixture
async def usage_admin_client(
    ensure_test_db_head_p66: str,
) -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Savepoint-isolated AsyncClient + AsyncSession against vk_ai_test + real Redis."""
    test_db_url = ensure_test_db_head_p66
    get_settings.cache_clear()
    settings = get_settings()

    init_db(settings)
    init_redis(settings)
    llm_gateway.init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)

    tracked_rids: list[str] = []
    tracked_scopes: set[str] = set()
    tracked_namespaces: set[str] = set()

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
                client._tracked_rids = tracked_rids  # type: ignore[attr-defined]
                client._tracked_scopes = tracked_scopes  # type: ignore[attr-defined]
                client._tracked_namespaces = tracked_namespaces  # type: ignore[attr-defined]
                yield client, setup_db
        finally:
            app.dependency_overrides.clear()
            await setup_db.close()
            if outer_tx.is_active:
                await outer_tx.rollback()

            for rid in tracked_rids:
                await redis.delete(quota_reservation_key(rid))
            for sid in tracked_scopes:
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
            for ns in tracked_namespaces:
                keys = [k async for k in redis.scan_iter(match=f"{ns}:*")]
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
    email = f"p66.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"P66 {role.title()}",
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


@pytest.mark.asyncio
async def test_user_usage_key_usage_shared_budget_ownership_and_portal_overview(
    usage_admin_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = usage_admin_client
    settings = get_settings()
    admin, _ = await _seed_and_login(client, db, role="admin")
    student, student_jwt = await _seed_and_login(client, db, role="student")
    other_student, other_jwt = await _seed_and_login(client, db, role="student")

    t1, _ = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER1,
        name="Campus Chatbot",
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
        name="Student Notebook Key",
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

    async def _fake_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        return GatewayChatResponse(
            request_id=req.request_id or "x",
            model=req.model,
            content="Reply",
            usage=GatewayUsage(prompt_tokens=20, completion_tokens=30, reasoning_tokens=5, total_tokens=50),
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fake_gateway)

    # Consume 50 tokens via Playground JWT and 50 tokens via Tier 2 key
    rid_jwt = f"p66-j-{uuid.uuid4().hex[:8]}"
    rid_t2 = f"p66-k-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.extend([rid_jwt, rid_t2])  # type: ignore[attr-defined]
    assert (
        await client.post(
            "/api/v1/chat/completions",
            headers={**student_jwt, "X-Request-ID": rid_jwt},
            json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi"}], "max_tokens": 50},
        )
    ).status_code == 200
    assert (
        await client.post(
            "/api/v1/chat/completions",
            headers={"X-API-Key": t2_raw, "X-Request-ID": rid_t2},
            json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Hi 2"}], "max_tokens": 50},
        )
    ).status_code == 200

    # 1. GET /api/v1/user/usage reflects combined owner usage (100 tokens across 2 requests)
    u_resp = await client.get("/api/v1/user/usage", headers=student_jwt)
    assert u_resp.status_code == 200
    u_data = u_resp.json()
    assert u_data["quota_engine_status"] == "active"
    assert u_data["today_requests"] == 2
    assert u_data["today_total_tokens"] == 100
    assert u_data["month_total_tokens"] == 100
    assert u_data["user_scope"]["daily_tokens_used"] == 100
    assert u_data["user_scope"]["rpm_used"] == 2
    assert u_resp.headers["Cache-Control"] == "no-store"

    # 2. GET /api/v1/user/api-keys/{key_id}/usage returns key ledger (50) + owner user shared budget (100), never secrets
    k_resp = await client.get(f"/api/v1/user/api-keys/{t2.id}/usage", headers=student_jwt)
    assert k_resp.status_code == 200
    k_data = k_resp.json()
    assert k_data["today_key_requests"] == 1
    assert k_data["today_key_total_tokens"] == 50
    assert k_data["key_scope"]["daily_tokens_used"] == 50
    assert k_data["owner_user_scope"]["daily_tokens_used"] == 100
    assert "shared" in k_data["shared_user_budget_note"].lower()
    serialized = k_resp.text
    assert "key_hash" not in serialized
    assert t2_raw not in serialized

    # 3. Ownership isolation: another user or Tier 1 key returns 404, X-API-Key rejected with 401
    assert (await client.get(f"/api/v1/user/api-keys/{t2.id}/usage", headers=other_jwt)).status_code == 404
    assert (await client.get(f"/api/v1/user/api-keys/{t1.id}/usage", headers=student_jwt)).status_code == 404
    assert (await client.get("/api/v1/user/usage", headers={"X-API-Key": t2_raw})).status_code == 401

    # 4. GET /api/v1/portal/overview includes quota_engine_status='active' & quota_summary, degrades cleanly if Redis=None
    p_ok = await client.get("/api/v1/portal/overview", headers=student_jwt)
    assert p_ok.status_code == 200
    p_data = p_ok.json()
    assert p_data["quota_engine_status"] == "active"
    assert p_data["quota_summary"]["daily_tokens_used"] == 100
    assert p_data["user"]["id"] == str(student.id)
    assert p_data["allowed_models"]

    monkeypatch.setattr("app.api.portal.get_redis_client", lambda: None)
    p_deg = await client.get("/api/v1/portal/overview", headers=student_jwt)
    assert p_deg.status_code == 200
    assert p_deg.json()["quota_engine_status"] == "degraded"


@pytest.mark.asyncio
async def test_admin_quota_policies_ceilings_rbac_usage_summary_and_reconcile(
    usage_admin_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = usage_admin_client
    settings = get_settings()
    redis = get_redis_client()
    admin, admin_jwt = await _seed_and_login(client, db, role="admin")
    teacher, teacher_jwt = await _seed_and_login(client, db, role="teacher")
    student, student_jwt = await _seed_and_login(client, db, role="student")

    t1, t1_raw = await persist_generated_api_key(
        db,
        tier=ApiKeyTier.TIER1,
        name="Admin Analytics Key",
        description=None,
        service_name=f"rag-{uuid.uuid4().hex[:8]}",
        owner_user_id=None,
        allowed_models=["vk-campus-default"],
        expires_at=None,
        created_by_user_id=admin.id,
        settings=settings,
    )
    await db.commit()
    client._tracked_scopes.update({f"key:{t1.id}", f"user:{teacher.id}"})  # type: ignore[attr-defined]

    # 1. RBAC protection across admin quota/usage endpoints
    for method, url, payload in (
        ("GET", "/api/v1/admin/quotas/policies", None),
        ("PUT", "/api/v1/admin/quotas/policies/role/student", {"rpm_limit": 5, "tpm_limit": 1000, "daily_token_limit": 5000, "monthly_token_limit": 10000, "max_output_tokens": 500}),
        ("GET", "/api/v1/admin/usage/summary", None),
        ("POST", "/api/v1/admin/quotas/reconcile", {}),
    ):
        assert (await client.request(method, url, json=payload)).status_code == 401
        assert (await client.request(method, url, headers=student_jwt, json=payload)).status_code == 403
        assert (await client.request(method, url, headers=teacher_jwt, json=payload)).status_code == 403
        assert (await client.request(method, url, headers={"X-API-Key": t1_raw}, json=payload)).status_code == 401

    # 2. Ceiling enforcement & validation invariants
    ceil = settings.step6_safety_ceilings
    r_ceil = await client.put(
        "/api/v1/admin/quotas/policies/role/student",
        headers=admin_jwt,
        json={
            "rpm_limit": ceil.rpm_limit + 1,
            "tpm_limit": 1000,
            "daily_token_limit": 5000,
            "monthly_token_limit": 10000,
            "max_output_tokens": 500,
        },
    )
    assert r_ceil.status_code == 422
    assert r_ceil.json()["error"]["type"] == "quota_ceiling_exceeded"

    r_inv_order = await client.put(
        "/api/v1/admin/quotas/policies/role/student",
        headers=admin_jwt,
        json={
            "rpm_limit": 10,
            "tpm_limit": 1000,
            "daily_token_limit": 10000,
            "monthly_token_limit": 5000,
            "max_output_tokens": 500,
        },
    )
    assert r_inv_order.status_code == 422

    # 3. Role policy create -> update -> user override create/delete -> api_key override create/delete
    r_role_create = await client.put(
        "/api/v1/admin/quotas/policies/role/student",
        headers=admin_jwt,
        json={
            "rpm_limit": 12,
            "tpm_limit": 12000,
            "daily_token_limit": 40000,
            "monthly_token_limit": 200000,
            "max_output_tokens": 800,
            "notes": "Initial student policy",
        },
    )
    assert r_role_create.status_code == 200
    assert r_role_create.json()["scope_key"] == "role:student"

    r_role_upd = await client.put(
        "/api/v1/admin/quotas/policies/role/student",
        headers=admin_jwt,
        json={
            "rpm_limit": 15,
            "tpm_limit": 15000,
            "daily_token_limit": 50000,
            "monthly_token_limit": 250000,
            "max_output_tokens": 900,
        },
    )
    assert r_role_upd.status_code == 200
    assert r_role_upd.json()["rpm_limit"] == 15

    r_user_ovr = await client.put(
        f"/api/v1/admin/quotas/users/{teacher.id}",
        headers=admin_jwt,
        json={
            "rpm_limit": 30,
            "tpm_limit": 30000,
            "daily_token_limit": 90000,
            "monthly_token_limit": 400000,
            "max_output_tokens": 1200,
        },
    )
    assert r_user_ovr.status_code == 200
    assert r_user_ovr.json()["scope_type"] == "user_override"

    r_key_ovr = await client.put(
        f"/api/v1/admin/quotas/api-keys/{t1.id}",
        headers=admin_jwt,
        json={
            "rpm_limit": 45,
            "tpm_limit": 45000,
            "daily_token_limit": 120000,
            "monthly_token_limit": 600000,
            "max_output_tokens": 1500,
        },
    )
    assert r_key_ovr.status_code == 200
    assert r_key_ovr.json()["scope_type"] == "api_key_override"

    # GET policies list with filters + configurable_defaults + safety_ceilings
    r_list = await client.get(
        "/api/v1/admin/quotas/policies",
        headers=admin_jwt,
        params={"scope_type": "user_override", "page": 1, "page_size": 10},
    )
    assert r_list.status_code == 200
    list_data = r_list.json()
    assert any(item["scope_key"] == f"user:{teacher.id}" for item in list_data["items"])
    assert "role:student" in list_data["configurable_defaults"]
    assert list_data["safety_ceilings"]["rpm_limit"] == ceil.rpm_limit

    # Delete user override & api key override (+ 404 when missing)
    assert (await client.delete(f"/api/v1/admin/quotas/users/{teacher.id}", headers=admin_jwt)).status_code == 200
    assert (await client.delete(f"/api/v1/admin/quotas/users/{teacher.id}", headers=admin_jwt)).status_code == 404
    assert (await client.delete(f"/api/v1/admin/quotas/api-keys/{t1.id}", headers=admin_jwt)).status_code == 200

    # 4. Usage summary analytics across Tier 1 service & teacher JWT calls
    async def _fake_gateway(req: GatewayChatRequest, _settings) -> GatewayChatResponse:
        return GatewayChatResponse(
            request_id=req.request_id or "x",
            model=req.model,
            content="Analytics ok",
            usage=GatewayUsage(prompt_tokens=30, completion_tokens=70, reasoning_tokens=0, total_tokens=100),
        )

    monkeypatch.setattr("app.api.chat.invoke_chat_completion", _fake_gateway)
    rid_s1 = f"p66-svc-{uuid.uuid4().hex[:8]}"
    rid_t = f"p66-tch-{uuid.uuid4().hex[:8]}"
    client._tracked_rids.extend([rid_s1, rid_t])  # type: ignore[attr-defined]
    assert (
        await client.post(
            "/api/v1/chat/completions",
            headers={"X-API-Key": t1_raw, "X-Request-ID": rid_s1},
            json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Service ping"}], "max_tokens": 100},
        )
    ).status_code == 200
    assert (
        await client.post(
            "/api/v1/chat/completions",
            headers={**teacher_jwt, "X-Request-ID": rid_t},
            json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "Teacher ping"}], "max_tokens": 100},
        )
    ).status_code == 200

    r_sum_svc = await client.get(
        "/api/v1/admin/usage/summary",
        headers=admin_jwt,
        params={"service_name": t1.service_name, "group_by": "service"},
    )
    assert r_sum_svc.status_code == 200
    sum_svc = r_sum_svc.json()
    assert sum_svc["totals"]["total_tokens"] == 100
    assert sum_svc["totals"]["completed_count"] == 1
    assert sum_svc["items"][0]["service_name"] == t1.service_name

    r_sum_user = await client.get(
        "/api/v1/admin/usage/summary",
        headers=admin_jwt,
        params={"user_id": str(teacher.id), "group_by": "user"},
    )
    assert r_sum_user.status_code == 200
    assert r_sum_user.json()["totals"]["total_tokens"] == 100
    assert r_sum_user.json()["items"][0]["user_email"] == teacher.email

    # 5. POST /api/v1/admin/quotas/reconcile (isolated test namespace + lock conflict + Redis down + audit trail)
    iso_ns = f"p66rec_{uuid.uuid4().hex[:8]}"
    client._tracked_namespaces.add(iso_ns)  # type: ignore[attr-defined]
    r_rec = await client.post(
        "/api/v1/admin/quotas/reconcile",
        headers=admin_jwt,
        json={"namespace": iso_ns, "reason": "Phase 6.6 endpoint test"},
    )
    assert r_rec.status_code == 200
    assert r_rec.json()["executed"] is True
    assert r_rec.json()["epoch"] >= 2

    # Busy lock returns 409
    lock_k = quota_rebuild_lock_key(iso_ns)
    await redis.set(lock_k, "held", px=10_000)
    r_busy = await client.post(
        "/api/v1/admin/quotas/reconcile",
        headers=admin_jwt,
        json={"namespace": iso_ns},
    )
    assert r_busy.status_code == 409

    # Verify audit event trail for all admin mutations
    audit_types = set(
        (
            await db.execute(
                select(AuthAuditLog.event_type).where(AuthAuditLog.actor_user_id == admin.id)
            )
        ).scalars().all()
    )
    for expected_evt in (
        "quota_policy_created",
        "quota_policy_updated",
        "quota_user_override_updated",
        "quota_api_key_override_updated",
        "quota_policy_deleted",
        "quota_reconciliation_requested",
        "quota_reconciliation_completed",
    ):
        assert expected_evt in audit_types
