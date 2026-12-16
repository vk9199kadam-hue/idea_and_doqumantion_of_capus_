"""Signed short-lived Grafana proxy-session tokens and fail-closed Redis/DB verification."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import uuid
import jwt
from jwt import InvalidTokenError
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import ALLOWED_JWT_ALGORITHM, MIN_SECRET_LENGTH, _require_secret
from app.auth.sessions import AuthServiceUnavailableError, AuthenticationError
from app.core.config import Settings
from app.models.auth import RefreshSession, User

logger = logging.getLogger(__name__)

GRAFANA_PROXY_COOKIE_NAME = "vk_grafana_proxy_session"
GRAFANA_PROXY_COOKIE_PATH = "/grafana"
GRAFANA_PROXY_AUDIENCE = "vk-campus-grafana-proxy"
GRAFANA_PROXY_TOKEN_TYPE = "grafana_proxy"
REQUIRED_GRAFANA_PROXY_CLAIMS = [
    "sub",
    "fid",
    "sid",
    "role",
    "tv",
    "jti",
    "type",
    "purpose",
    "iss",
    "aud",
    "iat",
    "nbf",
    "exp",
]


class GrafanaForbiddenError(Exception):
    """Raised when the user is no longer an active administrator."""


@dataclass(frozen=True)
class GrafanaProxyClaims:
    """Validated claims carried inside vk_grafana_proxy_session."""

    user_id: uuid.UUID
    family_id: uuid.UUID
    session_id: uuid.UUID
    role: str
    token_version: int
    jti: str
    exp: int


def create_grafana_proxy_token(
    *,
    user_id: uuid.UUID,
    family_id: uuid.UUID,
    session_id: uuid.UUID,
    role: str,
    token_version: int,
    settings: Settings,
) -> tuple[str, str, int]:
    """Mint a domain-separated HS256 Grafana proxy-session cookie token."""
    if role != "admin":
        raise GrafanaForbiddenError("Only administrators may create Grafana proxy sessions.")

    secret = _require_secret(settings.jwt_secret_key.get_secret_value(), "JWT_SECRET_KEY")
    now = datetime.now(timezone.utc)
    ttl_seconds = max(60, int(settings.grafana_proxy_session_ttl_seconds))
    expires_at = now + timedelta(seconds=ttl_seconds)
    jti = str(uuid.uuid4())

    payload = {
        "sub": str(user_id),
        "fid": str(family_id),
        "sid": str(session_id),
        "role": "admin",
        "tv": int(token_version),
        "jti": jti,
        "type": GRAFANA_PROXY_TOKEN_TYPE,
        "purpose": GRAFANA_PROXY_TOKEN_TYPE,
        "iss": settings.jwt_issuer,
        "aud": GRAFANA_PROXY_AUDIENCE,
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(payload, secret, algorithm=ALLOWED_JWT_ALGORITHM)
    return token, jti, ttl_seconds


def decode_grafana_proxy_token(token: str, settings: Settings) -> GrafanaProxyClaims:
    """Decode and strictly verify vk_grafana_proxy_session token claims."""
    if not token or not token.strip():
        raise AuthenticationError("Missing Grafana proxy session cookie.")

    active_secret = _require_secret(
        settings.jwt_secret_key.get_secret_value(), "JWT_SECRET_KEY"
    )
    secrets_to_try = [active_secret]
    prev = settings.jwt_previous_secret_key.get_secret_value().strip()
    if len(prev) >= MIN_SECRET_LENGTH and prev != active_secret:
        secrets_to_try.append(prev)

    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise AuthenticationError("Malformed Grafana proxy session token.") from exc

    if header.get("alg") != ALLOWED_JWT_ALGORITHM:
        raise AuthenticationError("Unsupported Grafana proxy session algorithm.")

    decoded: dict[str, object] | None = None
    last_exc: Exception | None = None
    for secret in secrets_to_try:
        try:
            decoded = jwt.decode(
                token,
                secret,
                algorithms=[ALLOWED_JWT_ALGORITHM],
                issuer=settings.jwt_issuer,
                audience=GRAFANA_PROXY_AUDIENCE,
                options={"require": REQUIRED_GRAFANA_PROXY_CLAIMS},
            )
            break
        except InvalidTokenError as exc:
            last_exc = exc

    if decoded is None:
        raise AuthenticationError("Invalid or expired Grafana proxy session.") from last_exc

    if (
        decoded.get("type") != GRAFANA_PROXY_TOKEN_TYPE
        or decoded.get("purpose") != GRAFANA_PROXY_TOKEN_TYPE
    ):
        raise AuthenticationError("Invalid Grafana proxy session token purpose.")

    role = decoded.get("role")
    if role != "admin":
        raise GrafanaForbiddenError("Grafana proxy session requires administrator role.")

    tv = decoded.get("tv")
    if isinstance(tv, bool) or not isinstance(tv, int) or tv < 1:
        raise AuthenticationError("Invalid token_version claim in Grafana proxy session.")

    try:
        user_uuid = uuid.UUID(str(decoded["sub"]))
        family_uuid = uuid.UUID(str(decoded["fid"]))
        session_uuid = uuid.UUID(str(decoded["sid"]))
        jti_uuid = uuid.UUID(str(decoded["jti"]))
    except (ValueError, TypeError) as exc:
        raise AuthenticationError("Invalid UUID claim in Grafana proxy session.") from exc

    exp_raw = decoded.get("exp")
    if isinstance(exp_raw, bool) or not isinstance(exp_raw, int):
        raise AuthenticationError("Invalid exp claim in Grafana proxy session.")

    return GrafanaProxyClaims(
        user_id=user_uuid,
        family_id=family_uuid,
        session_id=session_uuid,
        role="admin",
        token_version=tv,
        jti=str(jti_uuid),
        exp=exp_raw,
    )


async def store_grafana_proxy_session(
    redis_client: Redis | None,
    *,
    jti: str,
    family_id: uuid.UUID,
    session_id: uuid.UUID,
    ttl_seconds: int,
) -> None:
    """Persist active Grafana proxy session state in Redis (fail closed on Redis failure)."""
    if redis_client is None:
        raise AuthServiceUnavailableError("Grafana session revocation store unavailable.")

    active_key = f"auth:grafana:session:{jti}"
    sid_set_key = f"auth:grafana:sid:{session_id}"
    fid_set_key = f"auth:grafana:fid:{family_id}"
    binding = f"{family_id}:{session_id}"

    try:
        await redis_client.setex(active_key, ttl_seconds, binding)
        await redis_client.sadd(sid_set_key, jti)
        await redis_client.expire(sid_set_key, ttl_seconds)
        await redis_client.sadd(fid_set_key, jti)
        await redis_client.expire(fid_set_key, ttl_seconds)
    except RedisError as exc:
        logger.error("Failed storing Grafana proxy session in Redis (%s)", type(exc).__name__)
        raise AuthServiceUnavailableError("Grafana session store unavailable.") from exc


async def revoke_grafana_proxy_jti(
    redis_client: Redis | None,
    *,
    jti: str,
    ttl_seconds: int = 3600,
) -> bool:
    """Mark a specific Grafana proxy jti revoked and remove its active Redis key."""
    if redis_client is None:
        return False
    try:
        await redis_client.setex(f"auth:revoked:grafana:{jti}", max(60, int(ttl_seconds)), "1")
        await redis_client.delete(f"auth:grafana:session:{jti}")
        return True
    except RedisError as exc:
        logger.error("Failed revoking Grafana proxy jti (%s)", type(exc).__name__)
        return False


async def revoke_grafana_proxy_sessions_for_auth(
    redis_client: Redis | None,
    *,
    session_id: uuid.UUID | None = None,
    family_id: uuid.UUID | None = None,
    ttl_seconds: int = 3600,
) -> None:
    """Revoke all Grafana proxy sessions bound to a logged-out session or family."""
    if (
        redis_client is None
        or not hasattr(redis_client, "smembers")
        or not hasattr(redis_client, "delete")
    ):
        return
    try:
        jtis: set[str] = set()
        if session_id is not None:
            sid_members = await redis_client.smembers(f"auth:grafana:sid:{session_id}")
            for raw in sid_members:
                jtis.add(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
        if family_id is not None:
            fid_members = await redis_client.smembers(f"auth:grafana:fid:{family_id}")
            for raw in fid_members:
                jtis.add(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
        for jti in jtis:
            await redis_client.setex(f"auth:revoked:grafana:{jti}", max(60, int(ttl_seconds)), "1")
            await redis_client.delete(f"auth:grafana:session:{jti}")
        if session_id is not None:
            await redis_client.delete(f"auth:grafana:sid:{session_id}")
        if family_id is not None:
            await redis_client.delete(f"auth:grafana:fid:{family_id}")
    except RedisError as exc:
        logger.error("Failed revoking Grafana proxy sessions (%s)", type(exc).__name__)


async def validate_grafana_proxy_session(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    raw_cookie: str,
    settings: Settings,
) -> User:
    """Fail-closed validation of Grafana proxy cookie against crypto, Redis, and PostgreSQL."""
    claims = decode_grafana_proxy_token(raw_cookie, settings)

    if redis_client is None:
        raise AuthServiceUnavailableError("Grafana session revocation store unavailable.")

    revoked_key = f"auth:revoked:grafana:{claims.jti}"
    active_key = f"auth:grafana:session:{claims.jti}"
    expected_binding = f"{claims.family_id}:{claims.session_id}"
    try:
        if await redis_client.exists(revoked_key):
            raise AuthenticationError("Grafana proxy session has been revoked.")
        stored = await redis_client.get(active_key)
    except RedisError as exc:
        logger.error("Grafana proxy Redis check failed (%s)", type(exc).__name__)
        raise AuthServiceUnavailableError("Grafana session verification unavailable.") from exc

    if stored is None:
        raise AuthenticationError("Grafana proxy session is missing or revoked.")
    stored_str = stored.decode("utf-8") if isinstance(stored, bytes) else str(stored)
    if stored_str != expected_binding:
        raise AuthenticationError("Grafana proxy session binding mismatch.")

    now = datetime.now(timezone.utc)
    try:
        user = (
            await db.execute(select(User).where(User.id == claims.user_id))
        ).scalar_one_or_none()
        active_family_session = (
            await db.execute(
                select(RefreshSession.id)
                .where(
                    RefreshSession.user_id == claims.user_id,
                    RefreshSession.family_id == claims.family_id,
                    RefreshSession.revoked_at.is_(None),
                    RefreshSession.expires_at > now,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        logger.error("Grafana proxy database check failed (%s)", type(exc).__name__)
        raise AuthServiceUnavailableError(
            "Grafana administrator status verification unavailable."
        ) from exc

    if user is None or not user.is_active or user.is_locked:
        raise GrafanaForbiddenError("Administrator account is inactive or locked.")
    if user.locked_until is not None and user.locked_until > now:
        raise GrafanaForbiddenError("Administrator account is in temporary cooldown.")
    if user.role != "admin":
        raise GrafanaForbiddenError("Administrator privileges have been revoked.")
    if user.token_version != claims.token_version:
        raise AuthenticationError("Grafana proxy session invalidated by token_version change.")
    if active_family_session is None:
        raise AuthenticationError("Parent campus login session has ended or been revoked.")

    return user
