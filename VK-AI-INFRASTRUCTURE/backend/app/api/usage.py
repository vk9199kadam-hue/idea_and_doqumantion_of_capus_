"""Authenticated user and personal Tier 2 API key quota usage endpoints (Phase 6.6)."""

from datetime import date, datetime, timezone
import uuid
from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import Step4APIError, get_allowed_models_for_user, get_current_context
from app.auth.gateway_auth import GatewayCallerContext
from app.auth.sessions import AuthenticatedContext
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.api_keys import ApiKey, ApiKeyStatus, ApiKeyTier
from app.models.quotas import UsageLedgerEvent, utc_quota_period
from app.redis.client import get_redis_client
from app.schemas.quotas import (
    ScopeQuotaStatusResponse,
    UserApiKeyUsageResponse,
    UserUsageSummaryResponse,
)
from app.services.quota_engine import ScopeQuotaSnapshot, read_scope_quota_snapshot
from app.services.quota_policy import QuotaPolicyConfigurationError, resolve_caller_quota_scopes

router = APIRouter(prefix="/api/v1/user", tags=["user-usage"])

_ELIGIBLE_ROLES = frozenset({"student", "teacher", "admin"})


async def _require_user_portal_jwt(
    request: Request,
    ctx: AuthenticatedContext = Depends(get_current_context),
) -> AuthenticatedContext:
    """Require Step 4 Bearer JWT and reject X-API-Key usage on user portal endpoints."""
    if request.headers.get("x-api-key") is not None:
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="conflicting_credentials",
            message="API keys are not permitted on personal usage endpoints.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if ctx.user.role not in _ELIGIBLE_ROLES:
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="forbidden",
            message="Your account role is not permitted to inspect usage.",
        )
    return ctx


def _to_scope_quota_response(snap: ScopeQuotaSnapshot) -> ScopeQuotaStatusResponse:
    return ScopeQuotaStatusResponse(
        scope_id=snap.scope_id,
        scope_kind=snap.scope_kind,
        policy_source=snap.policy_source,
        rpm_limit=snap.rpm_limit,
        rpm_used=snap.rpm_used,
        rpm_remaining=snap.rpm_remaining,
        tpm_limit=snap.tpm_limit,
        tpm_used=snap.tpm_used,
        tpm_remaining=snap.tpm_remaining,
        daily_token_limit=snap.daily_limit,
        daily_tokens_used=snap.daily_used,
        daily_tokens_remaining=snap.daily_remaining,
        monthly_token_limit=snap.monthly_limit,
        monthly_tokens_used=snap.monthly_used,
        monthly_tokens_remaining=snap.monthly_remaining,
        max_output_tokens=snap.max_output_tokens,
        quota_day=snap.quota_day,
        quota_month=snap.quota_month,
        rpm_reset_at=snap.rpm_reset_at,
        tpm_reset_at=snap.tpm_reset_at,
        daily_reset_at=snap.daily_reset_at,
        monthly_reset_at=snap.monthly_reset_at,
    )


async def _aggregate_ledger_usage(
    db: AsyncSession,
    *,
    q_day: date,
    q_month: str,
    user_id: uuid.UUID | None = None,
    api_key_id: uuid.UUID | None = None,
) -> dict[str, int]:
    """Query durable PostgreSQL usage_ledger_events totals for today and this UTC month."""
    filters = [UsageLedgerEvent.quota_month == q_month]
    if user_id is not None:
        filters.append(UsageLedgerEvent.user_id == user_id)
    if api_key_id is not None:
        filters.append(UsageLedgerEvent.api_key_id == api_key_id)

    is_today = UsageLedgerEvent.quota_day == q_day
    stmt = select(
        func.coalesce(func.sum(case((is_today, 1), else_=0)), 0).label("today_requests"),
        func.coalesce(func.sum(case((is_today, UsageLedgerEvent.input_tokens), else_=0)), 0).label("today_input"),
        func.coalesce(func.sum(case((is_today, UsageLedgerEvent.output_tokens), else_=0)), 0).label("today_output"),
        func.coalesce(func.sum(case((is_today, UsageLedgerEvent.reasoning_tokens), else_=0)), 0).label("today_reasoning"),
        func.coalesce(func.sum(case((is_today, UsageLedgerEvent.total_tokens), else_=0)), 0).label("today_total"),
        func.count(UsageLedgerEvent.id).label("month_requests"),
        func.coalesce(func.sum(UsageLedgerEvent.input_tokens), 0).label("month_input"),
        func.coalesce(func.sum(UsageLedgerEvent.output_tokens), 0).label("month_output"),
        func.coalesce(func.sum(UsageLedgerEvent.reasoning_tokens), 0).label("month_reasoning"),
        func.coalesce(func.sum(UsageLedgerEvent.total_tokens), 0).label("month_total"),
    ).where(*filters)

    row = (await db.execute(stmt)).one()
    return {
        "today_requests": int(row.today_requests or 0),
        "today_input_tokens": int(row.today_input or 0),
        "today_output_tokens": int(row.today_output or 0),
        "today_reasoning_tokens": int(row.today_reasoning or 0),
        "today_total_tokens": int(row.today_total or 0),
        "month_requests": int(row.month_requests or 0),
        "month_input_tokens": int(row.month_input or 0),
        "month_output_tokens": int(row.month_output or 0),
        "month_reasoning_tokens": int(row.month_reasoning or 0),
        "month_total_tokens": int(row.month_total or 0),
    }


@router.get("/usage", response_model=UserUsageSummaryResponse)
async def get_user_usage(
    ctx: AuthenticatedContext = Depends(_require_user_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> UserUsageSummaryResponse:
    """Return the signed-in user's live quota state and PostgreSQL ledger totals."""
    now = datetime.now(timezone.utc)
    q_day_date, q_month = utc_quota_period(now)
    allowed_models = get_allowed_models_for_user(ctx.user, settings)
    caller_ctx = GatewayCallerContext(
        auth_method="jwt",
        caller_kind="user",
        user=ctx.user,
        api_key=None,
        actor_user_id=ctx.user.id,
        target_user_id=ctx.user.id,
        service_name=None,
        allowed_models=allowed_models,
    )
    try:
        scopes = await resolve_caller_quota_scopes(caller_ctx, db=db, settings=settings)
    except QuotaPolicyConfigurationError as exc:
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="quota_policy_unavailable",
            message=str(exc),
        ) from exc

    snap = await read_scope_quota_snapshot(get_redis_client(), scope=scopes[0], now=now)
    ledger = await _aggregate_ledger_usage(
        db,
        q_day=q_day_date,
        q_month=q_month,
        user_id=ctx.user.id,
    )
    return UserUsageSummaryResponse(
        user_id=ctx.user.id,
        role=ctx.user.role,
        quota_engine_status="active" if snap.redis_available else "degraded",
        quota_day=q_day_date.isoformat(),
        quota_month=q_month,
        user_scope=_to_scope_quota_response(snap),
        **ledger,
    )


@router.get("/api-keys/{key_id}/usage", response_model=UserApiKeyUsageResponse)
async def get_user_api_key_usage(
    key_id: uuid.UUID,
    ctx: AuthenticatedContext = Depends(_require_user_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> UserApiKeyUsageResponse:
    """Inspect a personal Tier 2 key's usage alongside the enforced shared owner-user budget."""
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

    now = datetime.now(timezone.utc)
    q_day_date, q_month = utc_quota_period(now)
    effective_status = (
        "expired"
        if (
            record.status == ApiKeyStatus.ACTIVE.value
            and record.expires_at is not None
            and record.expires_at <= now
        )
        else record.status
    )

    caller_ctx = GatewayCallerContext(
        auth_method="api_key_tier2",
        caller_kind="user",
        user=ctx.user,
        api_key=record,
        actor_user_id=ctx.user.id,
        target_user_id=ctx.user.id,
        service_name=None,
        allowed_models=get_allowed_models_for_user(ctx.user, settings),
    )
    try:
        scopes = await resolve_caller_quota_scopes(caller_ctx, db=db, settings=settings)
    except QuotaPolicyConfigurationError as exc:
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="quota_policy_unavailable",
            message=str(exc),
        ) from exc

    redis = get_redis_client()
    key_snap = await read_scope_quota_snapshot(redis, scope=scopes[0], now=now)
    user_snap = await read_scope_quota_snapshot(redis, scope=scopes[1], now=now)
    ledger = await _aggregate_ledger_usage(
        db,
        q_day=q_day_date,
        q_month=q_month,
        api_key_id=record.id,
    )
    engine_status = "active" if (key_snap.redis_available and user_snap.redis_available) else "degraded"

    return UserApiKeyUsageResponse(
        api_key_id=record.id,
        key_prefix=record.key_prefix,
        name=record.name,
        tier=ApiKeyTier(record.tier),
        status=effective_status,
        quota_engine_status=engine_status,
        quota_day=q_day_date.isoformat(),
        quota_month=q_month,
        key_scope=_to_scope_quota_response(key_snap),
        owner_user_scope=_to_scope_quota_response(user_snap),
        shared_user_budget_note=(
            "Tier 2 personal API keys enforce both key-level limits and the shared owner user budget across all personal keys and portal Playground sessions."
        ),
        today_key_requests=ledger["today_requests"],
        today_key_total_tokens=ledger["today_total_tokens"],
        month_key_requests=ledger["month_requests"],
        month_key_total_tokens=ledger["month_total_tokens"],
    )
