"""Administrator-only dynamic model registry endpoints (Phase H2)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_api_keys import _require_admin_portal_jwt
from app.auth.dependencies import Step4APIError
from app.auth.rate_limit import resolve_client_ip
from app.auth.sessions import AuthenticatedContext
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.model_registry import ModelProviderType, ModelRegistry
from app.schemas.model_registry import (
    ModelRegistryAuditListResponse,
    ModelRegistryCreateRequest,
    ModelRegistryHealthResponse,
    ModelRegistryItemResponse,
    ModelRegistryListResponse,
    ModelRegistryUpdateRequest,
)
from app.services.model_registry import (
    activate_registered_model,
    deactivate_registered_model,
    list_model_audit_logs,
    list_registered_models,
    register_model,
    run_model_health_check,
    set_default_registered_model,
    to_model_audit_item,
    to_model_registry_item,
    update_registered_model,
)

router = APIRouter(prefix="/api/v1/admin/models", tags=["admin-models"])


@router.get("", response_model=ModelRegistryListResponse)
async def get_admin_models(
    provider_type: ModelProviderType | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    _ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
) -> ModelRegistryListResponse:
    """List registered models and sync/drift counters for the administrator console."""
    return await list_registered_models(
        db,
        provider_type=provider_type.value if provider_type is not None else None,
        is_active=is_active,
    )


@router.post("", response_model=ModelRegistryItemResponse, status_code=status.HTTP_201_CREATED)
async def create_admin_model(
    body: ModelRegistryCreateRequest,
    request: Request,
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ModelRegistryItemResponse:
    """Register a new model endpoint with SSRF validation (starts inactive until synced)."""
    row = await register_model(
        db,
        body=body,
        actor_user_id=ctx.user.id,
        settings=settings,
        client_ip=resolve_client_ip(request, settings),
    )
    return to_model_registry_item(row)


@router.get("/audit", response_model=ModelRegistryAuditListResponse)
async def get_all_model_audit_logs(
    model_id: uuid.UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
) -> ModelRegistryAuditListResponse:
    """Read immutable model registry audit events across all models or filtered by model_id."""
    rows, total = await list_model_audit_logs(db, model_id=model_id, limit=limit, offset=offset)
    return ModelRegistryAuditListResponse(
        items=[to_model_audit_item(r) for r in rows],
        total=total,
    )


@router.get("/{model_id}", response_model=ModelRegistryItemResponse)
async def get_admin_model_detail(
    model_id: uuid.UUID,
    _ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
) -> ModelRegistryItemResponse:
    """Retrieve one registered model record (never exposes raw upstream secret values)."""
    row = (await db.execute(select(ModelRegistry).where(ModelRegistry.id == model_id))).scalar_one_or_none()
    if row is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="model_not_found",
            message="Registered model was not found.",
        )
    return to_model_registry_item(row)


@router.patch("/{model_id}", response_model=ModelRegistryItemResponse)
async def patch_admin_model(
    model_id: uuid.UUID,
    body: ModelRegistryUpdateRequest,
    request: Request,
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ModelRegistryItemResponse:
    """Update mutable model registry metadata and mark config_version drift if active."""
    row = await update_registered_model(
        db,
        model_id=model_id,
        body=body,
        actor_user_id=ctx.user.id,
        settings=settings,
        client_ip=resolve_client_ip(request, settings),
    )
    return to_model_registry_item(row)


@router.post("/{model_id}/activate", response_model=ModelRegistryItemResponse)
async def post_activate_model(
    model_id: uuid.UUID,
    request: Request,
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ModelRegistryItemResponse:
    """Re-validate SSRF constraints and enable the model for LiteLLM synchronization."""
    row = await activate_registered_model(
        db,
        model_id=model_id,
        actor_user_id=ctx.user.id,
        settings=settings,
        client_ip=resolve_client_ip(request, settings),
    )
    return to_model_registry_item(row)


@router.post("/{model_id}/deactivate", response_model=ModelRegistryItemResponse)
async def post_deactivate_model(
    model_id: uuid.UUID,
    request: Request,
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ModelRegistryItemResponse:
    """Deactivate a model for new inference while allowing in-flight Step 6 settlements to complete."""
    row = await deactivate_registered_model(
        db,
        model_id=model_id,
        actor_user_id=ctx.user.id,
        client_ip=resolve_client_ip(request, settings),
    )
    return to_model_registry_item(row)


@router.post("/{model_id}/default", response_model=ModelRegistryItemResponse)
async def post_set_default_model(
    model_id: uuid.UUID,
    request: Request,
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ModelRegistryItemResponse:
    """Set an active registered model as the unique default within its scope."""
    row = await set_default_registered_model(
        db,
        model_id=model_id,
        actor_user_id=ctx.user.id,
        client_ip=resolve_client_ip(request, settings),
    )
    return to_model_registry_item(row)


@router.post("/{model_id}/health-check", response_model=ModelRegistryHealthResponse)
async def post_model_health_check(
    model_id: uuid.UUID,
    request: Request,
    force: bool = Query(default=False),
    ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> ModelRegistryHealthResponse:
    """Run a bounded (<=3s), redirect-blocked, SSRF-pinned upstream health check."""
    return await run_model_health_check(
        db,
        model_id=model_id,
        actor_user_id=ctx.user.id,
        settings=settings,
        client_ip=resolve_client_ip(request, settings),
        force=force,
    )


@router.get("/{model_id}/audit", response_model=ModelRegistryAuditListResponse)
async def get_single_model_audit_logs(
    model_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _ctx: AuthenticatedContext = Depends(_require_admin_portal_jwt),
    db: AsyncSession = Depends(get_db_session),
) -> ModelRegistryAuditListResponse:
    """Read immutable audit history for one specific registered model."""
    rows, total = await list_model_audit_logs(db, model_id=model_id, limit=limit, offset=offset)
    return ModelRegistryAuditListResponse(
        items=[to_model_audit_item(r) for r in rows],
        total=total,
    )
