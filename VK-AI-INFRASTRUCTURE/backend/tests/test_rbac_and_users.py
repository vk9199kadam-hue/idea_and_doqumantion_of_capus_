"""RBAC, protected chat/portal enforcement, LiteLLM delegation, and zero-leakage tests."""

from collections.abc import AsyncIterator
import uuid
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session
from app.main import app
from app.models.auth import AuthAuditLog, User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client


@pytest_asyncio.fixture
async def rbac_client() -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Provide savepoint-isolated AsyncClient + AsyncSession against vk_ai_db."""
    get_settings.cache_clear()
    settings = get_settings()
    init_redis(settings)
    init_gateway_client(settings)
    redis = get_redis_client()
    for key in [k async for k in redis.scan_iter("auth:rl:*")]:
        await redis.delete(key)
    await redis.delete("quota:res:req-student-chat-1")

    engine = create_async_engine(settings.database_url.get_secret_value())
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

    await engine.dispose()
    await close_gateway_client()
    await close_redis()


async def _login_role(
    client: AsyncClient,
    db: AsyncSession,
    *,
    role: str,
    must_change_password: bool = False,
) -> tuple[User, str]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    email = f"rbac.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"RBAC {role.title()}",
        role=role,
        password_hash=pwd_svc.hash_password("CampusPass123!"),
        must_change_password=must_change_password,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "CampusPass123!", "client_mode": "api"},
    )
    assert resp.status_code == 200
    return user, resp.json()["access_token"]


@pytest.mark.asyncio
async def test_unauthenticated_endpoints_rejected_and_role_boundaries_enforced(
    rbac_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify unauthenticated requests get 401 and student/teacher cannot access /admin."""
    client, db = rbac_client

    for method, path in (
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/portal/overview"),
        ("GET", "/api/v1/admin/users"),
        ("GET", "/api/v1/admin/audit-logs"),
        ("GET", "/api/v1/admin/system/overview"),
    ):
        r = await client.request(method, path)
        assert r.status_code == 401, f"{method} {path} returned {r.status_code}"

    unauth_chat = await client.post(
        "/api/v1/chat/completions",
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert unauth_chat.status_code == 401

    _s_user, student_tok = await _login_role(client, db, role="student")
    _t_user, teacher_tok = await _login_role(client, db, role="teacher")

    for tok in (student_tok, teacher_tok):
        for admin_path in (
            "/api/v1/admin/users",
            "/api/v1/admin/audit-logs",
            "/api/v1/admin/system/overview",
        ):
            r = await client.get(admin_path, headers={"Authorization": f"Bearer {tok}"})
            assert r.status_code == 403

    # Portal overview enforces student allowed models (reasoning excluded)
    student_portal = await client.get(
        "/api/v1/portal/overview", headers={"Authorization": f"Bearer {student_tok}"}
    )
    assert student_portal.status_code == 200
    s_data = student_portal.json()
    assert "vk-campus-default" in s_data["allowed_models"]
    assert "vk-campus-reasoning" not in s_data["allowed_models"]
    assert s_data["quota_engine_status"] == "active"

    teacher_portal = await client.get(
        "/api/v1/portal/overview", headers={"Authorization": f"Bearer {teacher_tok}"}
    )
    assert teacher_portal.status_code == 200
    assert "vk-campus-reasoning" in teacher_portal.json()["allowed_models"]


@pytest.mark.asyncio
async def test_protected_chat_completions_model_rbac_litellm_and_zero_secret_leakage(
    rbac_client: tuple[AsyncClient, AsyncSession],
) -> None:
    """Verify student/teacher model RBAC, must_change_password gate, LiteLLM roundtrip, and no leaks."""
    client, db = rbac_client
    settings = get_settings()
    secret_canary_prompt = "CanaryPrompt-DoNotLogInAudit-99182"

    # Temporary-password account cannot invoke AI inference until password is changed
    _mcp_user, mcp_tok = await _login_role(client, db, role="student", must_change_password=True)
    blocked_mcp = await client.post(
        "/api/v1/chat/completions",
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "test"}]},
        headers={"Authorization": f"Bearer {mcp_tok}"},
    )
    assert blocked_mcp.status_code == 403
    assert blocked_mcp.json()["error"]["type"] == "password_change_required"

    s_user, student_tok = await _login_role(client, db, role="student")
    t_user, teacher_tok = await _login_role(client, db, role="teacher")

    # Student blocked from vk-campus-reasoning
    s_reason = await client.post(
        "/api/v1/chat/completions",
        json={"model": "vk-campus-reasoning", "messages": [{"role": "user", "content": "reason"}]},
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert s_reason.status_code == 403
    assert s_reason.json()["error"]["type"] == "model_forbidden"

    # Unknown / disallowed deployment model returns 400
    bad_model = await client.post(
        "/api/v1/chat/completions",
        json={"model": "gpt-4o-unauthorized", "messages": [{"role": "user", "content": "hi"}]},
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert bad_model.status_code == 400
    assert bad_model.json()["error"]["type"] == "invalid_model"

    # Student allowed on vk-campus-default -> end-to-end FastAPI -> LiteLLM -> mock_llm
    s_ok = await client.post(
        "/api/v1/chat/completions",
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": secret_canary_prompt}]},
        headers={"Authorization": f"Bearer {student_tok}", "X-Request-ID": "req-student-chat-1"},
    )
    assert s_ok.status_code == 200, s_ok.text
    s_ok_json = s_ok.json()
    assert s_ok_json["model"] == "vk-campus-default"
    assert s_ok_json["content"]
    assert s_ok_json["usage"]["total_tokens"] > 0

    # Teacher allowed on vk-campus-reasoning -> end-to-end FastAPI -> LiteLLM -> mock_llm
    t_ok = await client.post(
        "/api/v1/chat/completions",
        json={"model": "vk-campus-reasoning", "messages": [{"role": "user", "content": "Solve cleanly."}]},
        headers={"Authorization": f"Bearer {teacher_tok}"},
    )
    assert t_ok.status_code == 200, t_ok.text
    assert t_ok.json()["model"] == "vk-campus-reasoning"

    # Confirm no internal credentials or prompt canary appear in responses or audit logs
    combined_responses = s_ok.text + t_ok.text
    for forbidden in (
        settings.litellm_gateway_key.get_secret_value(),
        settings.jwt_secret_key.get_secret_value(),
        settings.csrf_secret_key.get_secret_value(),
        s_user.password_hash,
    ):
        if forbidden:
            assert forbidden not in combined_responses

    audit_rows = list(
        (
            await db.execute(
                select(AuthAuditLog).where(AuthAuditLog.actor_user_id.in_([s_user.id, t_user.id]))
            )
        )
        .scalars()
        .all()
    )
    assert any(row.event_type == "chat_completion" and row.outcome == "success" for row in audit_rows)
    for row in audit_rows:
        assert secret_canary_prompt not in str(row.details_json)
