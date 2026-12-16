"""Step 7.4 backend tests for extended GET /api/v1/admin/system/overview endpoint."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
import uuid
from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session
from app.main import app
from app.models.auth import User
from app.models.quotas import InferenceRequest, QuotaOutboxEvent
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from app.services.metrics import MetricsAtomicWriter, reset_metrics_state_for_tests


@pytest_asyncio.fixture
async def admin_overview_client() -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    get_settings.cache_clear()
    settings = get_settings()
    init_redis(settings)
    init_gateway_client(settings)
    redis = get_redis_client()
    for pattern in ("auth:rl:*", "auth:revoked:*"):
        for key in [k async for k in redis.scan_iter(pattern)]:
            await redis.delete(key)

    engine = create_async_engine(settings.database_url.get_secret_value())
    async with engine.connect() as conn:
        outer_tx = await conn.begin()
        session_factory = async_sessionmaker(
            bind=conn,
            class_=AsyncSession,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        async with session_factory() as session:

            async def _override_db() -> AsyncIterator[AsyncSession]:
                yield session

            app.dependency_overrides[get_db_session] = _override_db
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://testserver") as client:
                    yield client, session
            finally:
                app.dependency_overrides.clear()
        await outer_tx.rollback()
    await engine.dispose()
    await close_gateway_client()
    await close_redis()
    get_settings.cache_clear()
    reset_metrics_state_for_tests()


async def _create_and_login(
    client: AsyncClient,
    session: AsyncSession,
    *,
    role: str,
) -> tuple[User, str]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    raw_pw = "StrongTestPass!902"
    email = f"{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        id=uuid.uuid4(),
        email=email,
        campus_id=f"CID-{uuid.uuid4().hex[:6]}",
        full_name=f"Test {role.title()}",
        department="CS",
        role=role,
        password_hash=pwd_svc.hash_password(raw_pw),
        is_active=True,
        is_locked=False,
        must_change_password=False,
    )
    session.add(user)
    await session.flush()

    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": raw_pw, "client_mode": "api"},
    )
    assert resp.status_code == 200
    return user, resp.json()["access_token"]


@pytest.mark.asyncio
async def test_overview_requires_admin_rbac(
    admin_overview_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, session = admin_overview_client

    anon = await client.get("/api/v1/admin/system/overview")
    assert anon.status_code == 401

    _, student_tok = await _create_and_login(client, session, role="student")
    s_resp = await client.get(
        "/api/v1/admin/system/overview",
        headers={"Authorization": f"Bearer {student_tok}"},
    )
    assert s_resp.status_code == 403

    _, teacher_tok = await _create_and_login(client, session, role="teacher")
    t_resp = await client.get(
        "/api/v1/admin/system/overview",
        headers={"Authorization": f"Bearer {teacher_tok}"},
    )
    assert t_resp.status_code == 403


@pytest.mark.asyncio
async def test_admin_overview_reports_honest_isolation_and_quota_recovery(
    admin_overview_client: tuple[AsyncClient, AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = admin_overview_client
    user, admin_tok = await _create_and_login(client, session, role="admin")

    metrics_file = tmp_path / "metrics.prom"
    MetricsAtomicWriter(metrics_file).write_text("vk_metrics_writer_up 1.0\n")

    settings = get_settings()
    monkeypatch.setattr(settings, "metrics_file_path", str(metrics_file))
    monkeypatch.setattr(settings, "metrics_enabled", True)

    async def _fake_probe(url: str, _timeout: float):
        if "ollama" in url:
            return False, 3.2, "ConnectError"
        return True, 1.5, None

    monkeypatch.setattr("app.api.admin._probe_http_endpoint", _fake_probe)

    req = InferenceRequest(
        id=uuid.uuid4(),
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        caller_kind="user",
        auth_method="jwt",
        user_id=user.id,
        model="vk-campus-default",
        status="UNKNOWN",
        reserved_input_tokens=10,
        reserved_output_tokens=20,
        reserved_total_tokens=30,
    )
    outbox = QuotaOutboxEvent(
        id=uuid.uuid4(),
        event_id=uuid.uuid4(),
        request_id=req.request_id,
        event_type="usage_settlement",
        status="dead_letter",
        payload={"scopes": [{"scope_id": f"user:{user.id}"}]},
        attempt_count=5,
    )
    session.add(req)
    session.add(outbox)
    await session.flush()

    resp = await client.get(
        "/api/v1/admin/system/overview",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert resp.status_code == 200
    body = resp.json()

    # Step 4 compatibility preserved
    assert body["postgres"] == "up"
    assert body["redis"] == "up"
    assert body["litellm"] == "up"
    assert body["status"] == "ready"
    assert body["total_users"] >= 1
    assert body["grafana_launch_path"] == "/grafana/"

    # Extended Step 7.4 fields
    assert body["health_status"] == "degraded"
    assert "quota_outbox_dead_letter_present" in body["degraded_reasons"]
    assert "inference_unknown_requests_present" in body["degraded_reasons"]
    assert body["quota_recovery"]["outbox_dead_letter"] >= 1
    assert body["quota_recovery"]["inference_unknown"] >= 1
    assert body["metrics_collection"]["status"] == "healthy"
    assert body["metrics_collection"]["file_exists"] is True

    monitoring_map = {m["name"]: m for m in body["monitoring_services"]}
    assert monitoring_map["FastAPI Metrics Writer"]["status"] == "healthy"
    assert monitoring_map["Prometheus"]["status"] == "unknown"
    assert monitoring_map["Prometheus"]["reason"] == "isolated_on_monitoring_net"
    assert monitoring_map["Grafana"]["status"] == "unknown"
    assert monitoring_map["Grafana"]["reason"] == "isolated_on_grafana_net"

    # Never expose internal credentials/secrets
    serialized = resp.text
    assert "postgresql+" not in serialized.lower()
    assert settings.database_url.get_secret_value() not in serialized
    assert settings.jwt_secret_key.get_secret_value() not in serialized
    assert settings.redis_url.get_secret_value() not in serialized


@pytest.mark.asyncio
async def test_admin_overview_reports_monitoring_disabled_and_stale_file(
    admin_overview_client: tuple[AsyncClient, AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, session = admin_overview_client
    _, admin_tok = await _create_and_login(client, session, role="admin")

    settings = get_settings()
    monkeypatch.setattr(settings, "metrics_enabled", False)
    monkeypatch.setattr(settings, "metrics_file_path", str(tmp_path / "missing.prom"))

    async def _ok_probe(_url: str, _timeout: float):
        return True, 1.0, None

    monkeypatch.setattr("app.api.admin._probe_http_endpoint", _ok_probe)

    resp = await client.get(
        "/api/v1/admin/system/overview",
        headers={"Authorization": f"Bearer {admin_tok}"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["metrics_collection"]["enabled"] is False
    assert body["metrics_collection"]["status"] == "disabled"
    for entry in body["monitoring_services"]:
        assert entry["status"] == "disabled"
