"""Personal Tier 2 API key lifecycle endpoints for authenticated campus users (Phase 5.5)."""

from datetime import datetime, timedelta, timezone
import uuid
from fastapi import APIRouter, Body, Depends, Query, Request, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.api_keys import (
    ApiKeyConfigError,
    ApiKeyPersistenceError,
    persist_generated_api_key,
)
from app.auth.audit import write_audit_log
from app.auth.dependencies import (
    Step4APIError,
    get_allowed_models_for_user,
    get_current_context,
)
from app.auth.rate_limit import resolve_client_ip
from app.auth.sessions import AuthenticatedContext
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.api_keys import ApiKey, ApiKeyStatus, ApiKeyTier
from app.models.auth import User
from app.services.model_registry import filter_caller_models, resolve_callable_models_context
from app.schemas.api_keys import (
    DEFAULT_TIER2_EXPIRY_DAYS,
    MAX_TIER2_ACTIVE_KEYS_PER_USER,
    MAX_TIER2_EXPIRY_DAYS,
    UserApiKeyCreateResponse,
    UserApiKeyItemResponse,
    UserApiKeyPageResponse,
    UserCreateTier2ApiKeyRequest,
    UserRevokeApiKeyRequest,
)

router = APIRouter(prefix="/api/v1/user/api-keys", tags=["user-api-keys"])
_ELIGIBLE_TIER2_ROLES = frozenset({"student", "teacher", "admin"})


async def _require_user_portal_jwt(
    request: Request,
    ctx: AuthenticatedContext = Depends(get_current_context),
) -> AuthenticatedContext:
    """Enforce Step 4 Bearer JWT and eligible campus roles; reject API-key headers."""
    if request.headers.get("x-api-key") is not None:
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="conflicting_credentials",
            message="API keys are not permitted on personal key-management endpoints.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if ctx.user.role not in _ELIGIBLE_TIER2_ROLES:
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="forbidden",
            message="Your account role is not permitted to manage personal API keys.",
        )
    return ctx


def _resolve_effective_status(record: ApiKey, now: datetime) -> tuple[str, bool]:
    is_expired = (
        record.status == ApiKeyStatus.ACTIVE.value
        and record.expires_at is not None
        and record.expires_at <= now
    )
    effective_status = "expired" if is_expired else record.status
    return effective_status, is_expired


def _compute_tier2_effective_models(
    record: ApiKey,
    user: User,
    settings: Settings,
    *,
    role_allowed_override: set[str] | list[str] | None = None,
) -> list[str]:
    role_allowed = (
        set(role_allowed_override)
        if role_allowed_override is not None
        else set(get_allowed_models_for_user(user, settings))
    )
    if record.allowed_models is None:
        return sorted(role_allowed)
    return sorted(m for m in record.allowed_models if m in role_allowed and m != "*")


def _to_user_api_key_item(
    record: ApiKey,
    owner: User,
    settings: Settings,
    *,
    now: datetime | None = None,
    role_allowed_override: set[str] | list[str] | None = None,
) -> UserApiKeyItemResponse:
    ts = now or datetime.now(timezone.utc)
    effective_status, is_expired = _resolve_effective_status(record, ts)
    if record.owner_user_id is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="api_key_not_found",
            message="API key not found.",
        )
    return UserApiKeyItemResponse(
        id=record.id,
        key_prefix=record.key_prefix,
        tier=ApiKeyTier(record.tier),
        status=ApiKeyStatus(record.status),
        effective_status=effective_status,
        is_expired=is_expired,
        hmac_key_version=record.hmac_key_version,
        owner_user_id=record.owner_user_id,
        name=record.name,
        description=record.description,
        allowed_models=list(record.allowed_models) if record.allowed_models is not None else None,
        effective_allowed_models=_compute_tier2_effective_models(
            record, owner, settings, role_allowed_override=role_allowed_override
        ),
        expires_at=record.expires_at,
        last_used_at=record.last_used_at,
        revoked_at=record.revoked_at,
        revocation_reason=record.revocation_reason,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _validate_tier2_allowed_models(
    requested_models: list[str] | None,
    user: User,
    settings: Settings,
    *,
    deployed_override: set[str] | tuple[str, ...] | None = None,
    role_allowed_override: set[str] | list[str] | None = None,
) -> list[str] | None:
    if requested_models is None:
        return None
    if len(requested_models) == 0:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="validation_error",
            message="allowed_models cannot be an empty list; omit it or pass null to use your role policy.",
        )

    deployed = (
        set(deployed_override)
        if deployed_override is not None
        else set(settings.parsed_allowed_gateway_models)
    )
    role_allowed = (
        set(role_allowed_override)
        if role_allowed_override is not None
        else set(get_allowed_models_for_user(user, settings))
    )
    normalized: list[str] = []
    seen: set[str] = set()
    for raw_model in requested_models:
        model = raw_model.strip()
        if not model or model == "*" or model not in deployed:
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="invalid_model",
                message=f"Model '{model or raw_model}' is not permitted in the deployment allowlist.",
            )
        if model not in role_allowed:
            raise Step4APIError(
                status_code=status.HTTP_403_FORBIDDEN,
                error_type="model_forbidden",
                message=f"Your role ('{user.role}') is not authorized to allow model '{model}'.",
            )
        if model not in seen:
            seen.add(model)
            normalized.append(model)
    return normalized


def _resolve_tier2_expiry(
    body: UserCreateTier2ApiKeyRequest, now: datetime
) -> datetime:
    if body.expires_in_days is not None and body.expires_at is not None:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="invalid_expiry",
            message="Specify either expires_in_days or expires_at, not both.",
        )
    if body.expires_in_days is not None:
        return now + timedelta(days=int(body.expires_in_days))
    if body.expires_at is not None:
        if body.expires_at <= now:
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="invalid_expiry",
                message="expires_at must be strictly in the future.",
            )
        if body.expires_at > now + timedelta(days=MAX_TIER2_EXPIRY_DAYS):
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="invalid_expiry",
                message=f"Personal API key expiry cannot exceed {MAX_TIER2_EXPIRY_DAYS} days.",
            )
        return body.expires_at
    return now + timedelta(days=DEFAULT_TIER2_EXPIRY_DAYS)


@router.post(
    "",
    response_model=UserApiKeyCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_personal_api_key(
    body: UserCreateTier2ApiKeyRequest,
    request: Request,
    ctx: AuthenticatedContext = Depends(_require_user_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> UserApiKeyCreateResponse:
    """Create a personal Tier 2 API key under user-row locking (max 10 active, default 90d expiry)."""
    now = datetime.now(timezone.utc)
    deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
    role_allowed = filter_caller_models(
        user=ctx.user,
        deployed_aliases=deployed_aliases,
        student_restricted_aliases=restricted_aliases,
        key_allowed_models=None,
    )
    allowed_models = _validate_tier2_allowed_models(
        body.allowed_models,
        ctx.user,
        settings,
        deployed_override=deployed_aliases,
        role_allowed_override=role_allowed,
    )
    expires_at = _resolve_tier2_expiry(body, now)

    # Serialize concurrent creations per owner to strictly enforce MAX_TIER2_ACTIVE_KEYS_PER_USER.
    locked_owner = (
        await db.execute(select(User).where(User.id == ctx.user.id).with_for_update())
    ).scalar_one_or_none()
    if locked_owner is None or not locked_owner.is_active or locked_owner.is_locked:
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message="Account is not active.",
        )

    active_count = int(
        (
            await db.execute(
                select(func.count(ApiKey.id)).where(
                    ApiKey.owner_user_id == ctx.user.id,
                    ApiKey.tier == ApiKeyTier.TIER2.value,
                    ApiKey.status == ApiKeyStatus.ACTIVE.value,
                    or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
                )
            )
        ).scalar_one()
        or 0
    )
    if active_count >= MAX_TIER2_ACTIVE_KEYS_PER_USER:
        raise Step4APIError(
            status_code=status.HTTP_409_CONFLICT,
            error_type="max_active_api_keys_exceeded",
            message=(
                f"Maximum limit of {MAX_TIER2_ACTIVE_KEYS_PER_USER} active personal API keys reached."
            ),
        )

    try:
        record, raw_key = await persist_generated_api_key(
            db,
            tier=ApiKeyTier.TIER2,
            name=body.name,
            owner_user_id=ctx.user.id,
            description=body.description,
            allowed_models=allowed_models,
            created_by_user_id=ctx.user.id,
            expires_at=expires_at,
            settings=settings,
        )
    except ApiKeyConfigError:
        await db.rollback()
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="api_key_config_unavailable",
            message="API key cryptographic configuration is unavailable.",
        ) from None
    except ApiKeyPersistenceError:
        await db.rollback()
        raise Step4APIError(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            error_type="api_key_persistence_error",
            message="Unable to persist API key.",
        ) from None

    await write_audit_log(
        db,
        event_type="api_key_created",
        outcome="success",
        actor_user_id=ctx.user.id,
        target_user_id=ctx.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "key_id": str(record.id),
            "key_prefix": record.key_prefix,
            "tier": record.tier,
            "hmac_key_version": record.hmac_key_version,
        },
    )
    await db.commit()
    await db.refresh(record)

    item = _to_user_api_key_item(
        record, ctx.user, settings, now=now, role_allowed_override=role_allowed
    )
    return UserApiKeyCreateResponse(**item.model_dump(), api_key=raw_key)


@router.get("", response_model=UserApiKeyPageResponse)
async def list_personal_api_keys(
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=20, ge=1, le=100),
    key_status: str | None = Query(default=None, alias="status", max_length=16),
    search: str | None = Query(default=None, max_length=120),
    ctx: AuthenticatedContext = Depends(_require_user_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> UserApiKeyPageResponse:
    """List paginated personal Tier 2 API keys owned strictly by the authenticated user."""
    now = datetime.now(timezone.utc)
    filters = [
        ApiKey.owner_user_id == ctx.user.id,
        ApiKey.tier == ApiKeyTier.TIER2.value,
    ]

    if key_status is not None and key_status.strip():
        cleaned_status = key_status.strip().lower()
        if cleaned_status == "expired":
            filters.append(
                and_(
                    ApiKey.status == ApiKeyStatus.ACTIVE.value,
                    ApiKey.expires_at.is_not(None),
                    ApiKey.expires_at <= now,
                )
            )
        elif cleaned_status == ApiKeyStatus.ACTIVE.value:
            filters.append(
                and_(
                    ApiKey.status == ApiKeyStatus.ACTIVE.value,
                    or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now),
                )
            )
        elif cleaned_status in {ApiKeyStatus.REVOKED.value, ApiKeyStatus.ROTATED.value}:
            filters.append(ApiKey.status == cleaned_status)
        else:
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="validation_error",
                message="Invalid status filter; expected active, revoked, rotated, or expired.",
            )

    if search is not None and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                ApiKey.name.ilike(pattern),
                ApiKey.key_prefix.ilike(pattern),
            )
        )

    total = int(
        (await db.execute(select(func.count(ApiKey.id)).where(*filters))).scalar_one() or 0
    )
    rows = list(
        (
            await db.execute(
                select(ApiKey)
                .where(*filters)
                .order_by(ApiKey.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
    role_allowed = filter_caller_models(
        user=ctx.user,
        deployed_aliases=deployed_aliases,
        student_restricted_aliases=restricted_aliases,
        key_allowed_models=None,
    )
    return UserApiKeyPageResponse(
        items=[
            _to_user_api_key_item(
                r, ctx.user, settings, now=now, role_allowed_override=role_allowed
            )
            for r in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{key_id}", response_model=UserApiKeyItemResponse)
async def get_personal_api_key_detail(
    key_id: uuid.UUID,
    ctx: AuthenticatedContext = Depends(_require_user_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> UserApiKeyItemResponse:
    """Inspect a personal Tier 2 key owned by the caller; return 404 for others or missing keys."""
    record = (
        await db.execute(
            select(ApiKey).where(
                ApiKey.id == key_id,
                ApiKey.owner_user_id == ctx.user.id,
                ApiKey.tier == ApiKeyTier.TIER2.value,
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="api_key_not_found",
            message="API key not found.",
        )
    deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
    role_allowed = filter_caller_models(
        user=ctx.user,
        deployed_aliases=deployed_aliases,
        student_restricted_aliases=restricted_aliases,
        key_allowed_models=None,
    )
    return _to_user_api_key_item(
        record, ctx.user, settings, role_allowed_override=role_allowed
    )


@router.post("/{key_id}/revoke", response_model=UserApiKeyItemResponse)
async def revoke_personal_api_key(
    key_id: uuid.UUID,
    request: Request,
    body: UserRevokeApiKeyRequest | None = Body(default=None),
    ctx: AuthenticatedContext = Depends(_require_user_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> UserApiKeyItemResponse:
    """Revoke an owned Tier 2 API key safely under row-level locking while preserving DB history."""
    record = (
        await db.execute(
            select(ApiKey)
            .where(
                ApiKey.id == key_id,
                ApiKey.owner_user_id == ctx.user.id,
                ApiKey.tier == ApiKeyTier.TIER2.value,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if record is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="api_key_not_found",
            message="API key not found.",
        )

    if record.status == ApiKeyStatus.REVOKED.value:
        raise Step4APIError(
            status_code=status.HTTP_409_CONFLICT,
            error_type="api_key_already_revoked",
            message="API key has already been revoked.",
        )
    if record.status == ApiKeyStatus.ROTATED.value:
        raise Step4APIError(
            status_code=status.HTTP_409_CONFLICT,
            error_type="api_key_already_rotated",
            message="Rotated API key cannot be revoked.",
        )

    now = datetime.now(timezone.utc)
    reason = body.reason if body is not None and body.reason else "revoked_by_owner"
    record.status = ApiKeyStatus.REVOKED.value
    record.revoked_at = now
    record.revoked_by_user_id = ctx.user.id
    record.revocation_reason = reason

    await write_audit_log(
        db,
        event_type="api_key_revoked",
        outcome="success",
        actor_user_id=ctx.user.id,
        target_user_id=ctx.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "key_id": str(record.id),
            "key_prefix": record.key_prefix,
            "tier": record.tier,
            "reason": reason,
        },
    )
    await db.commit()
    await db.refresh(record)
    deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
    role_allowed = filter_caller_models(
        user=ctx.user,
        deployed_aliases=deployed_aliases,
        student_restricted_aliases=restricted_aliases,
        key_allowed_models=None,
    )
    return _to_user_api_key_item(
        record, ctx.user, settings, now=now, role_allowed_override=role_allowed
    )
