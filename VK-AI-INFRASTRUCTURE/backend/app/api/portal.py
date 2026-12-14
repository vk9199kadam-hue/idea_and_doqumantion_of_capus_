"""Role-aware portal workspace summary endpoint."""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import _to_public_user
from app.auth.dependencies import get_allowed_models_for_user, get_current_context
from app.auth.sessions import AuthenticatedContext
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.auth import RefreshSession
from app.schemas.auth import PortalOverviewResponse

router = APIRouter(prefix="/api/v1/portal", tags=["portal"])


@router.get("/overview", response_model=PortalOverviewResponse)
async def get_portal_overview(
    ctx: AuthenticatedContext = Depends(get_current_context),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> PortalOverviewResponse:
    """Return role-aware workspace metadata and active session count for the caller."""
    now = datetime.now(timezone.utc)
    active_count_stmt = select(func.count(RefreshSession.id)).where(
        RefreshSession.user_id == ctx.user.id,
        RefreshSession.revoked_at.is_(None),
        RefreshSession.expires_at > now,
    )
    active_sessions_count = int((await db.execute(active_count_stmt)).scalar_one() or 0)

    allowed_models = get_allowed_models_for_user(ctx.user, settings)
    deployment_mode = (
        "laptop-demo"
        if "vk-demo-qwen35" in settings.parsed_allowed_gateway_models
        else settings.app_env
    )

    return PortalOverviewResponse(
        user=_to_public_user(ctx.user, settings),
        active_sessions_count=active_sessions_count,
        deployment_mode=deployment_mode,
        allowed_models=allowed_models,
        quota_engine_status="step5_6_pending",
    )
