"""Administrator-only Tier 1 API key lifecycle endpoints (Phase 5.4)."""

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
from app.auth.dependencies import Step4APIError, get_current_context
from app.auth.rate_limit import resolve_client_ip
from app.auth.sessions import AuthenticatedContext
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.api_keys import ApiKey, ApiKeyStatus, ApiKeyTier
from app.services.model_registry import resolve_callable_models_context
from app.schemas.api_keys import (
    MAX_TIER1_EXPIRY_DAYS,
    AdminApiKeyCreateResponse,
    AdminApiKeyItemResponse,
    AdminApiKeyPageResponse,
    AdminCreateTier1ApiKeyRequest,
    AdminRevokeApiKeyRequest,
)

router = APIRouter(prefix="/api/v1/admin/api-keys", tags=["admin-api-keys"])


async def _require_admin_portal_jwt(
    request: Request,
    ctx: AuthenticatedContext = Depends(get_current_context),
) -> AuthenticatedContext:
    """Enforce Step 4 admin Bearer JWT exclusively; reject any X-API-Key header usage."""
    if request.headers.get("x-api-key") is not None:
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="conflicting_credentials",
            message="API keys are not permitted on administrative key-management endpoints.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if ctx.user.role != "admin":
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="forbidden",
            message="You do not have permission to access this resource.",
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


def _compute_effective_models(
    record: ApiKey,
    settings: Settings,
    *,
    deployed_override: set[str] | tuple[str, ...] | None = None,
) -> list[str]:
    deployed = (
        set(deployed_override)
        if deployed_override is not None
        else set(settings.parsed_allowed_gateway_models)
    )
    if record.allowed_models is None:
        return sorted(deployed)
    return sorted(m for m in record.allowed_models if m in deployed and m != "*")


def _to_admin_api_key_item(
    record: ApiKey,
    settings: Settings,
    *,
    now: datetime | None = None,
    deployed_override: set[str] | tuple[str, ...] | None = None,
) -> AdminApiKeyItemResponse:
    ts = now or datetime.now(timezone.utc)
    effective_status, is_expired = _resolve_effective_status(record, ts)
    return AdminApiKeyItemResponse(
        id=record.id,
        key_prefix=record.key_prefix,
        tier=ApiKeyTier(record.tier),
        status=ApiKeyStatus(record.status),
        effective_status=effective_status,
        is_expired=is_expired,
        hmac_key_version=record.hmac_key_version,
        service_name=record.service_name,
        owner_user_id=record.owner_user_id,
        name=record.name,
        description=record.description,
        allowed_models=list(record.allowed_models) if record.allowed_models is not None else None,
        effective_allowed_models=_compute_effective_models(
            record, settings, deployed_override=deployed_override
        ),
        created_by_user_id=record.created_by_user_id,
        revoked_by_user_id=record.revoked_by_user_id,
        rotated_from_key_id=record.rotated_from_key_id,
        replaced_by_key_id=record.replaced_by_key_id,
        expires_at=record.expires_at,
        last_used_at=record.last_used_at,
        revoked_at=record.revoked_at,
        revocation_reason=record.revocation_reason,
        created_at=record.created_at,
        updated_at=record.updated_at,
    )


def _validate_tier1_allowed_models(
    requested_models: list[str] | None,
    settings: Settings,
    *,
    deployed_override: set[str] | tuple[str, ...] | None = None,
) -> list[str] | None:
    if requested_models is None:
        return None
    if len(requested_models) == 0:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="validation_error",
            message="allowed_models cannot be an empty list; omit it or pass null for the deployment allowlist.",
        )
    deployed = (
        set(deployed_override)
        if deployed_override is not None
        else set(settings.parsed_allowed_gateway_models)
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
        if model not in seen:
            seen.add(model)
            normalized.append(model)
    return normalized


def _resolve_tier1_expiry(
    body: AdminCreateTier1ApiKeyRequest, now: datetime
) -> datetime | None:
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
        if body.expires_at > now + timedelta(days=MAX_TIER1_EXPIRY_DAYS):
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="invalid_expiry",
                message=f"expires_at cannot exceed {MAX_TIER1_EXPIRY_DAYS} days from now.",
            )
        return body.expires_at
    return None


@router.post(
    "/tier1",
    response_model=AdminApiKeyCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_tier1_api_key(
    body: AdminCreateTier1ApiKeyRequest,
    request: Request,
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AdminApiKeyCreateResponse:
    """Create a Tier 1 service API key and return its raw secret exactly once."""
    now = datetime.now(timezone.utc)
    deployed_aliases, _, _ = await resolve_callable_models_context(db, settings)
    allowed_models = _validate_tier1_allowed_models(
        body.allowed_models, settings, deployed_override=deployed_aliases
    )
    expires_at = _resolve_tier1_expiry(body, now)

    try:
        record, raw_key = await persist_generated_api_key(
            db,
            tier=ApiKeyTier.TIER1,
            name=body.name,
            service_name=body.service_name,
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
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "key_id": str(record.id),
            "key_prefix": record.key_prefix,
            "tier": record.tier,
            "service_name": record.service_name,
            "hmac_key_version": record.hmac_key_version,
        },
    )
    await db.commit()
    await db.refresh(record)

    item = _to_admin_api_key_item(record, settings, now=now, deployed_override=deployed_aliases)
    return AdminApiKeyCreateResponse(**item.model_dump(), api_key=raw_key)


@router.get("", response_model=AdminApiKeyPageResponse)
async def list_api_keys(
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=20, ge=1, le=100),
    tier: ApiKeyTier | None = Query(default=None),
    key_status: str | None = Query(default=None, alias="status", max_length=16),
    service_name: str | None = Query(default=None, max_length=80),
    search: str | None = Query(default=None, max_length=120),
    _ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AdminApiKeyPageResponse:
    """List sanitized API key metadata with safe parameterized filtering and pagination."""
    now = datetime.now(timezone.utc)
    filters = []

    if tier is not None:
        filters.append(ApiKey.tier == tier.value)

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

    if service_name is not None and service_name.strip():
        filters.append(ApiKey.service_name == service_name.strip())

    if search is not None and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                ApiKey.name.ilike(pattern),
                ApiKey.service_name.ilike(pattern),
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
    deployed_aliases, _, _ = await resolve_callable_models_context(db, settings)
    return AdminApiKeyPageResponse(
        items=[
            _to_admin_api_key_item(r, settings, now=now, deployed_override=deployed_aliases)
            for r in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{key_id}", response_model=AdminApiKeyItemResponse)
async def get_api_key_detail(
    key_id: uuid.UUID,
    _ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AdminApiKeyItemResponse:
    """Inspect metadata for a specific API key without exposing raw secrets or hashes."""
    record = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one_or_none()
    if record is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="api_key_not_found",
            message="API key not found.",
        )
    deployed_aliases, _, _ = await resolve_callable_models_context(db, settings)
    return _to_admin_api_key_item(record, settings, deployed_override=deployed_aliases)


@router.post("/{key_id}/revoke", response_model=AdminApiKeyItemResponse)
async def revoke_api_key(
    key_id: uuid.UUID,
    request: Request,
    body: AdminRevokeApiKeyRequest | None = Body(default=None),
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AdminApiKeyItemResponse:
    """Revoke an active API key safely under row-level locking while preserving audit state."""
    record = (
        await db.execute(select(ApiKey).where(ApiKey.id == key_id).with_for_update())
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
    reason = body.reason if body is not None and body.reason else "revoked_by_admin"
    record.status = ApiKeyStatus.REVOKED.value
    record.revoked_at = now
    record.revoked_by_user_id = ctx.user.id
    record.revocation_reason = reason

    await write_audit_log(
        db,
        event_type="api_key_revoked",
        outcome="success",
        actor_user_id=ctx.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "key_id": str(record.id),
            "key_prefix": record.key_prefix,
            "tier": record.tier,
            "service_name": record.service_name,
            "reason": reason,
        },
    )
    await db.commit()
    await db.refresh(record)
    deployed_aliases, _, _ = await resolve_callable_models_context(db, settings)
    return _to_admin_api_key_item(record, settings, now=now, deployed_override=deployed_aliases)
