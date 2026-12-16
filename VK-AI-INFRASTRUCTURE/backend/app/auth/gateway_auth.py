"""Dual-identity gateway authentication with Redis API-key throttling and hardened audit events."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Literal
import uuid
from fastapi import Depends, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.api_keys import (
    ApiKeyConfigError,
    is_valid_api_key_format,
    lookup_and_verify_api_key,
)
from app.auth.audit import write_audit_log
from app.auth.dependencies import (
    Step4APIError,
    get_allowed_models_for_user,
    get_current_context,
    get_optional_redis,
)
from app.auth.rate_limit import (
    check_api_key_rate_limit,
    record_failed_api_key_attempt,
    resolve_client_ip,
)
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.api_keys import ApiKey, ApiKeyStatus, ApiKeyTier
from app.models.auth import AuditOutcome, User
from app.services.metrics import record_auth_event
from app.services.model_registry import filter_caller_models, resolve_callable_models_context

logger = logging.getLogger(__name__)

_gateway_bearer_scheme = HTTPBearer(auto_error=False)
LAST_USED_THROTTLE_SECONDS = 60


@dataclass(frozen=True)
class GatewayCallerContext:
    """Resolved authenticated caller identity and effective model permissions for inference."""

    auth_method: Literal["jwt", "api_key_tier1", "api_key_tier2"]
    caller_kind: Literal["user", "service"]
    user: User | None
    api_key: ApiKey | None
    actor_user_id: uuid.UUID | None
    target_user_id: uuid.UUID | None
    service_name: str | None
    allowed_models: list[str]


def _invalid_api_key_error() -> Step4APIError:
    """Return a uniform, non-enumerable 401 response for any invalid/revoked/expired API key."""
    return Step4APIError(
        status_code=status.HTTP_401_UNAUTHORIZED,
        error_type="invalid_api_key",
        message="API key is missing, invalid, revoked, or expired.",
    )


def _throttled_api_key_error(retry_after_seconds: int) -> Step4APIError:
    """Return uniform 429 + Retry-After when an IP exceeds invalid API-key attempts."""
    return Step4APIError(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        error_type="rate_limited",
        message="Too many failed API key authentication attempts. Please retry later.",
        headers={"Retry-After": str(max(1, int(retry_after_seconds)))},
    )


def _unavailable_api_key_error() -> Step4APIError:
    """Return sanitized 503 when fail-closed Redis throttling backend cannot be evaluated."""
    return Step4APIError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        error_type="auth_backend_unavailable",
        message="API key security verification is temporarily unavailable.",
    )


def _compute_tier1_allowed_models(record: ApiKey, settings: Settings) -> list[str]:
    deployed = settings.parsed_allowed_gateway_models
    if record.allowed_models is None:
        return sorted(deployed)
    return sorted(m for m in record.allowed_models if m in deployed and m != "*")


def _compute_tier2_allowed_models(
    record: ApiKey, owner: User, settings: Settings
) -> list[str]:
    role_allowed = set(get_allowed_models_for_user(owner, settings))
    if record.allowed_models is None:
        return sorted(role_allowed)
    return sorted(m for m in record.allowed_models if m in role_allowed and m != "*")


async def _record_gateway_auth_audit(
    db: AsyncSession,
    *,
    request: Request,
    settings: Settings,
    client_ip: str,
    event_type: str,
    outcome: AuditOutcome,
    actor_user_id: uuid.UUID | None = None,
    target_user_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Persist one sanitized gateway auth audit row safely without breaking error responses."""
    try:
        async with db.begin_nested():
            await write_audit_log(
                db,
                event_type=event_type,
                outcome=outcome,
                actor_user_id=actor_user_id,
                target_user_id=target_user_id,
                ip_address=client_ip,
                user_agent=request.headers.get("User-Agent"),
                request_id=request.headers.get("X-Request-ID"),
                details=details,
            )
        await db.commit()
    except SQLAlchemyError as exc:
        logger.warning("Gateway auth audit log failed safely (%s).", type(exc).__name__)
        try:
            await db.rollback()
        except SQLAlchemyError:
            pass


async def _touch_api_key_last_used(
    db: AsyncSession, *, key_id: uuid.UUID, now: datetime
) -> None:
    """Throttled, short-lived conditional last_used_at update; never blocks or fails inference."""
    cutoff = now - timedelta(seconds=LAST_USED_THROTTLE_SECONDS)
    stmt = (
        update(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.status == ApiKeyStatus.ACTIVE.value,
            or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < cutoff),
        )
        .values(last_used_at=now)
    )
    try:
        async with db.begin_nested():
            await db.execute(stmt)
        await db.commit()
    except SQLAlchemyError:
        logger.warning("Failed to update API key last_used_at timestamp safely.")
        try:
            await db.rollback()
        except SQLAlchemyError:
            pass


async def _handle_failed_api_key_attempt(
    db: AsyncSession,
    redis_client,
    *,
    request: Request,
    settings: Settings,
    client_ip: str,
    event_type: str,
    outcome: AuditOutcome,
    actor_user_id: uuid.UUID | None = None,
    target_user_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
    raise_error: Step4APIError | None = None,
) -> Step4APIError:
    """Atomically record invalid API-key attempt in Redis, log one audit event, and return error."""
    fail_decision = await record_failed_api_key_attempt(
        redis_client, client_ip=client_ip, settings=settings
    )
    if not fail_decision.allowed:
        if fail_decision.degraded:
            record_auth_event(auth_type="api_key", outcome="unavailable")
            await _record_gateway_auth_audit(
                db,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_unavailable",
                outcome="blocked",
                details={"reason": fail_decision.reason},
            )
            return _unavailable_api_key_error()
        record_auth_event(auth_type="api_key", outcome="throttled")
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_throttled",
            outcome="blocked",
            details={
                "reason": fail_decision.reason,
                "retry_after_seconds": fail_decision.retry_after_seconds,
            },
        )
        return _throttled_api_key_error(fail_decision.retry_after_seconds)

    record_auth_event(
        auth_type="api_key",
        outcome="blocked" if outcome == "blocked" else "failure",
    )
    await _record_gateway_auth_audit(
        db,
        request=request,
        settings=settings,
        client_ip=client_ip,
        event_type=event_type,
        outcome=outcome,
        actor_user_id=actor_user_id,
        target_user_id=target_user_id,
        details=details,
    )
    return raise_error or _invalid_api_key_error()


async def resolve_gateway_caller(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_gateway_bearer_scheme),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> GatewayCallerContext:
    """Authenticate an inference caller via exclusive Bearer JWT or throttled X-API-Key."""
    has_auth_header = request.headers.get("authorization") is not None
    raw_api_key = request.headers.get("x-api-key")
    client_ip = resolve_client_ip(request, settings)
    redis_client = get_optional_redis()

    if has_auth_header and raw_api_key is not None:
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_failed",
            outcome="failure",
            details={"reason": "conflicting_credentials"},
        )
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="conflicting_credentials",
            message="Supply either Authorization Bearer JWT or X-API-Key, not both.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not has_auth_header and raw_api_key is None:
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="gateway_auth_failed",
            outcome="failure",
            details={"reason": "missing_credentials"},
        )
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message="Missing authentication credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Path A: Step 4 Bearer JWT (API keys placed in Authorization Bearer are rejected)
    if has_auth_header:
        if (
            credentials is not None
            and credentials.scheme.lower() == "bearer"
            and credentials.credentials.strip().startswith(("vk-campus-", "vk-user-"))
        ):
            raise await _handle_failed_api_key_attempt(
                db,
                redis_client,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_failed",
                outcome="failure",
                details={"reason": "api_key_in_bearer_not_allowed"},
                raise_error=Step4APIError(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    error_type="unauthorized",
                    message="API keys must be supplied in X-API-Key, not Authorization Bearer.",
                    headers={"WWW-Authenticate": "Bearer"},
                ),
            )

        jwt_ctx = await get_current_context(
            request,
            credentials=credentials,
            db=db,
            settings=settings,
        )
        deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
        return GatewayCallerContext(
            auth_method="jwt",
            caller_kind="user",
            user=jwt_ctx.user,
            api_key=None,
            actor_user_id=jwt_ctx.user.id,
            target_user_id=jwt_ctx.user.id,
            service_name=None,
            allowed_models=filter_caller_models(
                user=jwt_ctx.user,
                deployed_aliases=deployed_aliases,
                student_restricted_aliases=restricted_aliases,
                key_allowed_models=None,
            ),
        )

    # Path B: X-API-Key with pre-check Redis IP brute-force throttling
    return await _authenticate_raw_api_key(
        raw_api_key=raw_api_key or "",
        request=request,
        db=db,
        settings=settings,
        client_ip=client_ip,
        redis_client=redis_client,
    )


async def resolve_openai_compat_caller(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_gateway_bearer_scheme),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> GatewayCallerContext:
    """Authenticate an OpenAI-compatible /v1/* caller using Tier 1 or Tier 2 API keys only.

    Accepts Authorization: Bearer <vk-campus-... | vk-user-...> OR X-API-Key.
    Rejects simultaneous conflicting headers, JWTs, cookie auth, and malformed keys.
    """
    has_auth_header = request.headers.get("authorization") is not None
    raw_x_api_key = request.headers.get("x-api-key")
    client_ip = resolve_client_ip(request, settings)
    redis_client = get_optional_redis()

    if has_auth_header and raw_x_api_key is not None:
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_failed",
            outcome="failure",
            details={"reason": "conflicting_credentials", "surface": "openai_v1"},
        )
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="conflicting_credentials",
            message="Supply either Authorization Bearer API key or X-API-Key, not both.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not has_auth_header and raw_x_api_key is None:
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_failed",
            outcome="failure",
            details={"reason": "missing_credentials", "surface": "openai_v1"},
        )
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="invalid_api_key",
            message="Missing API key credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if has_auth_header:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise await _handle_failed_api_key_attempt(
                db,
                redis_client,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_failed",
                outcome="failure",
                details={"reason": "invalid_auth_scheme", "surface": "openai_v1"},
            )
        candidate_key = credentials.credentials.strip()
        if not candidate_key.startswith(("vk-campus-", "vk-user-")):
            raise await _handle_failed_api_key_attempt(
                db,
                redis_client,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_failed",
                outcome="failure",
                details={"reason": "non_api_key_bearer_rejected", "surface": "openai_v1"},
            )
    else:
        candidate_key = (raw_x_api_key or "").strip()

    return await _authenticate_raw_api_key(
        raw_api_key=candidate_key,
        request=request,
        db=db,
        settings=settings,
        client_ip=client_ip,
        redis_client=redis_client,
    )


async def _authenticate_raw_api_key(
    *,
    raw_api_key: str,
    request: Request,
    db: AsyncSession,
    settings: Settings,
    client_ip: str,
    redis_client,
) -> GatewayCallerContext:
    """Shared brute-force-throttled Tier 1 / Tier 2 API key authenticator."""
    pre_limit = await check_api_key_rate_limit(
        redis_client, client_ip=client_ip, settings=settings
    )
    if not pre_limit.allowed:
        if pre_limit.degraded:
            record_auth_event(auth_type="api_key", outcome="unavailable")
            await _record_gateway_auth_audit(
                db,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_unavailable",
                outcome="blocked",
                details={"reason": pre_limit.reason},
            )
            raise _unavailable_api_key_error()
        record_auth_event(auth_type="api_key", outcome="throttled")
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_throttled",
            outcome="blocked",
            details={
                "reason": pre_limit.reason,
                "retry_after_seconds": pre_limit.retry_after_seconds,
            },
        )
        raise _throttled_api_key_error(pre_limit.retry_after_seconds)

    candidate_key = raw_api_key or ""
    if not is_valid_api_key_format(candidate_key):
        raise await _handle_failed_api_key_attempt(
            db,
            redis_client,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_failed",
            outcome="failure",
            details={"reason": "invalid_format"},
        )

    try:
        record = await lookup_and_verify_api_key(db, candidate_key, settings)
    except ApiKeyConfigError:
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_unavailable",
            outcome="blocked",
            details={"reason": "hmac_config_unavailable"},
        )
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="api_key_config_unavailable",
            message="API key authentication service is temporarily unavailable.",
        ) from None

    if record is None:
        raise await _handle_failed_api_key_attempt(
            db,
            redis_client,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_failed",
            outcome="failure",
            details={"reason": "unknown_or_invalid_digest"},
        )

    now = datetime.now(timezone.utc)
    if record.status != ApiKeyStatus.ACTIVE.value:
        raise await _handle_failed_api_key_attempt(
            db,
            redis_client,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_rejected",
            outcome="blocked",
            actor_user_id=record.owner_user_id,
            target_user_id=record.owner_user_id,
            details={
                "reason": f"status_{record.status}",
                "tier": record.tier,
                "key_id": str(record.id),
                "key_prefix": record.key_prefix,
            },
        )

    if record.expires_at is not None and record.expires_at <= now:
        raise await _handle_failed_api_key_attempt(
            db,
            redis_client,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_rejected",
            outcome="blocked",
            actor_user_id=record.owner_user_id,
            target_user_id=record.owner_user_id,
            details={
                "reason": "expired",
                "tier": record.tier,
                "key_id": str(record.id),
                "key_prefix": record.key_prefix,
            },
        )

    if record.tier == ApiKeyTier.TIER1.value:
        if record.owner_user_id is not None or not record.service_name:
            raise await _handle_failed_api_key_attempt(
                db,
                redis_client,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_failed",
                outcome="failure",
                details={"reason": "invalid_tier1_metadata", "key_id": str(record.id)},
            )
        deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
        allowed_models = filter_caller_models(
            user=None,
            deployed_aliases=deployed_aliases,
            student_restricted_aliases=restricted_aliases,
            key_allowed_models=record.allowed_models,
        )
        await _touch_api_key_last_used(db, key_id=record.id, now=now)
        record_auth_event(auth_type="api_key", outcome="success")
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_success",
            outcome="success",
            details={
                "tier": record.tier,
                "key_id": str(record.id),
                "key_prefix": record.key_prefix,
                "service_name": record.service_name,
            },
        )
        return GatewayCallerContext(
            auth_method="api_key_tier1",
            caller_kind="service",
            user=None,
            api_key=record,
            actor_user_id=None,
            target_user_id=None,
            service_name=record.service_name,
            allowed_models=allowed_models,
        )

    if record.tier == ApiKeyTier.TIER2.value:
        if record.owner_user_id is None:
            raise await _handle_failed_api_key_attempt(
                db,
                redis_client,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_failed",
                outcome="failure",
                details={"reason": "invalid_tier2_metadata", "key_id": str(record.id)},
            )
        owner = (
            await db.execute(select(User).where(User.id == record.owner_user_id))
        ).scalar_one_or_none()
        if (
            owner is None
            or not owner.is_active
            or owner.is_locked
            or (owner.locked_until is not None and owner.locked_until > now)
        ):
            raise await _handle_failed_api_key_attempt(
                db,
                redis_client,
                request=request,
                settings=settings,
                client_ip=client_ip,
                event_type="api_key_auth_rejected",
                outcome="blocked",
                actor_user_id=record.owner_user_id,
                target_user_id=record.owner_user_id,
                details={
                    "reason": "owner_inactive_or_locked",
                    "tier": record.tier,
                    "key_id": str(record.id),
                    "key_prefix": record.key_prefix,
                },
            )

        deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
        allowed_models = filter_caller_models(
            user=owner,
            deployed_aliases=deployed_aliases,
            student_restricted_aliases=restricted_aliases,
            key_allowed_models=record.allowed_models,
        )
        await _touch_api_key_last_used(db, key_id=record.id, now=now)
        record_auth_event(auth_type="api_key", outcome="success")
        await _record_gateway_auth_audit(
            db,
            request=request,
            settings=settings,
            client_ip=client_ip,
            event_type="api_key_auth_success",
            outcome="success",
            actor_user_id=owner.id,
            target_user_id=owner.id,
            details={
                "tier": record.tier,
                "key_id": str(record.id),
                "key_prefix": record.key_prefix,
                "role": owner.role,
            },
        )
        return GatewayCallerContext(
            auth_method="api_key_tier2",
            caller_kind="user",
            user=owner,
            api_key=record,
            actor_user_id=owner.id,
            target_user_id=owner.id,
            service_name=None,
            allowed_models=allowed_models,
        )

    raise await _handle_failed_api_key_attempt(
        db,
        redis_client,
        request=request,
        settings=settings,
        client_ip=client_ip,
        event_type="api_key_auth_failed",
        outcome="failure",
        details={"reason": "unsupported_tier", "key_id": str(record.id)},
    )
