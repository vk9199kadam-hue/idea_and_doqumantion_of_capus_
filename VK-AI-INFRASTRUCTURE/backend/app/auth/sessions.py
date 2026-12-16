"""Durable PostgreSQL refresh sessions, atomic rotation, reuse detection, and sid validation."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import secrets
import uuid
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import write_audit_log
from app.auth.jwt import (
    AccessTokenClaims,
    JWTValidationError,
    create_access_token,
    decode_access_token,
)
from app.core.config import Settings
from app.models.auth import RefreshSession, User

logger = logging.getLogger(__name__)


class AuthenticationError(Exception):
    """Raised when authentication credentials, token, or session are invalid/revoked."""


class RefreshReuseDetectedError(AuthenticationError):
    """Raised when an already-revoked refresh token is replayed (family compromised)."""


class AuthServiceUnavailableError(Exception):
    """Raised when Redis or PostgreSQL cannot verify session/revocation state (fail closed)."""


@dataclass(frozen=True)
class TokenPairResult:
    """Newly minted access JWT and opaque refresh token tied to a durable session row."""

    access_token: str
    refresh_token: str
    expires_in: int
    session_id: uuid.UUID
    family_id: uuid.UUID
    user: User


@dataclass(frozen=True)
class AuthenticatedContext:
    """Verified identity + session context bound to protected requests."""

    user: User
    session: RefreshSession
    claims: AccessTokenClaims


def generate_refresh_token() -> tuple[str, str]:
    """Return (raw_opaque_token, sha256_hex_digest)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_refresh_token(raw)


def hash_refresh_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest of an opaque refresh token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


async def blacklist_access_jti(
    redis_client: Redis | None,
    *,
    jti: str,
    exp_timestamp: int,
) -> bool:
    """Store revoked access token JTI in Redis until expiry; returns False on Redis failure."""
    if redis_client is None:
        return False
    remaining = max(1, int(exp_timestamp - datetime.now(timezone.utc).timestamp()))
    key = f"auth:revoked:jti:{jti}"
    try:
        await redis_client.setex(key, remaining, "1")
        return True
    except RedisError as exc:
        logger.error("Failed to blacklist JTI in Redis (%s)", type(exc).__name__)
        return False


async def is_access_jti_revoked(
    redis_client: Redis | None,
    *,
    jti: str,
    settings: Settings,
) -> bool:
    """Check Redis revocation blacklist; fails closed (503) if Redis unreachable."""
    key = f"auth:revoked:jti:{jti}"
    if redis_client is None:
        if settings.auth_revocation_fail_closed:
            raise AuthServiceUnavailableError("Session revocation store unavailable.")
        return False
    try:
        return bool(await redis_client.exists(key))
    except RedisError as exc:
        logger.error("Redis revocation check failed (%s)", type(exc).__name__)
        if settings.auth_revocation_fail_closed:
            raise AuthServiceUnavailableError("Session revocation check failed.") from exc
        return False


async def create_login_session(
    db: AsyncSession,
    *,
    user: User,
    ip_address: str | None,
    user_agent: str | None,
    request_id: str | None,
    settings: Settings,
) -> TokenPairResult:
    """Create a durable refresh_sessions row and mint the bound access JWT."""
    now = datetime.now(timezone.utc)
    raw_refresh, refresh_hash = generate_refresh_token()
    session_id = uuid.uuid4()
    family_id = uuid.uuid4()
    expires_at = now + timedelta(days=int(settings.refresh_token_expire_days))

    session = RefreshSession(
        id=session_id,
        user_id=user.id,
        token_hash=refresh_hash,
        family_id=family_id,
        ip_address=ip_address[:64] if ip_address else None,
        user_agent=user_agent[:256] if user_agent else None,
        expires_at=expires_at,
    )
    db.add(session)
    user.last_login_at = now
    user.failed_login_attempts = 0
    user.locked_until = None

    await write_audit_log(
        db,
        event_type="login_success",
        outcome="success",
        actor_user_id=user.id,
        target_user_id=user.id,
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        details={"role": user.role, "session_id": str(session_id)},
    )
    await db.commit()
    await db.refresh(user)

    access_token, _jti, expires_in = create_access_token(
        user_id=user.id,
        session_id=session_id,
        role=user.role,
        token_version=user.token_version,
        settings=settings,
    )
    return TokenPairResult(
        access_token=access_token,
        refresh_token=raw_refresh,
        expires_in=expires_in,
        session_id=session_id,
        family_id=family_id,
        user=user,
    )


async def rotate_refresh_session(
    db: AsyncSession,
    *,
    raw_refresh_token: str,
    ip_address: str | None,
    user_agent: str | None,
    request_id: str | None,
    settings: Settings,
) -> TokenPairResult:
    """Atomically validate and rotate refresh token with FOR UPDATE reuse protection."""
    if not raw_refresh_token or not raw_refresh_token.strip():
        raise AuthenticationError("Missing refresh token.")

    token_hash = hash_refresh_token(raw_refresh_token.strip())
    now = datetime.now(timezone.utc)

    stmt = (
        select(RefreshSession)
        .where(RefreshSession.token_hash == token_hash)
        .with_for_update()
    )
    session = (await db.execute(stmt)).scalar_one_or_none()
    if session is None:
        raise AuthenticationError("Invalid refresh session.")

    if session.revoked_at is not None:
        # Token replay / reuse detected: lock user and revoke entire family inside committed tx.
        user = (
            await db.execute(
                select(User).where(User.id == session.user_id).with_for_update()
            )
        ).scalar_one_or_none()

        await db.execute(
            update(RefreshSession)
            .where(
                RefreshSession.family_id == session.family_id,
                RefreshSession.revoked_at.is_(None),
            )
            .values(revoked_at=now, revocation_reason="refresh_reuse_detected")
        )
        if user is not None:
            user.token_version += 1

        await write_audit_log(
            db,
            event_type="refresh_reuse_detected",
            outcome="blocked",
            actor_user_id=session.user_id,
            target_user_id=session.user_id,
            ip_address=ip_address,
            user_agent=user_agent,
            request_id=request_id,
            details={"family_id": str(session.family_id), "replayed_session_id": str(session.id)},
        )
        await db.commit()
        raise RefreshReuseDetectedError("Refresh token reuse detected; session family revoked.")

    if session.expires_at <= now:
        session.revoked_at = now
        session.revocation_reason = "expired"
        await db.commit()
        raise AuthenticationError("Refresh session expired.")

    user = (
        await db.execute(select(User).where(User.id == session.user_id).with_for_update())
    ).scalar_one_or_none()
    if (
        user is None
        or not user.is_active
        or user.is_locked
        or (user.locked_until is not None and user.locked_until > now)
    ):
        session.revoked_at = now
        session.revocation_reason = "user_inactive_or_locked"
        await db.commit()
        raise AuthenticationError("User account is inactive or locked.")

    new_raw_refresh, new_hash = generate_refresh_token()
    new_session_id = uuid.uuid4()
    new_expires_at = now + timedelta(days=int(settings.refresh_token_expire_days))

    child = RefreshSession(
        id=new_session_id,
        user_id=user.id,
        token_hash=new_hash,
        family_id=session.family_id,
        parent_session_id=session.id,
        ip_address=ip_address[:64] if ip_address else None,
        user_agent=user_agent[:256] if user_agent else None,
        expires_at=new_expires_at,
    )
    db.add(child)
    await db.flush()

    session.revoked_at = now
    session.revocation_reason = "rotated"
    session.replaced_by_session_id = new_session_id

    await write_audit_log(
        db,
        event_type="token_refreshed",
        outcome="success",
        actor_user_id=user.id,
        target_user_id=user.id,
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        details={"old_session_id": str(session.id), "new_session_id": str(new_session_id)},
    )
    await db.commit()
    await db.refresh(user)

    access_token, _jti, expires_in = create_access_token(
        user_id=user.id,
        session_id=new_session_id,
        role=user.role,
        token_version=user.token_version,
        settings=settings,
    )
    return TokenPairResult(
        access_token=access_token,
        refresh_token=new_raw_refresh,
        expires_in=expires_in,
        session_id=new_session_id,
        family_id=session.family_id,
        user=user,
    )


async def validate_access_token_session(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    token: str,
    settings: Settings,
) -> AuthenticatedContext:
    """Validate access JWT, Redis jti blacklist, user status/tv, and DB sid session state."""
    try:
        claims = decode_access_token(token, settings)
    except JWTValidationError as exc:
        raise AuthenticationError(str(exc)) from exc

    if await is_access_jti_revoked(redis_client, jti=claims.jti, settings=settings):
        raise AuthenticationError("Access token has been revoked.")

    now = datetime.now(timezone.utc)
    try:
        user = (
            await db.execute(select(User).where(User.id == claims.user_id))
        ).scalar_one_or_none()
        session = (
            await db.execute(select(RefreshSession).where(RefreshSession.id == claims.session_id))
        ).scalar_one_or_none()
    except SQLAlchemyError as exc:
        logger.error("Database session lookup failed (%s)", type(exc).__name__)
        raise AuthServiceUnavailableError("Authentication session verification unavailable.") from exc

    if user is None or not user.is_active or user.is_locked:
        raise AuthenticationError("Account is inactive or locked.")
    if user.locked_until is not None and user.locked_until > now:
        raise AuthenticationError("Account is in temporary cooldown.")
    if user.token_version != claims.token_version or user.role != claims.role:
        raise AuthenticationError("Token version or role is no longer valid.")

    if session is None or session.user_id != user.id:
        raise AuthenticationError("Session record not found for user.")
    if session.revoked_at is not None or session.expires_at <= now:
        raise AuthenticationError("Session has expired or been revoked.")

    return AuthenticatedContext(user=user, session=session, claims=claims)


async def revoke_single_session(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    session_id: uuid.UUID | None,
    raw_refresh_token: str | None,
    access_claims: AccessTokenClaims | None,
    ip_address: str | None,
    user_agent: str | None,
    request_id: str | None,
) -> None:
    """Revoke exactly one session without incrementing global user token_version."""
    now = datetime.now(timezone.utc)
    target_session: RefreshSession | None = None

    if session_id is not None:
        target_session = (
            await db.execute(
                select(RefreshSession).where(RefreshSession.id == session_id).with_for_update()
            )
        ).scalar_one_or_none()
    elif raw_refresh_token:
        target_session = (
            await db.execute(
                select(RefreshSession)
                .where(RefreshSession.token_hash == hash_refresh_token(raw_refresh_token.strip()))
                .with_for_update()
            )
        ).scalar_one_or_none()

    actor_id = access_claims.user_id if access_claims else None
    if target_session is not None:
        if actor_id is None:
            actor_id = target_session.user_id
        if target_session.revoked_at is None:
            target_session.revoked_at = now
            target_session.revocation_reason = "logout"

    await write_audit_log(
        db,
        event_type="logout",
        outcome="success",
        actor_user_id=actor_id,
        target_user_id=actor_id,
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        details={"session_id": str(target_session.id) if target_session else None},
    )
    await db.commit()

    if access_claims is not None:
        await blacklist_access_jti(
            redis_client,
            jti=access_claims.jti,
            exp_timestamp=access_claims.exp,
        )
    from app.auth.grafana_proxy import revoke_grafana_proxy_sessions_for_auth

    await revoke_grafana_proxy_sessions_for_auth(
        redis_client,
        session_id=target_session.id if target_session is not None else session_id,
        family_id=target_session.family_id if target_session is not None else None,
    )


async def revoke_all_user_sessions(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    user: User,
    access_claims: AccessTokenClaims | None,
    reason: str,
    event_type: str,
    actor_user_id: uuid.UUID | None,
    ip_address: str | None,
    user_agent: str | None,
    request_id: str | None,
) -> int:
    """Revoke every active session for user and bump global token_version transactionally."""
    now = datetime.now(timezone.utc)
    res = await db.execute(
        update(RefreshSession)
        .where(RefreshSession.user_id == user.id, RefreshSession.revoked_at.is_(None))
        .values(revoked_at=now, revocation_reason=reason)
    )
    user.token_version += 1
    revoked_count = int(res.rowcount or 0)

    await write_audit_log(
        db,
        event_type=event_type,
        outcome="success",
        actor_user_id=actor_user_id or user.id,
        target_user_id=user.id,
        ip_address=ip_address,
        user_agent=user_agent,
        request_id=request_id,
        details={"revoked_sessions": revoked_count, "reason": reason},
    )
    await db.commit()

    if access_claims is not None:
        await blacklist_access_jti(
            redis_client,
            jti=access_claims.jti,
            exp_timestamp=access_claims.exp,
        )
        from app.auth.grafana_proxy import revoke_grafana_proxy_sessions_for_auth

        await revoke_grafana_proxy_sessions_for_auth(
            redis_client,
            session_id=access_claims.session_id,
        )
    return revoked_count
