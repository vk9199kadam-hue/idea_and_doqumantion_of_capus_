"""Sub-stage 7.3.1 security tests for Grafana proxy-session auth, CSRF, and revocation."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
import uuid
from httpx import ASGITransport, AsyncClient
import jwt
import pytest
import pytest_asyncio
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.csrf import CSRF_COOKIE_NAME, CSRF_HEADER_NAME
from app.auth.grafana_proxy import (
    GRAFANA_PROXY_AUDIENCE,
    GRAFANA_PROXY_COOKIE_NAME,
    GRAFANA_PROXY_COOKIE_PATH,
    GRAFANA_PROXY_TOKEN_TYPE,
    decode_grafana_proxy_token,
)
from app.auth.passwords import password_service_from_settings
from app.core.config import get_settings
from app.database.session import get_db_session
from app.main import app
from app.models.auth import User
from app.redis.client import close_redis, get_redis_client, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client


@pytest_asyncio.fixture
async def grafana_client() -> AsyncIterator[tuple[AsyncClient, AsyncSession]]:
    """Savepoint-isolated AsyncClient + AsyncSession for Grafana proxy-session tests."""
    get_settings.cache_clear()
    settings = get_settings()
    init_redis(settings)
    init_gateway_client(settings)
    redis = get_redis_client()
    for pattern in ("auth:rl:*", "auth:grafana:*", "auth:revoked:grafana:*"):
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

    for pattern in ("auth:grafana:*", "auth:revoked:grafana:*"):
        for key in [k async for k in redis.scan_iter(pattern)]:
            await redis.delete(key)
    await engine.dispose()
    await close_gateway_client()
    await close_redis()


async def _create_and_login(
    client: AsyncClient,
    db: AsyncSession,
    *,
    role: str,
) -> tuple[User, str, str, str]:
    settings = get_settings()
    pwd_svc = password_service_from_settings(settings)
    email = f"graf.{role}.{uuid.uuid4().hex[:8]}@vk.edu"
    user = User(
        email=email,
        full_name=f"Grafana {role.title()}",
        role=role,
        password_hash=pwd_svc.hash_password("CampusPass123!"),
        must_change_password=False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "CampusPass123!"},
    )
    assert resp.status_code == 200
    body = resp.json()
    return user, body["access_token"], body["csrf_token"], resp.cookies[CSRF_COOKIE_NAME]


def _extract_proxy_cookie(resp) -> str:
    val = resp.cookies.get(GRAFANA_PROXY_COOKIE_NAME)
    assert val, "Expected vk_grafana_proxy_session cookie in Set-Cookie header"
    return val


@pytest.mark.asyncio
async def test_grafana_session_unauthenticated_and_non_admin_denied(
    grafana_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, db = grafana_client

    # Unauthenticated session creation and auth-check fail
    unauth_create = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={"Origin": "http://localhost:3001"},
    )
    assert unauth_create.status_code == 401

    unauth_check = await client.get("/api/v1/admin/monitoring/auth-check")
    assert unauth_check.status_code == 401

    # Student and teacher users are forbidden (403)
    for role in ("student", "teacher"):
        _u, jwt_tok, csrf_tok, csrf_cookie = await _create_and_login(client, db, role=role)
        resp = await client.post(
            "/api/v1/admin/monitoring/grafana-session",
            headers={
                "Authorization": f"Bearer {jwt_tok}",
                "Origin": "http://localhost:3001",
                CSRF_HEADER_NAME: csrf_tok,
            },
            cookies={CSRF_COOKIE_NAME: csrf_cookie},
        )
        assert resp.status_code == 403


@pytest.mark.asyncio
async def test_grafana_session_csrf_protection_enforced(
    grafana_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, db = grafana_client
    _admin, jwt_tok, csrf_tok, csrf_cookie = await _create_and_login(client, db, role="admin")

    # Missing Origin/Referer -> 403 csrf_failed
    no_origin = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={"Authorization": f"Bearer {jwt_tok}", CSRF_HEADER_NAME: csrf_tok},
        cookies={CSRF_COOKIE_NAME: csrf_cookie},
    )
    assert no_origin.status_code == 403

    # Untrusted Origin -> 403 csrf_failed
    bad_origin = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={
            "Authorization": f"Bearer {jwt_tok}",
            "Origin": "https://evil.example",
            CSRF_HEADER_NAME: csrf_tok,
        },
        cookies={CSRF_COOKIE_NAME: csrf_cookie},
    )
    assert bad_origin.status_code == 403

    # Missing CSRF header -> 403 csrf_failed
    missing_hdr = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={"Authorization": f"Bearer {jwt_tok}", "Origin": "http://localhost:3001"},
        cookies={CSRF_COOKIE_NAME: csrf_cookie},
    )
    assert missing_hdr.status_code == 403


@pytest.mark.asyncio
async def test_grafana_session_create_cookie_attributes_and_auth_check(
    grafana_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, db = grafana_client
    settings = get_settings()
    admin, jwt_tok, csrf_tok, csrf_cookie = await _create_and_login(client, db, role="admin")

    create_resp = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={
            "Authorization": f"Bearer {jwt_tok}",
            "Origin": "http://localhost:3001",
            CSRF_HEADER_NAME: csrf_tok,
        },
        cookies={CSRF_COOKIE_NAME: csrf_cookie},
    )
    assert create_resp.status_code == 200
    assert create_resp.headers.get("cache-control") == "no-store"
    body = create_resp.json()
    assert body["status"] == "grafana_session_active"
    assert body["grafana_path"] == "/grafana/"
    assert body["expires_in"] == settings.grafana_proxy_session_ttl_seconds
    # Never expose raw proxy cookie or access JWT in response body
    assert jwt_tok not in create_resp.text

    set_cookie_header = "; ".join(create_resp.headers.get_list("set-cookie"))
    assert f"{GRAFANA_PROXY_COOKIE_NAME}=" in set_cookie_header
    assert f"Path={GRAFANA_PROXY_COOKIE_PATH}" in set_cookie_header
    assert "HttpOnly" in set_cookie_header
    assert "SameSite=lax" in set_cookie_header or "samesite=lax" in set_cookie_header.lower()

    proxy_cookie = _extract_proxy_cookie(create_resp)
    assert proxy_cookie != jwt_tok
    assert proxy_cookie not in create_resp.text
    claims = decode_grafana_proxy_token(proxy_cookie, settings)
    assert claims.user_id == admin.id
    assert claims.role == "admin"
    assert claims.token_version == admin.token_version

    # Access JWT cannot be substituted as Grafana proxy cookie, and vice versa
    bad_use_access = await client.get(
        "/api/v1/admin/monitoring/auth-check",
        cookies={GRAFANA_PROXY_COOKIE_NAME: jwt_tok},
    )
    assert bad_use_access.status_code == 401
    bad_use_proxy_api = await client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {proxy_cookie}"},
    )
    assert bad_use_proxy_api.status_code == 401

    # Valid cookie passes auth-check; spoofed X-WEBAUTH-* without cookie cannot bypass
    ok_check = await client.get(
        "/api/v1/admin/monitoring/auth-check",
        cookies={GRAFANA_PROXY_COOKIE_NAME: proxy_cookie},
    )
    assert ok_check.status_code == 200
    assert ok_check.json() == {"status": "authorized"}

    spoof_no_cookie = await client.get(
        "/api/v1/admin/monitoring/auth-check",
        headers={"X-WEBAUTH-USER": "admin", "X-Forwarded-User": "admin"},
    )
    assert spoof_no_cookie.status_code == 401


@pytest.mark.asyncio
async def test_grafana_session_rejects_tampered_expired_revoked_and_logout(
    grafana_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, db = grafana_client
    settings = get_settings()
    admin, jwt_tok, csrf_tok, csrf_cookie = await _create_and_login(client, db, role="admin")

    create_resp = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={
            "Authorization": f"Bearer {jwt_tok}",
            "Origin": "http://localhost:3001",
            CSRF_HEADER_NAME: csrf_tok,
        },
        cookies={CSRF_COOKIE_NAME: csrf_cookie},
    )
    assert create_resp.status_code == 200
    proxy_cookie = _extract_proxy_cookie(create_resp)

    # Tampered cookie rejected
    tampered = proxy_cookie[:-4] + ("AAAA" if not proxy_cookie.endswith("AAAA") else "BBBB")
    assert (
        await client.get(
            "/api/v1/admin/monitoring/auth-check",
            cookies={GRAFANA_PROXY_COOKIE_NAME: tampered},
        )
    ).status_code == 401

    # Expired cookie rejected
    now = datetime.now(timezone.utc) - timedelta(minutes=20)
    expired_tok = jwt.encode(
        {
            "sub": str(admin.id),
            "fid": str(uuid.uuid4()),
            "sid": str(uuid.uuid4()),
            "role": "admin",
            "tv": admin.token_version,
            "jti": str(uuid.uuid4()),
            "type": GRAFANA_PROXY_TOKEN_TYPE,
            "purpose": GRAFANA_PROXY_TOKEN_TYPE,
            "iss": settings.jwt_issuer,
            "aud": GRAFANA_PROXY_AUDIENCE,
            "iat": int(now.timestamp()),
            "nbf": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        },
        settings.jwt_secret_key.get_secret_value(),
        algorithm="HS256",
    )
    assert (
        await client.get(
            "/api/v1/admin/monitoring/auth-check",
            cookies={GRAFANA_PROXY_COOKIE_NAME: expired_tok},
        )
    ).status_code == 401

    # Logout invalidates Grafana proxy access immediately
    logout_resp = await client.post(
        "/api/v1/auth/logout",
        headers={
            "Authorization": f"Bearer {jwt_tok}",
            "Origin": "http://localhost:3001",
            CSRF_HEADER_NAME: csrf_tok,
        },
        cookies={CSRF_COOKIE_NAME: csrf_cookie},
    )
    assert logout_resp.status_code == 200
    assert (
        await client.get(
            "/api/v1/admin/monitoring/auth-check",
            cookies={GRAFANA_PROXY_COOKIE_NAME: proxy_cookie},
        )
    ).status_code == 401


@pytest.mark.asyncio
async def test_grafana_session_invalidated_by_role_downgrade_deactivation_and_token_version(
    grafana_client: tuple[AsyncClient, AsyncSession],
) -> None:
    client, db = grafana_client

    # Create secondary admin (target) + primary admin (actor) so last-admin guard allows demotion
    _actor, _ajwt, _ac, _acc = await _create_and_login(client, db, role="admin")
    target_admin, t_jwt, t_csrf, t_csrf_cookie = await _create_and_login(client, db, role="admin")

    create_resp = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={
            "Authorization": f"Bearer {t_jwt}",
            "Origin": "http://localhost:3001",
            CSRF_HEADER_NAME: t_csrf,
        },
        cookies={CSRF_COOKIE_NAME: t_csrf_cookie},
    )
    assert create_resp.status_code == 200
    proxy_cookie = _extract_proxy_cookie(create_resp)

    # Direct token_version change invalidates access -> 401
    target_admin.token_version += 1
    await db.commit()
    assert (
        await client.get(
            "/api/v1/admin/monitoring/auth-check",
            cookies={GRAFANA_PROXY_COOKIE_NAME: proxy_cookie},
        )
    ).status_code == 401

    # Restore token_version for downgrade check -> 403 forbidden
    target_admin.token_version -= 1
    target_admin.role = "teacher"
    await db.commit()
    assert (
        await client.get(
            "/api/v1/admin/monitoring/auth-check",
            cookies={GRAFANA_PROXY_COOKIE_NAME: proxy_cookie},
        )
    ).status_code == 403

    # Deactivated admin -> 403 forbidden
    target_admin.role = "admin"
    target_admin.is_active = False
    await db.commit()
    assert (
        await client.get(
            "/api/v1/admin/monitoring/auth-check",
            cookies={GRAFANA_PROXY_COOKIE_NAME: proxy_cookie},
        )
    ).status_code == 403


@pytest.mark.asyncio
async def test_grafana_session_fails_closed_on_redis_or_db_outage(
    grafana_client: tuple[AsyncClient, AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, db = grafana_client
    _admin, jwt_tok, csrf_tok, csrf_cookie = await _create_and_login(client, db, role="admin")

    create_resp = await client.post(
        "/api/v1/admin/monitoring/grafana-session",
        headers={
            "Authorization": f"Bearer {jwt_tok}",
            "Origin": "http://localhost:3001",
            CSRF_HEADER_NAME: csrf_tok,
        },
        cookies={CSRF_COOKIE_NAME: csrf_cookie},
    )
    assert create_resp.status_code == 200
    proxy_cookie = _extract_proxy_cookie(create_resp)

    # 1. Redis outage fails closed (503) on auth-check and session creation
    class _BrokenRedis:
        async def exists(self, *_args, **_kwargs):
            raise RedisError("redis down")

        async def get(self, *_args, **_kwargs):
            raise RedisError("redis down")

        async def setex(self, *_args, **_kwargs):
            raise RedisError("redis down")

    monkeypatch.setattr("app.api.monitoring.get_optional_redis", lambda: _BrokenRedis())
    assert (
        await client.get(
            "/api/v1/admin/monitoring/auth-check",
            cookies={GRAFANA_PROXY_COOKIE_NAME: proxy_cookie},
        )
    ).status_code == 503
    assert (
        await client.post(
            "/api/v1/admin/monitoring/grafana-session",
            headers={
                "Authorization": f"Bearer {jwt_tok}",
                "Origin": "http://localhost:3001",
                CSRF_HEADER_NAME: csrf_tok,
            },
            cookies={CSRF_COOKIE_NAME: csrf_cookie},
        )
    ).status_code == 503

    # 2. PostgreSQL outage during admin-status verification fails closed (503)
    monkeypatch.undo()

    class _BrokenDB:
        async def execute(self, *_args, **_kwargs):
            raise SQLAlchemyError("postgres down")

    async def _broken_db_dep():
        yield _BrokenDB()

    orig_override = app.dependency_overrides[get_db_session]
    app.dependency_overrides[get_db_session] = _broken_db_dep
    try:
        assert (
            await client.get(
                "/api/v1/admin/monitoring/auth-check",
                cookies={GRAFANA_PROXY_COOKIE_NAME: proxy_cookie},
            )
        ).status_code == 503
    finally:
        app.dependency_overrides[get_db_session] = orig_override
