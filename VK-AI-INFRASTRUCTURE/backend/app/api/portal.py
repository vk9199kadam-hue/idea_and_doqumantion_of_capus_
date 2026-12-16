"""Role-aware portal workspace summary endpoint."""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import _to_public_user
from app.auth.dependencies import get_current_context
from app.auth.gateway_auth import GatewayCallerContext
from app.auth.sessions import AuthenticatedContext
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.auth import RefreshSession
from app.redis.client import get_redis_client
from app.schemas.auth import PortalOverviewResponse
from app.schemas.quotas import PortalQuotaSummary
from app.services.model_registry import filter_caller_models, resolve_callable_models_context
from app.services.quota_engine import read_scope_quota_snapshot
from app.services.quota_policy import QuotaPolicyConfigurationError, resolve_caller_quota_scopes

router = APIRouter(prefix="/api/v1/portal", tags=["portal"])


@router.get("/overview", response_model=PortalOverviewResponse)
async def get_portal_overview(
    ctx: AuthenticatedContext = Depends(get_current_context),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> PortalOverviewResponse:
    """Return role-aware workspace metadata, active session count, and live quota status."""
    now = datetime.now(timezone.utc)
    active_count_stmt = select(func.count(RefreshSession.id)).where(
        RefreshSession.user_id == ctx.user.id,
        RefreshSession.revoked_at.is_(None),
        RefreshSession.expires_at > now,
    )
    active_sessions_count = int((await db.execute(active_count_stmt)).scalar_one() or 0)

    deployed_aliases, _, restricted_aliases = await resolve_callable_models_context(db, settings)
    allowed_models = filter_caller_models(
        user=ctx.user,
        deployed_aliases=deployed_aliases,
        student_restricted_aliases=restricted_aliases,
        key_allowed_models=None,
    )
    deployment_mode = (
        "laptop-demo"
        if "vk-demo-qwen35" in deployed_aliases
        else settings.app_env
    )

    quota_engine_status = "degraded"
    quota_summary: PortalQuotaSummary | None = None
    try:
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
        scopes = await resolve_caller_quota_scopes(caller_ctx, db=db, settings=settings)
        snap = await read_scope_quota_snapshot(get_redis_client(), scope=scopes[0], now=now)
        quota_engine_status = "active" if snap.redis_available else "degraded"
        quota_summary = PortalQuotaSummary(
            quota_engine_status=quota_engine_status,  # type: ignore[arg-type]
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
        )
    except QuotaPolicyConfigurationError:
        quota_engine_status = "degraded"

    return PortalOverviewResponse(
        user=_to_public_user(ctx.user, settings),
        active_sessions_count=active_sessions_count,
        deployment_mode=deployment_mode,
        allowed_models=allowed_models,
        quota_engine_status=quota_engine_status,
        quota_summary=quota_summary,
    )
