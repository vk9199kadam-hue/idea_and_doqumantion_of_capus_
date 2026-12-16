"""Step 7.3 administrator monitoring proxy-session endpoints for Grafana."""

import uuid
from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import sanitize_user_agent, write_audit_log
from app.auth.csrf import CSRFValidationError, verify_cookie_csrf
from app.auth.dependencies import Step4APIError, get_optional_redis, require_roles
from app.auth.grafana_proxy import (
    GRAFANA_PROXY_COOKIE_NAME,
    GRAFANA_PROXY_COOKIE_PATH,
    GrafanaForbiddenError,
    create_grafana_proxy_token,
    store_grafana_proxy_session,
    validate_grafana_proxy_session,
)
from app.auth.rate_limit import resolve_client_ip
from app.auth.sessions import (
    AuthServiceUnavailableError,
    AuthenticatedContext,
    AuthenticationError,
)
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.schemas.admin import GrafanaSessionResponse
from app.services.metrics import record_auth_event

router = APIRouter(prefix="/api/v1/admin/monitoring", tags=["admin-monitoring"])
_admin_dep = require_roles("admin")


def _request_id(request: Request) -> str:
    return request.headers.get("x-request-id", "").strip()[:128] or str(uuid.uuid4())


@router.post("/grafana-session", response_model=GrafanaSessionResponse)
async def create_grafana_session(
    request: Request,
    response: Response,
    ctx: AuthenticatedContext = Depends(_admin_dep),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> GrafanaSessionResponse:
    """Mint a short-lived signed HttpOnly cookie allowing an admin through Nginx /grafana/."""
    try:
        verify_cookie_csrf(request, settings)
    except CSRFValidationError as exc:
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="csrf_failed",
            message=str(exc),
        ) from exc

    redis_client = get_optional_redis()
    try:
        proxy_token, jti, ttl_seconds = create_grafana_proxy_token(
            user_id=ctx.user.id,
            family_id=ctx.session.family_id,
            session_id=ctx.session.id,
            role=ctx.user.role,
            token_version=ctx.user.token_version,
            settings=settings,
        )
        await store_grafana_proxy_session(
            redis_client,
            jti=jti,
            family_id=ctx.session.family_id,
            session_id=ctx.session.id,
            ttl_seconds=ttl_seconds,
        )
    except GrafanaForbiddenError as exc:
        record_auth_event(auth_type="grafana_proxy", outcome="blocked")
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="forbidden",
            message=str(exc),
        ) from exc
    except AuthServiceUnavailableError as exc:
        record_auth_event(auth_type="grafana_proxy", outcome="unavailable")
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="monitoring_auth_unavailable",
            message=str(exc),
        ) from exc

    record_auth_event(auth_type="grafana_proxy", outcome="success")
    await write_audit_log(
        db,
        event_type="grafana_proxy_session_created",
        outcome="success",
        actor_user_id=ctx.user.id,
        target_user_id=ctx.user.id,
        ip_address=resolve_client_ip(request, settings),
        user_agent=sanitize_user_agent(request.headers.get("User-Agent")),
        request_id=_request_id(request),
        details={"grafana_jti": jti, "expires_in": ttl_seconds},
    )
    await db.commit()

    response.set_cookie(
        key=GRAFANA_PROXY_COOKIE_NAME,
        value=proxy_token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.auth_cookie_secure,
        path=GRAFANA_PROXY_COOKIE_PATH,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"

    return GrafanaSessionResponse(
        status="grafana_session_active",
        expires_in=ttl_seconds,
        grafana_path="/grafana/",
    )


@router.get("/auth-check")
async def check_grafana_proxy_auth(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Verify vk_grafana_proxy_session cookie for Nginx auth_request (fail closed)."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"

    raw_cookie = request.cookies.get(GRAFANA_PROXY_COOKIE_NAME, "").strip()
    redis_client = get_optional_redis()
    try:
        await validate_grafana_proxy_session(
            db,
            redis_client,
            raw_cookie=raw_cookie,
            settings=settings,
        )
    except AuthServiceUnavailableError as exc:
        record_auth_event(auth_type="grafana_proxy", outcome="unavailable")
        raise Step4APIError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="monitoring_auth_unavailable",
            message=str(exc),
        ) from exc
    except GrafanaForbiddenError as exc:
        record_auth_event(auth_type="grafana_proxy", outcome="blocked")
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="forbidden",
            message=str(exc),
        ) from exc
    except AuthenticationError as exc:
        record_auth_event(auth_type="grafana_proxy", outcome="failure")
        raise Step4APIError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            error_type="unauthorized",
            message=str(exc),
        ) from exc

    record_auth_event(auth_type="grafana_proxy", outcome="success")
    return {"status": "authorized"}
