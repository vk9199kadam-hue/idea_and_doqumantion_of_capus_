"""Administrator quota policy management, usage analytics, and Redis reconciliation APIs (Phase 6.6)."""

from datetime import date
from typing import Literal
import uuid
from fastapi import APIRouter, Body, Depends, Query, Request, status
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import write_audit_log
from app.auth.dependencies import Step4APIError, get_current_context
from app.auth.rate_limit import resolve_client_ip
from app.auth.sessions import AuthenticatedContext
from app.core.config import QuotaPolicyDefaults, Settings, get_settings
from app.database.session import get_db_session
from app.models.api_keys import ApiKey
from app.models.auth import User
from app.models.quotas import QuotaPolicy, QuotaPolicyScopeType, UsageLedgerEvent, UsageLedgerOutcome
from app.redis.client import get_redis_client
from app.schemas.quotas import (
    AdminUsageSummaryItem,
    AdminUsageSummaryResponse,
    AdminUsageTotals,
    QuotaLimitsSnapshot,
    QuotaPolicyDeleteResponse,
    QuotaPolicyItemResponse,
    QuotaPolicyPageResponse,
    QuotaPolicyUpsertRequest,
    QuotaReconcileRequest,
    QuotaReconcileResponse,
)
from app.services.quota_policy import QuotaPolicyConfigurationError, validate_limits_against_ceilings
from app.services.quota_recovery import rebuild_redis_quotas_from_postgres

router = APIRouter(prefix="/api/v1/admin", tags=["admin-quotas"])

_VALID_ROLES = frozenset({"student", "teacher", "admin"})


async def _require_admin_portal_jwt(
    request: Request,
    ctx: AuthenticatedContext = Depends(get_current_context),
) -> AuthenticatedContext:
    """Enforce Step 4 admin Bearer JWT exclusively; reject any X-API-Key usage."""
    if request.headers.get("x-api-key") is not None:
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="conflicting_credentials",
            message="API keys are not permitted on administrative quota endpoints.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if ctx.user.role != "admin":
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="forbidden",
            message="You do not have permission to access this resource.",
        )
    return ctx


def _to_policy_item(row: QuotaPolicy) -> QuotaPolicyItemResponse:
    return QuotaPolicyItemResponse(
        id=row.id,
        scope_type=row.scope_type,
        scope_key=row.scope_key,
        role_name=row.role_name,
        user_id=row.user_id,
        api_key_id=row.api_key_id,
        rpm_limit=int(row.rpm_limit),
        tpm_limit=int(row.tpm_limit),
        daily_token_limit=int(row.daily_token_limit),
        monthly_token_limit=int(row.monthly_token_limit),
        max_output_tokens=int(row.max_output_tokens),
        is_enabled=bool(row.is_enabled),
        notes=row.notes,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_limits_snapshot(defaults: QuotaPolicyDefaults) -> QuotaLimitsSnapshot:
    return QuotaLimitsSnapshot(
        rpm_limit=defaults.rpm_limit,
        tpm_limit=defaults.tpm_limit,
        daily_token_limit=defaults.daily_token_limit,
        monthly_token_limit=defaults.monthly_token_limit,
        max_output_tokens=defaults.max_output_tokens,
    )


def _validate_request_against_ceilings(
    body: QuotaPolicyUpsertRequest,
    *,
    settings: Settings,
    source_label: str,
) -> None:
    limits = QuotaPolicyDefaults(
        rpm_limit=body.rpm_limit,
        tpm_limit=body.tpm_limit,
        daily_token_limit=body.daily_token_limit,
        monthly_token_limit=body.monthly_token_limit,
        max_output_tokens=body.max_output_tokens,
    )
    try:
        validate_limits_against_ceilings(
            limits,
            ceilings=settings.step6_safety_ceilings,
            source_label=source_label,
        )
    except QuotaPolicyConfigurationError as exc:
        raise Step4APIError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            error_type="quota_ceiling_exceeded",
            message=str(exc),
        ) from exc


@router.get("/quotas/policies", response_model=QuotaPolicyPageResponse)
async def list_quota_policies(
    scope_type: str | None = Query(default=None),
    scope_key: str | None = Query(default=None),
    is_enabled: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    _admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> QuotaPolicyPageResponse:
    """List persisted quota policies alongside effective configured defaults and deployment ceilings."""
    filters = []
    if scope_type:
        filters.append(QuotaPolicy.scope_type == scope_type.strip())
    if scope_key:
        filters.append(QuotaPolicy.scope_key == scope_key.strip())
    if is_enabled is not None:
        filters.append(QuotaPolicy.is_enabled.is_(is_enabled))

    total = int(
        (await db.execute(select(func.count(QuotaPolicy.id)).where(*filters))).scalar_one() or 0
    )
    rows = (
        await db.execute(
            select(QuotaPolicy)
            .where(*filters)
            .order_by(QuotaPolicy.scope_type.asc(), QuotaPolicy.scope_key.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).scalars().all()

    defaults_map = {
        f"role:{role}": _to_limits_snapshot(vals)
        for role, vals in settings.role_default_quotas.items()
    }
    defaults_map["tier:tier1"] = _to_limits_snapshot(settings.tier1_default_quota)
    defaults_map["tier:tier2"] = _to_limits_snapshot(settings.tier2_default_quota)

    return QuotaPolicyPageResponse(
        items=[_to_policy_item(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        configurable_defaults=defaults_map,
        safety_ceilings=_to_limits_snapshot(settings.step6_safety_ceilings),
    )


@router.put("/quotas/policies/role/{role_name}", response_model=QuotaPolicyItemResponse)
async def upsert_role_quota_policy(
    role_name: str,
    body: QuotaPolicyUpsertRequest,
    request: Request,
    admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> QuotaPolicyItemResponse:
    """Create or update a role-wide default quota policy within deployment safety ceilings."""
    clean_role = role_name.strip().lower()
    if clean_role not in _VALID_ROLES:
        raise Step4APIError(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            error_type="invalid_role",
            message=f"Role '{role_name}' must be one of: student, teacher, admin.",
        )

    scope_key = f"role:{clean_role}"
    _validate_request_against_ceilings(body, settings=settings, source_label=scope_key)

    existing = (
        await db.execute(
            select(QuotaPolicy).where(QuotaPolicy.scope_key == scope_key).with_for_update()
        )
    ).scalar_one_or_none()
    is_new = existing is None

    if existing is None:
        record = QuotaPolicy(
            scope_type=QuotaPolicyScopeType.ROLE_DEFAULT.value,
            scope_key=scope_key,
            role_name=clean_role,
            user_id=None,
            api_key_id=None,
            rpm_limit=body.rpm_limit,
            tpm_limit=body.tpm_limit,
            daily_token_limit=body.daily_token_limit,
            monthly_token_limit=body.monthly_token_limit,
            max_output_tokens=body.max_output_tokens,
            is_enabled=body.is_enabled,
            notes=body.notes,
        )
        db.add(record)
    else:
        record = existing
        record.rpm_limit = body.rpm_limit
        record.tpm_limit = body.tpm_limit
        record.daily_token_limit = body.daily_token_limit
        record.monthly_token_limit = body.monthly_token_limit
        record.max_output_tokens = body.max_output_tokens
        record.is_enabled = body.is_enabled
        record.notes = body.notes

    await db.flush()
    await write_audit_log(
        db,
        event_type="quota_policy_created" if is_new else "quota_policy_updated",
        outcome="success",
        actor_user_id=admin.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "policy_id": str(record.id),
            "scope_type": record.scope_type,
            "scope_key": record.scope_key,
            "rpm_limit": body.rpm_limit,
            "tpm_limit": body.tpm_limit,
            "daily_token_limit": body.daily_token_limit,
            "monthly_token_limit": body.monthly_token_limit,
            "max_output_tokens": body.max_output_tokens,
            "is_enabled": body.is_enabled,
        },
    )
    await db.commit()
    await db.refresh(record)
    return _to_policy_item(record)


@router.put("/quotas/users/{user_id}", response_model=QuotaPolicyItemResponse)
async def upsert_user_quota_override(
    user_id: uuid.UUID,
    body: QuotaPolicyUpsertRequest,
    request: Request,
    admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> QuotaPolicyItemResponse:
    """Create or update an explicit user-level quota override."""
    target_user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if target_user is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="user_not_found",
            message="User not found.",
        )

    scope_key = f"user:{user_id}"
    _validate_request_against_ceilings(body, settings=settings, source_label=scope_key)

    existing = (
        await db.execute(
            select(QuotaPolicy).where(QuotaPolicy.scope_key == scope_key).with_for_update()
        )
    ).scalar_one_or_none()

    if existing is None:
        record = QuotaPolicy(
            scope_type=QuotaPolicyScopeType.USER_OVERRIDE.value,
            scope_key=scope_key,
            role_name=None,
            user_id=user_id,
            api_key_id=None,
            rpm_limit=body.rpm_limit,
            tpm_limit=body.tpm_limit,
            daily_token_limit=body.daily_token_limit,
            monthly_token_limit=body.monthly_token_limit,
            max_output_tokens=body.max_output_tokens,
            is_enabled=body.is_enabled,
            notes=body.notes,
        )
        db.add(record)
    else:
        record = existing
        record.rpm_limit = body.rpm_limit
        record.tpm_limit = body.tpm_limit
        record.daily_token_limit = body.daily_token_limit
        record.monthly_token_limit = body.monthly_token_limit
        record.max_output_tokens = body.max_output_tokens
        record.is_enabled = body.is_enabled
        record.notes = body.notes

    await db.flush()
    await write_audit_log(
        db,
        event_type="quota_user_override_updated",
        outcome="success",
        actor_user_id=admin.user.id,
        target_user_id=user_id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "policy_id": str(record.id),
            "scope_key": record.scope_key,
            "rpm_limit": body.rpm_limit,
            "tpm_limit": body.tpm_limit,
            "daily_token_limit": body.daily_token_limit,
            "monthly_token_limit": body.monthly_token_limit,
            "max_output_tokens": body.max_output_tokens,
            "is_enabled": body.is_enabled,
        },
    )
    await db.commit()
    await db.refresh(record)
    return _to_policy_item(record)


@router.delete("/quotas/users/{user_id}", response_model=QuotaPolicyDeleteResponse)
async def delete_user_quota_override(
    user_id: uuid.UUID,
    request: Request,
    admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> QuotaPolicyDeleteResponse:
    """Remove an explicit user quota override so role defaults apply again."""
    scope_key = f"user:{user_id}"
    record = (
        await db.execute(
            select(QuotaPolicy).where(QuotaPolicy.scope_key == scope_key).with_for_update()
        )
    ).scalar_one_or_none()
    if record is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="quota_policy_not_found",
            message="User quota override not found.",
        )

    await db.delete(record)
    await write_audit_log(
        db,
        event_type="quota_policy_deleted",
        outcome="success",
        actor_user_id=admin.user.id,
        target_user_id=user_id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={"scope_type": QuotaPolicyScopeType.USER_OVERRIDE.value, "scope_key": scope_key},
    )
    await db.commit()
    return QuotaPolicyDeleteResponse(
        scope_type=QuotaPolicyScopeType.USER_OVERRIDE.value,
        scope_key=scope_key,
    )


@router.put("/quotas/api-keys/{key_id}", response_model=QuotaPolicyItemResponse)
async def upsert_api_key_quota_override(
    key_id: uuid.UUID,
    body: QuotaPolicyUpsertRequest,
    request: Request,
    admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> QuotaPolicyItemResponse:
    """Create or update a Tier 1 or Tier 2 API key quota override."""
    target_key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one_or_none()
    if target_key is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="api_key_not_found",
            message="API key not found.",
        )

    scope_key = f"api_key:{key_id}"
    _validate_request_against_ceilings(body, settings=settings, source_label=scope_key)

    existing = (
        await db.execute(
            select(QuotaPolicy).where(QuotaPolicy.scope_key == scope_key).with_for_update()
        )
    ).scalar_one_or_none()

    if existing is None:
        record = QuotaPolicy(
            scope_type=QuotaPolicyScopeType.API_KEY_OVERRIDE.value,
            scope_key=scope_key,
            role_name=None,
            user_id=None,
            api_key_id=key_id,
            rpm_limit=body.rpm_limit,
            tpm_limit=body.tpm_limit,
            daily_token_limit=body.daily_token_limit,
            monthly_token_limit=body.monthly_token_limit,
            max_output_tokens=body.max_output_tokens,
            is_enabled=body.is_enabled,
            notes=body.notes,
        )
        db.add(record)
    else:
        record = existing
        record.rpm_limit = body.rpm_limit
        record.tpm_limit = body.tpm_limit
        record.daily_token_limit = body.daily_token_limit
        record.monthly_token_limit = body.monthly_token_limit
        record.max_output_tokens = body.max_output_tokens
        record.is_enabled = body.is_enabled
        record.notes = body.notes

    await db.flush()
    await write_audit_log(
        db,
        event_type="quota_api_key_override_updated",
        outcome="success",
        actor_user_id=admin.user.id,
        target_user_id=target_key.owner_user_id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "policy_id": str(record.id),
            "scope_key": record.scope_key,
            "api_key_id": str(key_id),
            "tier": target_key.tier,
            "service_name": target_key.service_name,
            "rpm_limit": body.rpm_limit,
            "tpm_limit": body.tpm_limit,
            "daily_token_limit": body.daily_token_limit,
            "monthly_token_limit": body.monthly_token_limit,
            "max_output_tokens": body.max_output_tokens,
            "is_enabled": body.is_enabled,
        },
    )
    await db.commit()
    await db.refresh(record)
    return _to_policy_item(record)


@router.delete("/quotas/api-keys/{key_id}", response_model=QuotaPolicyDeleteResponse)
async def delete_api_key_quota_override(
    key_id: uuid.UUID,
    request: Request,
    admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> QuotaPolicyDeleteResponse:
    """Remove an API key quota override so tier defaults apply again."""
    scope_key = f"api_key:{key_id}"
    record = (
        await db.execute(
            select(QuotaPolicy).where(QuotaPolicy.scope_key == scope_key).with_for_update()
        )
    ).scalar_one_or_none()
    if record is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="quota_policy_not_found",
            message="API key quota override not found.",
        )

    await db.delete(record)
    await write_audit_log(
        db,
        event_type="quota_policy_deleted",
        outcome="success",
        actor_user_id=admin.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "scope_type": QuotaPolicyScopeType.API_KEY_OVERRIDE.value,
            "scope_key": scope_key,
            "api_key_id": str(key_id),
        },
    )
    await db.commit()
    return QuotaPolicyDeleteResponse(
        scope_type=QuotaPolicyScopeType.API_KEY_OVERRIDE.value,
        scope_key=scope_key,
    )


@router.get("/usage/summary", response_model=AdminUsageSummaryResponse)
async def get_admin_usage_summary(
    quota_month: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    quota_day: date | None = Query(default=None),
    auth_method: str | None = Query(default=None),
    caller_kind: str | None = Query(default=None),
    service_name: str | None = Query(default=None),
    user_id: uuid.UUID | None = Query(default=None),
    api_key_id: uuid.UUID | None = Query(default=None),
    model: str | None = Query(default=None),
    group_by: Literal["caller", "model", "service", "user"] = Query(default="caller"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    _admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
) -> AdminUsageSummaryResponse:
    """Return paginated, filtered AI token usage analytics across tiers, services, users, and models."""
    filters = []
    if quota_month:
        filters.append(UsageLedgerEvent.quota_month == quota_month)
    if quota_day is not None:
        filters.append(UsageLedgerEvent.quota_day == quota_day)
    if auth_method:
        filters.append(UsageLedgerEvent.auth_method == auth_method.strip())
    if caller_kind:
        filters.append(UsageLedgerEvent.caller_kind == caller_kind.strip())
    if service_name:
        filters.append(UsageLedgerEvent.service_name == service_name.strip())
    if user_id is not None:
        filters.append(UsageLedgerEvent.user_id == user_id)
    if api_key_id is not None:
        filters.append(UsageLedgerEvent.api_key_id == api_key_id)
    if model:
        filters.append(UsageLedgerEvent.model == model.strip())

    completed_case = case((UsageLedgerEvent.outcome == UsageLedgerOutcome.COMPLETED.value, 1), else_=0)
    failed_case = case((UsageLedgerEvent.outcome == UsageLedgerOutcome.FAILED.value, 1), else_=0)
    unknown_case = case((UsageLedgerEvent.outcome == UsageLedgerOutcome.UNKNOWN_SETTLED.value, 1), else_=0)

    totals_row = (
        await db.execute(
            select(
                func.count(UsageLedgerEvent.id).label("request_count"),
                func.coalesce(func.sum(completed_case), 0).label("completed_count"),
                func.coalesce(func.sum(failed_case), 0).label("failed_count"),
                func.coalesce(func.sum(unknown_case), 0).label("unknown_settled_count"),
                func.coalesce(func.sum(UsageLedgerEvent.input_tokens), 0).label("input_tokens"),
                func.coalesce(func.sum(UsageLedgerEvent.output_tokens), 0).label("output_tokens"),
                func.coalesce(func.sum(UsageLedgerEvent.reasoning_tokens), 0).label("reasoning_tokens"),
                func.coalesce(func.sum(UsageLedgerEvent.total_tokens), 0).label("total_tokens"),
            ).where(*filters)
        )
    ).one()

    totals = AdminUsageTotals(
        request_count=int(totals_row.request_count or 0),
        completed_count=int(totals_row.completed_count or 0),
        failed_count=int(totals_row.failed_count or 0),
        unknown_settled_count=int(totals_row.unknown_settled_count or 0),
        input_tokens=int(totals_row.input_tokens or 0),
        output_tokens=int(totals_row.output_tokens or 0),
        reasoning_tokens=int(totals_row.reasoning_tokens or 0),
        total_tokens=int(totals_row.total_tokens or 0),
    )

    if group_by == "model":
        group_cols = [
            UsageLedgerEvent.model,
            UsageLedgerEvent.caller_kind,
            UsageLedgerEvent.auth_method,
        ]
    elif group_by == "service":
        group_cols = [
            UsageLedgerEvent.service_name,
            UsageLedgerEvent.api_key_id,
            UsageLedgerEvent.caller_kind,
            UsageLedgerEvent.auth_method,
        ]
    elif group_by == "user":
        group_cols = [
            UsageLedgerEvent.user_id,
            User.email,
            User.role,
            UsageLedgerEvent.caller_kind,
            UsageLedgerEvent.auth_method,
        ]
    else:
        group_cols = [
            UsageLedgerEvent.caller_kind,
            UsageLedgerEvent.auth_method,
            UsageLedgerEvent.user_id,
            User.email,
            User.role,
            UsageLedgerEvent.api_key_id,
            UsageLedgerEvent.service_name,
            UsageLedgerEvent.model,
        ]

    base_grouped = (
        select(
            *group_cols,
            func.count(UsageLedgerEvent.id).label("request_count"),
            func.coalesce(func.sum(completed_case), 0).label("completed_count"),
            func.coalesce(func.sum(failed_case), 0).label("failed_count"),
            func.coalesce(func.sum(unknown_case), 0).label("unknown_settled_count"),
            func.coalesce(func.sum(UsageLedgerEvent.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(UsageLedgerEvent.output_tokens), 0).label("output_tokens"),
            func.coalesce(func.sum(UsageLedgerEvent.reasoning_tokens), 0).label("reasoning_tokens"),
            func.coalesce(func.sum(UsageLedgerEvent.total_tokens), 0).label("total_tokens"),
        )
        .select_from(UsageLedgerEvent)
        .outerjoin(User, User.id == UsageLedgerEvent.user_id)
        .where(*filters)
        .group_by(*group_cols)
    )

    total_groups = int(
        (await db.execute(select(func.count()).select_from(base_grouped.subquery()))).scalar_one()
        or 0
    )
    grouped_rows = (
        await db.execute(
            base_grouped.order_by(func.coalesce(func.sum(UsageLedgerEvent.total_tokens), 0).desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).mappings().all()

    items: list[AdminUsageSummaryItem] = []
    for row in grouped_rows:
        r_user_id = row.get("user_id")
        r_api_key_id = row.get("api_key_id")
        r_service = row.get("service_name")
        r_model = row.get("model")
        if group_by == "model":
            gkey = f"{r_model}:{row['auth_method']}"
        elif group_by == "service":
            gkey = str(r_service or r_api_key_id or row["auth_method"])
        elif group_by == "user":
            gkey = f"{r_user_id}:{row['auth_method']}"
        else:
            gkey = f"{row['auth_method']}:{r_service or r_user_id}:{r_api_key_id or '-'}:{r_model}"

        items.append(
            AdminUsageSummaryItem(
                group_key=gkey,
                caller_kind=str(row["caller_kind"]),
                auth_method=str(row["auth_method"]),
                user_id=r_user_id,
                user_email=row.get("email"),
                user_role=row.get("role"),
                api_key_id=r_api_key_id,
                service_name=r_service,
                model=r_model,
                request_count=int(row["request_count"] or 0),
                completed_count=int(row["completed_count"] or 0),
                failed_count=int(row["failed_count"] or 0),
                unknown_settled_count=int(row["unknown_settled_count"] or 0),
                input_tokens=int(row["input_tokens"] or 0),
                output_tokens=int(row["output_tokens"] or 0),
                reasoning_tokens=int(row["reasoning_tokens"] or 0),
                total_tokens=int(row["total_tokens"] or 0),
            )
        )

    return AdminUsageSummaryResponse(
        items=items,
        totals=totals,
        total=total_groups,
        page=page,
        page_size=page_size,
        group_by=group_by,
    )


@router.post("/quotas/reconcile", response_model=QuotaReconcileResponse)
async def reconcile_redis_quotas(
    request: Request,
    body: QuotaReconcileRequest = Body(default_factory=QuotaReconcileRequest),
    admin: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> QuotaReconcileResponse:
    """Trigger concurrency-safe Redis quota counter rebuild from PostgreSQL ledger state."""
    client_ip = resolve_client_ip(request, settings)
    await write_audit_log(
        db,
        event_type="quota_reconciliation_requested",
        outcome="success",
        actor_user_id=admin.user.id,
        ip_address=client_ip,
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={"namespace": body.namespace, "reason": body.reason},
    )
    await db.commit()

    report = await rebuild_redis_quotas_from_postgres(
        db,
        get_redis_client(),
        settings=settings,
        actor_user_id=admin.user.id,
        client_ip=client_ip,
        namespace=body.namespace,
    )
    if not report.executed:
        if report.reason == "reconcile_lock_busy":
            raise Step4APIError(
                status_code=status.HTTP_409_CONFLICT,
                error_type="reconciliation_in_progress",
                message="Another quota reconciliation run is currently holding the lock.",
            )
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="quota_backend_unavailable",
            message=f"Redis quota reconciliation could not execute ({report.reason}).",
        )

    return QuotaReconcileResponse(
        executed=report.executed,
        reason=report.reason,
        epoch=report.epoch,
        quota_day=report.quota_day,
        quota_month=report.quota_month,
        scopes_rebuilt=report.scopes_rebuilt,
        journal_entries_replayed=report.journal_entries_replayed,
        superseded_outbox_count=report.superseded_outbox_count,
    )
