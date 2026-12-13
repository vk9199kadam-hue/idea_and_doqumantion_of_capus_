"""Health, liveness, and readiness endpoints."""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Response, status

from app.core.config import Settings, get_settings
from app.schemas.health import HealthResponse, LiveResponse, ReadyResponse
from app.services.health_service import check_dependencies

router = APIRouter(tags=["health"])


@router.get("/health/live", response_model=LiveResponse, status_code=status.HTTP_200_OK)
async def get_liveness(settings: Settings = Depends(get_settings)) -> LiveResponse:
    """Liveness probe returning 200 OK while the FastAPI process is responsive."""
    return LiveResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        timestamp=datetime.now(timezone.utc),
    )


@router.get(
    "/health/ready",
    response_model=ReadyResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadyResponse}},
)
async def get_readiness(
    response: Response,
    settings: Settings = Depends(get_settings),
) -> ReadyResponse:
    """Readiness probe requiring PostgreSQL and Redis within the strict timeout."""
    all_up, components, now = await check_dependencies(settings)
    if not all_up:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadyResponse(
        status="ready" if all_up else "not_ready",
        service=settings.app_name,
        version=settings.app_version,
        timestamp=now,
        components=components,
    )


@router.get("/health", response_model=HealthResponse, status_code=status.HTTP_200_OK)
async def get_health(settings: Settings = Depends(get_settings)) -> HealthResponse:
    """Overall infrastructure health summary without exposing credentials."""
    all_up, components, now = await check_dependencies(settings)
    return HealthResponse(
        status="healthy" if all_up else "degraded",
        service=settings.app_name,
        version=settings.app_version,
        timestamp=now,
        components=components,
    )
