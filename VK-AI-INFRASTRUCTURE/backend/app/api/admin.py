"""Admin-only user lifecycle, session control, audit log, and system overview endpoints."""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Literal
import uuid
from fastapi import APIRouter, Depends, Query, Request, status
import httpx
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import write_audit_log
from app.auth.dependencies import Step4APIError, get_optional_redis, require_roles
from app.auth.passwords import (
    PasswordPolicyError,
    normalize_email,
    password_service_from_settings,
    validate_password_policy,
)
from app.auth.rate_limit import resolve_client_ip
from app.auth.sessions import AuthenticatedContext, revoke_all_user_sessions
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.auth import AuthAuditLog, RefreshSession, User, UserRole
from app.schemas.admin import (
    AdminCreateUserRequest,
    AdminResetPasswordRequest,
    AdminSystemOverviewResponse,
    AdminUpdateUserRequest,
    AdminUserItemResponse,
    AdminUsersPageResponse,
    AuditLogItemResponse,
    AuditLogsPageResponse,
    MetricsCollectionOverview,
    QuotaRecoveryOverview,
    ServiceHealthStatus,
    ServiceStatusEntry,
)
from app.schemas.auth import AuthActionStatusResponse
from app.redis.client import check_redis_health
from app.services.metrics import (
    collect_runtime_metrics_snapshot,
    get_metrics_registry,
    get_metrics_writer_state,
)
from app.services.model_registry import resolve_callable_models_context

router = APIRouter(prefix="/api/v1/admin", tags=["admin"])
_admin_dep = require_roles("admin")


def _to_admin_user_item(user: User, active_sessions_count: int = 0) -> AdminUserItemResponse:
    return AdminUserItemResponse(
        id=user.id,
        email=user.email,
        campus_id=user.campus_id,
        full_name=user.full_name,
        department=user.department,
        role=user.role,  # type: ignore[arg-type]
        token_version=user.token_version,
        is_active=user.is_active,
        is_locked=user.is_locked,
        failed_login_attempts=user.failed_login_attempts,
        locked_until=user.locked_until,
        must_change_password=user.must_change_password,
        created_by=user.created_by,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        updated_at=user.updated_at,
        active_sessions_count=active_sessions_count,
    )


async def _get_active_session_counts(
    db: AsyncSession,
    user_ids: list[uuid.UUID],
) -> dict[uuid.UUID, int]:
    if not user_ids:
        return {}
    now = datetime.now(timezone.utc)
    stmt = (
        select(RefreshSession.user_id, func.count(RefreshSession.id))
        .where(
            RefreshSession.user_id.in_(user_ids),
            RefreshSession.revoked_at.is_(None),
            RefreshSession.expires_at > now,
        )
        .group_by(RefreshSession.user_id)
    )
    rows = (await db.execute(stmt)).all()
    return {row[0]: int(row[1]) for row in rows}


@router.get("/users", response_model=AdminUsersPageResponse)
async def list_users(
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=20, ge=1, le=100),
    role: UserRole | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    search: str | None = Query(default=None, max_length=120),
    _ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
) -> AdminUsersPageResponse:
    """List campus users with safe parameterized filtering and active session counts."""
    filters = []
    if role is not None:
        filters.append(User.role == role)
    if is_active is not None:
        filters.append(User.is_active.is_(is_active))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        filters.append(
            or_(
                User.email.ilike(pattern),
                User.full_name.ilike(pattern),
                User.campus_id.ilike(pattern),
                User.department.ilike(pattern),
            )
        )

    total_stmt = select(func.count(User.id)).where(*filters)
    total = int((await db.execute(total_stmt)).scalar_one() or 0)

    items_stmt = (
        select(User)
        .where(*filters)
        .order_by(User.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    users = list((await db.execute(items_stmt)).scalars().all())
    counts = await _get_active_session_counts(db, [u.id for u in users])

    return AdminUsersPageResponse(
        items=[_to_admin_user_item(u, counts.get(u.id, 0)) for u in users],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/users", response_model=AdminUserItemResponse, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: AdminCreateUserRequest,
    request: Request,
    ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AdminUserItemResponse:
    """Provision a new student, teacher, or admin account with Argon2id password hash."""
    normalized_email = normalize_email(str(body.email))
    campus_id = body.campus_id.strip() if body.campus_id and body.campus_id.strip() else None
    department = body.department.strip() if body.department and body.department.strip() else None
    full_name = body.full_name.strip()

    if len(full_name) < 2:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="validation_error",
            message="Full name must contain at least 2 visible characters.",
        )

    try:
        validate_password_policy(body.password)
    except PasswordPolicyError as exc:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="weak_password",
            message=str(exc),
        ) from exc

    dup_filters = [User.email == normalized_email]
    if campus_id is not None:
        dup_filters.append(User.campus_id == campus_id)
    existing = (await db.execute(select(User).where(or_(*dup_filters)))).scalar_one_or_none()
    if existing is not None:
        raise Step4APIError(
            status_code=status.HTTP_409_CONFLICT,
            error_type="duplicate_user",
            message="A user with that email or campus ID already exists.",
        )

    pw_service = password_service_from_settings(settings)
    user = User(
        email=normalized_email,
        campus_id=campus_id,
        full_name=full_name,
        department=department,
        role=body.role,
        password_hash=pw_service.hash_password(body.password),
        must_change_password=body.must_change_password,
        created_by=ctx.user.id,
        last_login_at=None,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Step4APIError(
            status_code=status.HTTP_409_CONFLICT,
            error_type="duplicate_user",
            message="A user with that email or campus ID already exists.",
        ) from exc

    await write_audit_log(
        db,
        event_type="admin_user_created",
        outcome="success",
        actor_user_id=ctx.user.id,
        target_user_id=user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={"role": user.role, "must_change_password": user.must_change_password},
    )
    await db.commit()
    await db.refresh(user)
    return _to_admin_user_item(user, 0)


@router.get("/users/{user_id}", response_model=AdminUserItemResponse)
async def get_user_detail(
    user_id: uuid.UUID,
    _ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
) -> AdminUserItemResponse:
    """Return details for a single user account."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="user_not_found",
            message="User account not found.",
        )
    counts = await _get_active_session_counts(db, [user.id])
    return _to_admin_user_item(user, counts.get(user.id, 0))


@router.patch("/users/{user_id}", response_model=AdminUserItemResponse)
async def update_user(
    user_id: uuid.UUID,
    body: AdminUpdateUserRequest,
    request: Request,
    ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AdminUserItemResponse:
    """Update user attributes/role/lock status with self/last-admin guards and session invalidation."""
    # Serialize concurrent admin privilege updates cleanly to prevent AB-BA lock deadlocks on last-admin checks.
    await db.execute(text("SELECT pg_advisory_xact_lock(88420402)"))
    target = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if target is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="user_not_found",
            message="User account not found.",
        )

    new_role = body.role if "role" in body.model_fields_set and body.role is not None else target.role
    new_active = (
        body.is_active
        if "is_active" in body.model_fields_set and body.is_active is not None
        else target.is_active
    )
    new_locked = (
        body.is_locked
        if "is_locked" in body.model_fields_set and body.is_locked is not None
        else target.is_locked
    )

    if target.id == ctx.user.id:
        if new_role != "admin" or not new_active or new_locked:
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="self_admin_action_forbidden",
                message="Administrators cannot demote, disable, or lock their own active account.",
            )

    was_effective_admin = target.role == "admin" and target.is_active and not target.is_locked
    stays_effective_admin = new_role == "admin" and new_active and not new_locked
    if was_effective_admin and not stays_effective_admin:
        # Lock remaining active unlocked admin rows to serialize concurrent demotions safely.
        other_admins = (
            await db.execute(
                select(User.id)
                .where(
                    User.role == "admin",
                    User.is_active.is_(True),
                    User.is_locked.is_(False),
                    User.id != target.id,
                )
                .with_for_update()
            )
        ).all()
        if not other_admins:
            raise Step4APIError(
                status_code=status.HTTP_409_CONFLICT,
                error_type="last_admin_protected",
                message="Cannot demote, disable, or lock the last active unlocked administrator.",
            )

    changed_fields: list[str] = []
    privileged_invalidation = False

    if "full_name" in body.model_fields_set and body.full_name is not None:
        cleaned_name = body.full_name.strip()
        if len(cleaned_name) < 2:
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="validation_error",
                message="Full name must contain at least 2 visible characters.",
            )
        if cleaned_name != target.full_name:
            target.full_name = cleaned_name
            changed_fields.append("full_name")

    if "department" in body.model_fields_set:
        cleaned_dept = body.department.strip() if body.department and body.department.strip() else None
        if cleaned_dept != target.department:
            target.department = cleaned_dept
            changed_fields.append("department")

    if "campus_id" in body.model_fields_set:
        cleaned_cid = body.campus_id.strip() if body.campus_id and body.campus_id.strip() else None
        if cleaned_cid != target.campus_id:
            target.campus_id = cleaned_cid
            changed_fields.append("campus_id")

    if "must_change_password" in body.model_fields_set and body.must_change_password is not None:
        if body.must_change_password != target.must_change_password:
            target.must_change_password = body.must_change_password
            changed_fields.append("must_change_password")

    if new_role != target.role:
        target.role = new_role
        changed_fields.append("role")
        privileged_invalidation = True

    if new_active != target.is_active:
        target.is_active = new_active
        changed_fields.append("is_active")
        if not new_active:
            privileged_invalidation = True

    if new_locked != target.is_locked:
        target.is_locked = new_locked
        changed_fields.append("is_locked")
        if new_locked:
            privileged_invalidation = True
        else:
            target.failed_login_attempts = 0
            target.locked_until = None

    revoked_sessions = 0
    if privileged_invalidation:
        now = datetime.now(timezone.utc)
        target.token_version += 1
        res = await db.execute(
            update(RefreshSession)
            .where(RefreshSession.user_id == target.id, RefreshSession.revoked_at.is_(None))
            .values(revoked_at=now, revocation_reason="admin_privilege_change")
        )
        revoked_sessions = int(res.rowcount or 0)

    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Step4APIError(
            status_code=status.HTTP_409_CONFLICT,
            error_type="duplicate_user",
            message="Updated campus ID conflicts with another user account.",
        ) from exc

    await write_audit_log(
        db,
        event_type="admin_user_updated",
        outcome="success",
        actor_user_id=ctx.user.id,
        target_user_id=target.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
        details={
            "changed_fields": changed_fields,
            "role": target.role,
            "is_active": target.is_active,
            "is_locked": target.is_locked,
            "revoked_sessions": revoked_sessions,
        },
    )
    await db.commit()
    await db.refresh(target)
    counts = await _get_active_session_counts(db, [target.id])
    return _to_admin_user_item(target, counts.get(target.id, 0))


@router.post("/users/{user_id}/reset-password", response_model=AuthActionStatusResponse)
async def reset_user_password(
    user_id: uuid.UUID,
    body: AdminResetPasswordRequest,
    request: Request,
    ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthActionStatusResponse:
    """Set a temporary password for a user, bump token_version, and revoke sessions."""
    target = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if target is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="user_not_found",
            message="User account not found.",
        )

    try:
        validate_password_policy(body.temporary_password)
    except PasswordPolicyError as exc:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="weak_password",
            message=str(exc),
        ) from exc

    pw_service = password_service_from_settings(settings)
    target.password_hash = pw_service.hash_password(body.temporary_password)
    target.must_change_password = body.must_change_password
    target.is_locked = False
    target.failed_login_attempts = 0
    target.locked_until = None

    revoked_count = await revoke_all_user_sessions(
        db,
        get_optional_redis(),
        user=target,
        access_claims=ctx.claims if target.id == ctx.user.id else None,
        reason="admin_password_reset",
        event_type="admin_password_reset",
        actor_user_id=ctx.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
    )
    return AuthActionStatusResponse(status="password_reset", revoked_sessions=revoked_count)


@router.post("/users/{user_id}/revoke-sessions", response_model=AuthActionStatusResponse)
async def revoke_user_sessions(
    user_id: uuid.UUID,
    request: Request,
    ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AuthActionStatusResponse:
    """Force-revoke all refresh and access sessions for a target user."""
    target = (
        await db.execute(select(User).where(User.id == user_id).with_for_update())
    ).scalar_one_or_none()
    if target is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="user_not_found",
            message="User account not found.",
        )

    revoked_count = await revoke_all_user_sessions(
        db,
        get_optional_redis(),
        user=target,
        access_claims=ctx.claims if target.id == ctx.user.id else None,
        reason="admin_force_logout",
        event_type="admin_sessions_revoked",
        actor_user_id=ctx.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=request.headers.get("User-Agent"),
        request_id=request.headers.get("X-Request-ID"),
    )
    return AuthActionStatusResponse(status="sessions_revoked", revoked_sessions=revoked_count)


@router.get("/audit-logs", response_model=AuditLogsPageResponse)
async def list_audit_logs(
    page: int = Query(default=1, ge=1, le=10000),
    page_size: int = Query(default=25, ge=1, le=100),
    event_type: str | None = Query(default=None, max_length=64),
    outcome: str | None = Query(default=None, max_length=16),
    actor_user_id: uuid.UUID | None = Query(default=None),
    target_user_id: uuid.UUID | None = Query(default=None),
    _ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
) -> AuditLogsPageResponse:
    """Return paginated sanitized authentication and RBAC audit logs."""
    filters = []
    if event_type and event_type.strip():
        filters.append(AuthAuditLog.event_type == event_type.strip())
    if outcome and outcome.strip():
        filters.append(AuthAuditLog.outcome == outcome.strip())
    if actor_user_id is not None:
        filters.append(AuthAuditLog.actor_user_id == actor_user_id)
    if target_user_id is not None:
        filters.append(AuthAuditLog.target_user_id == target_user_id)

    total = int(
        (await db.execute(select(func.count(AuthAuditLog.id)).where(*filters))).scalar_one() or 0
    )
    rows = list(
        (
            await db.execute(
                select(AuthAuditLog)
                .where(*filters)
                .order_by(AuthAuditLog.created_at.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    return AuditLogsPageResponse(
        items=[
            AuditLogItemResponse(
                id=row.id,
                actor_user_id=row.actor_user_id,
                target_user_id=row.target_user_id,
                event_type=row.event_type,
                outcome=row.outcome,
                ip_address=row.ip_address,
                user_agent=row.user_agent,
                request_id=row.request_id,
                details_json=row.details_json,
                created_at=row.created_at,
            )
            for row in rows
        ],
        total=total,
        page=page,
        page_size=page_size,
    )


async def _probe_http_endpoint(
    url: str, timeout: float
) -> tuple[bool, float | None, str | None]:
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url)
        latency = round((time.perf_counter() - started) * 1000.0, 2)
        if resp.status_code == 200:
            return True, latency, None
        return False, latency, f"http_{resp.status_code}"
    except Exception as exc:
        latency = round((time.perf_counter() - started) * 1000.0, 2)
        return False, latency, type(exc).__name__


async def _check_litellm_health(settings: Settings) -> str:
    url = f"{settings.litellm_base_url.rstrip('/')}/health/liveliness"
    timeout = min(2.0, float(settings.health_check_timeout_seconds))
    ok, _, _ = await _probe_http_endpoint(url, timeout)
    return "up" if ok else "down"


def _inspect_metrics_collection(
    settings: Settings, now: datetime
) -> MetricsCollectionOverview:
    writer_state = get_metrics_writer_state()
    freshness = max(1, int(settings.metrics_freshness_seconds))
    if not settings.metrics_enabled:
        return MetricsCollectionOverview(
            enabled=False,
            status="disabled",
            freshness_limit_seconds=freshness,
            file_exists=False,
            file_age_seconds=None,
            last_success_at=writer_state.last_success_at,
            last_error=writer_state.last_error,
            failure_count=writer_state.failure_count,
        )

    metrics_path = Path(settings.metrics_file_path)
    file_exists = False
    file_age: float | None = None
    try:
        st = metrics_path.stat()
        file_exists = st.st_size > 0
        file_age = round(max(0.0, now.timestamp() - float(st.st_mtime)), 2)
    except OSError:
        file_exists = False
        file_age = None

    writer_status: ServiceHealthStatus
    if not file_exists:
        writer_status = "unavailable"
    elif writer_state.last_error is not None or (file_age is not None and file_age > freshness):
        writer_status = "degraded"
    else:
        writer_status = "healthy"

    return MetricsCollectionOverview(
        enabled=True,
        status=writer_status,
        freshness_limit_seconds=freshness,
        file_exists=file_exists,
        file_age_seconds=file_age,
        last_success_at=writer_state.last_success_at,
        last_error=writer_state.last_error,
        failure_count=writer_state.failure_count,
    )


@router.get("/system/overview", response_model=AdminSystemOverviewResponse)
async def get_system_overview(
    _ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> AdminSystemOverviewResponse:
    """Return sanitized infrastructure readiness, monitoring state, quota recovery, and user counts."""
    now = datetime.now(timezone.utc)
    timeout = min(2.0, max(0.5, float(settings.health_check_timeout_seconds)))
    deployed_aliases, _, _ = await resolve_callable_models_context(db, settings)
    allowed_models = sorted(deployed_aliases)
    demo_mode = "vk-demo-qwen35" in deployed_aliases

    pg_started = time.perf_counter()
    postgres_status = "down"
    pg_latency_ms: float | None = None
    try:
        if (await db.execute(text("SELECT 1"))).scalar_one() == 1:
            postgres_status = "up"
        pg_latency_ms = round((time.perf_counter() - pg_started) * 1000.0, 2)
    except Exception:
        postgres_status = "down"
        pg_latency_ms = round((time.perf_counter() - pg_started) * 1000.0, 2)

    redis_started = time.perf_counter()

    async def _probe_redis() -> tuple[bool, float | None]:
        ok = await check_redis_health(max(2.0, settings.health_check_timeout_seconds))
        return ok, round((time.perf_counter() - redis_started) * 1000.0, 2)

    async def _disabled_ollama() -> tuple[bool, float | None, str | None]:
        return False, None, "laptop_demo_profile_inactive"

    litellm_url = f"{settings.litellm_base_url.rstrip('/')}/health/liveliness"
    (
        (redis_ok, redis_latency_ms),
        (litellm_ok, litellm_latency_ms, litellm_reason),
        (mock_llm_ok, mock_llm_latency_ms, mock_llm_reason),
        (ollama_ok, ollama_latency_ms, ollama_reason),
    ) = await asyncio.gather(
        _probe_redis(),
        _probe_http_endpoint(litellm_url, timeout),
        _probe_http_endpoint("http://mock_llm:8001/health", timeout),
        _probe_http_endpoint("http://ollama:11434/api/tags", timeout)
        if demo_mode
        else _disabled_ollama(),
    )

    redis_status = "up" if redis_ok else "down"
    litellm_status = "up" if litellm_ok else "down"

    total_users = int((await db.execute(select(func.count(User.id)))).scalar_one() or 0)
    active_users = int(
        (
            await db.execute(select(func.count(User.id)).where(User.is_active.is_(True)))
        ).scalar_one()
        or 0
    )
    active_sessions = int(
        (
            await db.execute(
                select(func.count(RefreshSession.id)).where(
                    RefreshSession.revoked_at.is_(None),
                    RefreshSession.expires_at > now,
                )
            )
        ).scalar_one()
        or 0
    )

    runtime_snapshot = await collect_runtime_metrics_snapshot(settings, db=db, now=now)
    last_reconcile = (
        await db.execute(
            select(AuthAuditLog.created_at, AuthAuditLog.outcome)
            .where(AuthAuditLog.event_type == "quota_reconciliation_completed")
            .order_by(AuthAuditLog.created_at.desc())
            .limit(1)
        )
    ).first()

    worker_ts = float(
        get_metrics_registry().quota_worker_last_iteration_timestamp_seconds._value.get() or 0.0
    )
    worker_last_dt = (
        datetime.fromtimestamp(worker_ts, tz=timezone.utc) if worker_ts > 0 else None
    )

    quota_recovery = QuotaRecoveryOverview(
        outbox_pending=runtime_snapshot.outbox_pending,
        outbox_dead_letter=runtime_snapshot.outbox_dead_letter,
        outbox_oldest_pending_age_seconds=runtime_snapshot.outbox_oldest_pending_age_seconds,
        inference_unknown=runtime_snapshot.inference_unknown,
        inference_in_flight=runtime_snapshot.inference_in_flight,
        inference_stale=runtime_snapshot.inference_stale,
        worker_last_iteration_at=worker_last_dt,
        last_reconciliation_at=last_reconcile[0] if last_reconcile else None,
        last_reconciliation_outcome=last_reconcile[1] if last_reconcile else None,
    )
    metrics_collection = _inspect_metrics_collection(settings, now)

    core_services = [
        ServiceStatusEntry(
            name="PostgreSQL",
            status="healthy" if postgres_status == "up" else "unavailable",
            category="core",
            reason=None if postgres_status == "up" else "postgres_unreachable",
            latency_ms=pg_latency_ms,
        ),
        ServiceStatusEntry(
            name="Redis",
            status="healthy" if redis_ok else "unavailable",
            category="core",
            reason=None if redis_ok else "redis_unreachable",
            latency_ms=redis_latency_ms,
        ),
        ServiceStatusEntry(
            name="LiteLLM Gateway",
            status="healthy" if litellm_ok else "unavailable",
            category="core",
            reason=litellm_reason,
            latency_ms=litellm_latency_ms,
        ),
    ]

    inference_backends = [
        ServiceStatusEntry(
            name="Mock LLM Backend",
            status="healthy" if mock_llm_ok else "unavailable",
            category="inference",
            reason=mock_llm_reason,
            latency_ms=mock_llm_latency_ms,
        ),
        ServiceStatusEntry(
            name="Ollama Demo Backend",
            status=(
                "healthy"
                if demo_mode and ollama_ok
                else ("unavailable" if demo_mode else "disabled")
            ),
            category="inference",
            reason=ollama_reason,
            latency_ms=ollama_latency_ms if demo_mode else None,
        ),
        ServiceStatusEntry(
            name="NVIDIA vLLM Backend",
            status="unknown" if settings.vk_gpu_monitoring_enabled else "disabled",
            category="inference",
            reason=(
                "metrics_collected_via_monitoring_net"
                if settings.vk_gpu_monitoring_enabled
                else "hardware_gated_nvidia_profile_inactive"
            ),
        ),
    ]

    isolated_status: ServiceHealthStatus = (
        "unknown" if settings.metrics_enabled else "disabled"
    )
    isolated_reason = (
        "isolated_on_monitoring_net"
        if settings.metrics_enabled
        else "monitoring_disabled"
    )
    monitoring_services = [
        ServiceStatusEntry(
            name="FastAPI Metrics Writer",
            status=metrics_collection.status,
            category="monitoring",
            reason=metrics_collection.last_error
            or (None if metrics_collection.status == "healthy" else "metrics_file_missing_or_stale"),
        ),
        ServiceStatusEntry(
            name="Metrics Bridge",
            status=isolated_status,
            category="monitoring",
            reason=isolated_reason,
        ),
        ServiceStatusEntry(
            name="Prometheus",
            status=isolated_status,
            category="monitoring",
            reason=isolated_reason,
        ),
        ServiceStatusEntry(
            name="Alertmanager",
            status=isolated_status,
            category="monitoring",
            reason=isolated_reason,
        ),
        ServiceStatusEntry(
            name="Grafana",
            status="unknown" if settings.metrics_enabled else "disabled",
            category="monitoring",
            reason="isolated_on_grafana_net" if settings.metrics_enabled else "monitoring_disabled",
        ),
        ServiceStatusEntry(
            name="PostgreSQL Exporter",
            status=isolated_status,
            category="monitoring",
            reason=isolated_reason,
        ),
        ServiceStatusEntry(
            name="Redis Exporter",
            status=isolated_status,
            category="monitoring",
            reason=isolated_reason,
        ),
    ]

    degraded_reasons: list[str] = []
    if postgres_status != "up":
        degraded_reasons.append("postgresql_unavailable")
    if not redis_ok:
        degraded_reasons.append("redis_unavailable")
    if not litellm_ok:
        degraded_reasons.append("litellm_unavailable")
    if not mock_llm_ok:
        degraded_reasons.append("mock_llm_unavailable")
    if demo_mode and not ollama_ok:
        degraded_reasons.append("ollama_unavailable")
    if metrics_collection.enabled and metrics_collection.status != "healthy":
        degraded_reasons.append(f"metrics_writer_{metrics_collection.status}")
    if quota_recovery.outbox_dead_letter > 0:
        degraded_reasons.append("quota_outbox_dead_letter_present")
    if quota_recovery.inference_unknown > 0:
        degraded_reasons.append("inference_unknown_requests_present")

    deployment_mode = "laptop-demo" if demo_mode else settings.app_env
    overall_status = (
        "ready"
        if (postgres_status == "up" and redis_status == "up" and litellm_status == "up")
        else "degraded"
    )
    if postgres_status != "up" or not redis_ok:
        health_status: Literal["healthy", "degraded", "unavailable"] = "unavailable"
    elif degraded_reasons:
        health_status = "degraded"
    else:
        health_status = "healthy"

    return AdminSystemOverviewResponse(
        status=overall_status,
        health_status=health_status,
        last_checked_at=now,
        postgres=postgres_status,
        redis=redis_status,
        litellm=litellm_status,
        deployment_mode=deployment_mode,
        allowed_gateway_models=allowed_models,
        total_users=total_users,
        active_users=active_users,
        active_refresh_sessions=active_sessions,
        degraded_reasons=degraded_reasons,
        core_services=core_services,
        inference_backends=inference_backends,
        monitoring_services=monitoring_services,
        quota_recovery=quota_recovery,
        metrics_collection=metrics_collection,
        grafana_launch_path="/grafana/",
    )
