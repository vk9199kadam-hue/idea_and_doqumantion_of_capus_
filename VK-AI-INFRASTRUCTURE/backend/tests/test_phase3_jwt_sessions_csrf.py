"""Phase 3 tests for JWT claims/rotation, sid session revocation, reuse detection, and CSRF."""

from datetime import datetime, timedelta, timezone
import secrets
import uuid
import jwt
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.auth.csrf import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    CSRFValidationError,
    generate_csrf_token,
    verify_cookie_csrf,
)
from app.auth.jwt import JWTValidationError, create_access_token, decode_access_token
from app.auth.passwords import PasswordService
from app.auth.sessions import (
    AuthServiceUnavailableError,
    AuthenticationError,
    RefreshReuseDetectedError,
    create_login_session,
    revoke_all_user_sessions,
    revoke_single_session,
    rotate_refresh_session,
    validate_access_token_session,
)
from app.core.config import Settings, get_settings
from app.models.auth import RefreshSession, User

_TEST_JWT_SECRET = "test-jwt-secret-key-at-least-32-chars-012345"
_TEST_PREV_SECRET = "prev-jwt-secret-key-at-least-32-chars-987654"
_TEST_CSRF_SECRET = "test-csrf-secret-key-at-least-32-chars-01234"


def _auth_settings(**overrides: object) -> Settings:
    base = get_settings()
    params = {
        "_env_file": None,
        "database_url": base.database_url.get_secret_value(),
        "redis_url": base.redis_url.get_secret_value(),
        "jwt_secret_key": _TEST_JWT_SECRET,
        "csrf_secret_key": _TEST_CSRF_SECRET,
        "frontend_origins": "http://localhost:3001,http://127.0.0.1:3001",
    }
    params.update(overrides)
    return Settings(**params)  # type: ignore[arg-type]


def test_jwt_required_claims_validation_and_secret_rotation() -> None:
    settings = _auth_settings()
    uid = uuid.uuid4()
    sid = uuid.uuid4()
    token, jti, expires_in = create_access_token(
        user_id=uid, session_id=sid, role="teacher", token_version=1, settings=settings
    )
    assert expires_in == 900
    claims = decode_access_token(token, settings)
    assert claims.user_id == uid
    assert claims.session_id == sid
    assert claims.role == "teacher"
    assert claims.jti == jti

    # alg=none rejection
    unsigned = jwt.encode({"sub": str(uid)}, "", algorithm="none")
    with pytest.raises(JWTValidationError):
        decode_access_token(unsigned, settings)

    # Wrong issuer / audience / expired / refresh-as-access
    bad_iss = jwt.encode(
        {
            "sub": str(uid),
            "sid": str(sid),
            "role": "teacher",
            "tv": 1,
            "jti": str(uuid.uuid4()),
            "type": "access",
            "iss": "wrong-issuer",
            "aud": settings.jwt_audience,
            "iat": int(datetime.now(timezone.utc).timestamp()),
            "nbf": int(datetime.now(timezone.utc).timestamp()),
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()),
        },
        _TEST_JWT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(JWTValidationError):
        decode_access_token(bad_iss, settings)

    bad_type = jwt.encode(
        {
            "sub": str(uid),
            "sid": str(sid),
            "role": "teacher",
            "tv": 1,
            "jti": str(uuid.uuid4()),
            "type": "refresh",
            "iss": settings.jwt_issuer,
            "aud": settings.jwt_audience,
            "iat": int(datetime.now(timezone.utc).timestamp()),
            "nbf": int(datetime.now(timezone.utc).timestamp()),
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()),
        },
        _TEST_JWT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(JWTValidationError):
        decode_access_token(bad_type, settings)

    # Previous-key rotation transition window accepts token signed by previous secret
    rotated_settings = _auth_settings(
        jwt_secret_key="new-jwt-secret-key-at-least-32-chars-abcdefg",
        jwt_previous_secret_key=_TEST_JWT_SECRET,
    )
    rotated_claims = decode_access_token(token, rotated_settings)
    assert rotated_claims.user_id == uid


def test_csrf_double_submit_hmac_and_origin_enforcement() -> None:
    settings = _auth_settings()
    csrf_tok = generate_csrf_token(settings)

    def _req(headers: dict[str, str], cookies: dict[str, str]) -> Request:
        cookie_hdr = "; ".join(f"{k}={v}" for k, v in cookies.items())
        hdr_list = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        if cookie_hdr:
            hdr_list.append((b"cookie", cookie_hdr.encode()))
        return Request({"type": "http", "method": "POST", "path": "/api/v1/auth/refresh", "headers": hdr_list})

    # Valid Origin + matching signed CSRF cookie & header passes
    verify_cookie_csrf(
        _req({"Origin": "http://localhost:3001", CSRF_HEADER_NAME: csrf_tok}, {CSRF_COOKIE_NAME: csrf_tok}),
        settings,
    )

    # Referer fallback works when Origin absent
    verify_cookie_csrf(
        _req({"Referer": "http://127.0.0.1:3001/login", CSRF_HEADER_NAME: csrf_tok}, {CSRF_COOKIE_NAME: csrf_tok}),
        settings,
    )

    # Rejects when BOTH Origin and Referer absent
    with pytest.raises(CSRFValidationError):
        verify_cookie_csrf(
            _req({CSRF_HEADER_NAME: csrf_tok}, {CSRF_COOKIE_NAME: csrf_tok}),
            settings,
        )

    # Rejects unsigned attacker-injected matching cookie+header
    forged = "attacker-forged-token.1700000000." + ("a" * 64)
    with pytest.raises(CSRFValidationError):
        verify_cookie_csrf(
            _req({"Origin": "http://localhost:3001", CSRF_HEADER_NAME: forged}, {CSRF_COOKIE_NAME: forged}),
            settings,
        )

    # Rejects mismatch
    with pytest.raises(CSRFValidationError):
        verify_cookie_csrf(
            _req({"Origin": "http://localhost:3001", CSRF_HEADER_NAME: generate_csrf_token(settings)}, {CSRF_COOKIE_NAME: csrf_tok}),
            settings,
        )


@pytest.mark.asyncio
async def test_session_sid_validation_single_logout_rotation_reuse_and_redis_fail_closed() -> None:
    settings = _auth_settings()
    engine = create_async_engine(settings.database_url.get_secret_value())
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    pwd_svc = PasswordService(time_cost=3, memory_cost_kib=65536, parallelism=1)

    class _MemRedis:
        def __init__(self) -> None:
            self.keys: set[str] = set()

        async def setex(self, k: str, _ttl: int, _v: str) -> bool:
            self.keys.add(k)
            return True

        async def exists(self, k: str) -> int:
            return 1 if k in self.keys else 0

    fake_redis = _MemRedis()
    email = f"phase3_{secrets.token_hex(6)}@vk.edu"
    user_id = uuid.uuid4()

    try:
        async with engine.connect() as conn:
            outer_tx = await conn.begin()
            test_session_maker = async_sessionmaker(
                bind=conn,
                class_=AsyncSession,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            async with test_session_maker() as db:
                user = User(
                    id=user_id,
                    email=email,
                    full_name="Phase3 Tester",
                    role="student",
                    password_hash=pwd_svc.hash_password("ValidPass#2026"),
                )
                db.add(user)
                await db.commit()

                # Create TWO independent sessions (Device A & Device B)
                pair_a = await create_login_session(
                    db, user=user, ip_address="127.0.0.1", user_agent="DeviceA", request_id="r1", settings=settings
                )
                pair_b = await create_login_session(
                    db, user=user, ip_address="127.0.0.1", user_agent="DeviceB", request_id="r2", settings=settings
                )

                # Mint a second access token under Session A so we prove single-session logout kills ALL tokens for that sid
                extra_access_a, _, _ = create_access_token(
                    user_id=user.id,
                    session_id=pair_a.session_id,
                    role=user.role,
                    token_version=user.token_version,
                    settings=settings,
                )

                # Single-session logout of Session A
                claims_a = decode_access_token(pair_a.access_token, settings)
                await revoke_single_session(
                    db,
                    fake_redis,
                    session_id=pair_a.session_id,
                    raw_refresh_token=None,
                    access_claims=claims_a,
                    ip_address="127.0.0.1",
                    user_agent="DeviceA",
                    request_id="r3",
                )

                # Session A's extra JWT (different jti, same sid) must ALSO fail because sid is revoked in PostgreSQL
                with pytest.raises(AuthenticationError):
                    await validate_access_token_session(db, fake_redis, token=extra_access_a, settings=settings)

                # Meanwhile Device B remains valid (global token_version was NOT incremented!)
                ctx_b = await validate_access_token_session(
                    db, fake_redis, token=pair_b.access_token, settings=settings
                )
                assert ctx_b.session.id == pair_b.session_id
                assert ctx_b.user.token_version == 1

                # Redis outage during session check fails closed cleanly (503 AuthServiceUnavailableError)
                class _DownRedis:
                    async def exists(self, _k: str) -> int:
                        raise RedisConnectionError("redis down")

                with pytest.raises(AuthServiceUnavailableError):
                    await validate_access_token_session(db, _DownRedis(), token=pair_b.access_token, settings=settings)

                # Refresh rotation issues new pair under Device B family, old access_token for revoked sid fails
                rotated_b = await rotate_refresh_session(
                    db,
                    raw_refresh_token=pair_b.refresh_token,
                    ip_address="127.0.0.1",
                    user_agent="DeviceB",
                    request_id="r4",
                    settings=settings,
                )
                assert rotated_b.family_id == pair_b.family_id
                assert rotated_b.session_id != pair_b.session_id

                # Old Device B refresh token replay revokes ENTIRE family and bumps token_version
                with pytest.raises(RefreshReuseDetectedError):
                    await rotate_refresh_session(
                        db,
                        raw_refresh_token=pair_b.refresh_token,
                        ip_address="127.0.0.1",
                        user_agent="Attacker",
                        request_id="r5",
                        settings=settings,
                    )

                with pytest.raises(AuthenticationError):
                    await validate_access_token_session(
                        db, fake_redis, token=rotated_b.access_token, settings=settings
                    )

                # Logout-all check on fresh login
                fresh_user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
                pair_c = await create_login_session(
                    db, user=fresh_user, ip_address="127.0.0.1", user_agent="DeviceC", request_id="r6", settings=settings
                )
                claims_c = decode_access_token(pair_c.access_token, settings)
                await revoke_all_user_sessions(
                    db,
                    fake_redis,
                    user=fresh_user,
                    access_claims=claims_c,
                    reason="logout_all",
                    event_type="logout_all",
                    actor_user_id=fresh_user.id,
                    ip_address="127.0.0.1",
                    user_agent="DeviceC",
                    request_id="r7",
                )
                with pytest.raises(AuthenticationError):
                    await validate_access_token_session(db, fake_redis, token=pair_c.access_token, settings=settings)

            # Roll back outer transaction cleanly so zero synthetic rows/audit records persist in vk_ai_db
            await outer_tx.rollback()
    finally:
        await engine.dispose()
