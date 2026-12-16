"""Dynamic model registry business logic, SSRF checks, audit logging, and runtime resolution."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
import uuid

from fastapi import status
from sqlalchemy import desc, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import sanitize_audit_details, write_audit_log
from app.auth.dependencies import Step4APIError
from app.core.config import Settings
from app.models.auth import User
from app.models.model_registry import (
    ModelActorKind,
    ModelAuditAction,
    ModelHealthStatus,
    ModelRegistry,
    ModelRegistryAuditLog,
    ModelSyncStatus,
)
from app.schemas.model_registry import (
    ModelRegistryAuditItemResponse,
    ModelRegistryCreateRequest,
    ModelRegistryHealthResponse,
    ModelRegistryItemResponse,
    ModelRegistryListResponse,
    ModelRegistryUpdateRequest,
)
from app.services.ssrf_guard import (
    EndpointHealthResult,
    SsrfValidationError,
    check_model_endpoint_health,
    validate_model_endpoint_for_provider,
)

_FORBIDDEN_SECRET_REF_NAMES = frozenset(
    {
        "LITELLM_ADMIN_KEY",
        "LITELLM_MASTER_KEY",
        "LITELLM_SALT_KEY",
        "JWT_SECRET_KEY",
        "CSRF_SECRET_KEY",
        "API_KEY_HMAC_SECRET",
        "POSTGRES_PASSWORD",
        "VK_DB_MIGRATION_PASSWORD",
        "VK_DB_APP_PASSWORD",
        "REDIS_PASSWORD",
        "DATABASE_URL",
        "MIGRATION_DATABASE_URL",
        "REDIS_URL",
    }
)


def _validate_secret_ref_safety(secret_ref: str | None) -> str | None:
    if secret_ref is None:
        return None
    clean = secret_ref.strip()
    if not clean:
        return None
    if clean in _FORBIDDEN_SECRET_REF_NAMES:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="forbidden_secret_ref",
            message=f"Secret reference '{clean}' is reserved for core control-plane credentials.",
        )
    return clean


def to_model_registry_item(row: ModelRegistry) -> ModelRegistryItemResponse:
    is_drifted = (
        row.sync_status == ModelSyncStatus.DRIFTED.value
        or (
            row.is_active
            and row.sync_status == ModelSyncStatus.SYNCED.value
            and row.synced_config_version is not None
            and int(row.synced_config_version) != int(row.config_version)
        )
    )
    return ModelRegistryItemResponse(
        id=row.id,
        alias=row.alias,
        display_name=row.display_name,
        provider_type=row.provider_type,
        upstream_model_id=row.upstream_model_id,
        api_base=row.api_base,
        secret_ref=row.secret_ref,
        has_secret_ref=bool(row.secret_ref),
        context_length=int(row.context_length),
        max_output_tokens=int(row.max_output_tokens),
        supports_streaming=bool(row.supports_streaming),
        supports_reasoning=bool(row.supports_reasoning),
        supports_tools=bool(row.supports_tools),
        student_allowed=bool(row.student_allowed),
        scope=row.scope,
        is_active=bool(row.is_active),
        is_default=bool(row.is_default),
        config_version=int(row.config_version),
        sync_status=row.sync_status,
        synced_config_version=(
            int(row.synced_config_version) if row.synced_config_version is not None else None
        ),
        is_drifted=is_drifted,
        litellm_model_id=row.litellm_model_id,
        last_synced_at=row.last_synced_at,
        last_sync_error=row.last_sync_error,
        health_status=row.health_status,
        last_health_checked_at=row.last_health_checked_at,
        last_health_error=row.last_health_error,
        deactivated_at=row.deactivated_at,
        created_by_user_id=row.created_by_user_id,
        updated_by_user_id=row.updated_by_user_id,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def to_model_audit_item(row: ModelRegistryAuditLog) -> ModelRegistryAuditItemResponse:
    return ModelRegistryAuditItemResponse(
        id=row.id,
        model_id=row.model_id,
        model_alias=row.model_alias,
        config_version=int(row.config_version),
        action=row.action,
        actor_kind=row.actor_kind,
        actor_user_id=row.actor_user_id,
        diff_summary=dict(row.diff_summary or {}),
        client_ip=row.client_ip,
        created_at=row.created_at,
    )


async def append_model_registry_audit(
    db: AsyncSession,
    *,
    model: ModelRegistry,
    action: ModelAuditAction,
    actor_kind: ModelActorKind,
    actor_user_id: uuid.UUID | None,
    diff_summary: dict[str, Any] | None = None,
    client_ip: str | None = None,
    also_auth_audit: bool = True,
) -> ModelRegistryAuditLog:
    """Append an immutable model_registry_audit_logs row (+ optional auth_audit_logs event)."""
    sanitized_diff = sanitize_audit_details(diff_summary or {})
    entry = ModelRegistryAuditLog(
        model_id=model.id,
        model_alias=model.alias,
        config_version=int(model.config_version),
        action=action.value,
        actor_kind=actor_kind.value,
        actor_user_id=actor_user_id,
        diff_summary=sanitized_diff,
        client_ip=client_ip,
    )
    db.add(entry)
    if also_auth_audit:
        await write_audit_log(
            db,
            event_type=f"model_registry_{action.value}",
            outcome="failure" if action == ModelAuditAction.SYNC_FAILED else "success",
            actor_user_id=actor_user_id,
            target_user_id=None,
            ip_address=client_ip,
            details={
                "model_id": str(model.id),
                "model_alias": model.alias,
                "config_version": int(model.config_version),
                "provider_type": model.provider_type,
                "sync_status": model.sync_status,
                **sanitized_diff,
            },
        )
    return entry


async def _get_model_or_404(
    db: AsyncSession, model_id: uuid.UUID, *, for_update: bool = False
) -> ModelRegistry:
    stmt = select(ModelRegistry).where(ModelRegistry.id == model_id)
    if for_update:
        stmt = stmt.with_for_update()
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise Step4APIError(
            status_code=status.HTTP_404_NOT_FOUND,
            error_type="model_not_found",
            message="Registered model was not found.",
        )
    return row


async def list_registered_models(
    db: AsyncSession,
    *,
    provider_type: str | None = None,
    is_active: bool | None = None,
) -> ModelRegistryListResponse:
    stmt = select(ModelRegistry).order_by(ModelRegistry.scope.asc(), ModelRegistry.alias.asc())
    if provider_type:
        stmt = stmt.where(ModelRegistry.provider_type == provider_type)
    if is_active is not None:
        stmt = stmt.where(ModelRegistry.is_active.is_(is_active))
    rows = list((await db.execute(stmt)).scalars().all())
    items = [to_model_registry_item(r) for r in rows]
    return ModelRegistryListResponse(
        items=items,
        total=len(items),
        active_count=sum(1 for i in items if i.is_active),
        synced_count=sum(1 for i in items if i.sync_status == ModelSyncStatus.SYNCED.value),
        drifted_count=sum(1 for i in items if i.is_drifted),
        failed_sync_count=sum(1 for i in items if i.sync_status == ModelSyncStatus.FAILED.value),
    )


async def register_model(
    db: AsyncSession,
    *,
    body: ModelRegistryCreateRequest,
    actor_user_id: uuid.UUID,
    settings: Settings,
    client_ip: str | None = None,
) -> ModelRegistry:
    """Register a new model cleanly with SSRF checks; starts inactive + pending until synced."""
    secret_ref = _validate_secret_ref_safety(body.secret_ref)
    try:
        validated_url = validate_model_endpoint_for_provider(
            provider_type=body.provider_type.value,
            api_base=body.api_base,
            settings=settings,
        )
    except SsrfValidationError as exc:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="ssrf_policy_violation",
            message=str(exc),
        ) from exc

    row = ModelRegistry(
        alias=body.alias,
        display_name=body.display_name.strip(),
        provider_type=body.provider_type.value,
        upstream_model_id=body.upstream_model_id.strip(),
        api_base=validated_url.normalized_url,
        secret_ref=secret_ref,
        context_length=body.context_length,
        max_output_tokens=body.max_output_tokens,
        supports_streaming=body.supports_streaming,
        supports_reasoning=body.supports_reasoning,
        supports_tools=body.supports_tools,
        student_allowed=body.student_allowed,
        scope=body.scope.value,
        is_active=False,
        is_default=False,
        config_version=1,
        sync_status=ModelSyncStatus.PENDING.value,
        health_status=ModelHealthStatus.UNKNOWN.value,
        created_by_user_id=actor_user_id,
        updated_by_user_id=actor_user_id,
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        raise Step4APIError(
            status_code=status.HTTP_409_CONFLICT,
            error_type="model_alias_exists",
            message=f"Model alias '{body.alias}' is already registered.",
        ) from exc

    await append_model_registry_audit(
        db,
        model=row,
        action=ModelAuditAction.REGISTERED,
        actor_kind=ModelActorKind.ADMIN_USER,
        actor_user_id=actor_user_id,
        diff_summary={
            "upstream_model_id": row.upstream_model_id,
            "api_base": row.api_base,
            "secret_ref": row.secret_ref,
            "scope": row.scope,
            "context_length": row.context_length,
            "max_output_tokens": row.max_output_tokens,
        },
        client_ip=client_ip,
    )
    await db.commit()
    await db.refresh(row)
    return row


async def update_registered_model(
    db: AsyncSession,
    *,
    model_id: uuid.UUID,
    body: ModelRegistryUpdateRequest,
    actor_user_id: uuid.UUID,
    settings: Settings,
    client_ip: str | None = None,
) -> ModelRegistry:
    row = await _get_model_or_404(db, model_id, for_update=True)
    changes: dict[str, Any] = {}

    if body.display_name is not None:
        clean_dn = body.display_name.strip()
        if clean_dn != row.display_name:
            changes["display_name"] = {"from": row.display_name, "to": clean_dn}
            row.display_name = clean_dn

    if body.upstream_model_id is not None:
        clean_up = body.upstream_model_id.strip()
        if clean_up != row.upstream_model_id:
            changes["upstream_model_id"] = {"from": row.upstream_model_id, "to": clean_up}
            row.upstream_model_id = clean_up

    if body.api_base is not None:
        try:
            validated_url = validate_model_endpoint_for_provider(
                provider_type=row.provider_type,
                api_base=body.api_base,
                settings=settings,
            )
        except SsrfValidationError as exc:
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="ssrf_policy_violation",
                message=str(exc),
            ) from exc
        if validated_url.normalized_url != row.api_base:
            changes["api_base"] = {"from": row.api_base, "to": validated_url.normalized_url}
            row.api_base = validated_url.normalized_url

    if body.clear_secret_ref:
        if row.secret_ref is not None:
            changes["secret_ref"] = {"from": row.secret_ref, "to": None}
            row.secret_ref = None
    elif body.secret_ref is not None:
        checked_ref = _validate_secret_ref_safety(body.secret_ref)
        if checked_ref != row.secret_ref:
            changes["secret_ref"] = {"from": row.secret_ref, "to": checked_ref}
            row.secret_ref = checked_ref

    new_ctx = body.context_length if body.context_length is not None else int(row.context_length)
    new_max_out = (
        body.max_output_tokens if body.max_output_tokens is not None else int(row.max_output_tokens)
    )
    if new_max_out > new_ctx:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="invalid_model_bounds",
            message="max_output_tokens must not exceed context_length.",
        )
    if new_ctx != int(row.context_length):
        changes["context_length"] = {"from": int(row.context_length), "to": new_ctx}
        row.context_length = new_ctx
    if new_max_out != int(row.max_output_tokens):
        changes["max_output_tokens"] = {"from": int(row.max_output_tokens), "to": new_max_out}
        row.max_output_tokens = new_max_out

    for field_name in (
        "supports_streaming",
        "supports_reasoning",
        "supports_tools",
        "student_allowed",
    ):
        val = getattr(body, field_name)
        if val is not None and bool(val) != bool(getattr(row, field_name)):
            changes[field_name] = {"from": bool(getattr(row, field_name)), "to": bool(val)}
            setattr(row, field_name, bool(val))

    if changes:
        row.config_version = int(row.config_version) + 1
        row.updated_by_user_id = actor_user_id
        row.sync_status = (
            ModelSyncStatus.PENDING.value if row.is_active else ModelSyncStatus.DISABLED.value
        )
        row.last_sync_error = None
        await append_model_registry_audit(
            db,
            model=row,
            action=ModelAuditAction.UPDATED,
            actor_kind=ModelActorKind.ADMIN_USER,
            actor_user_id=actor_user_id,
            diff_summary=changes,
            client_ip=client_ip,
        )
        await db.commit()
        await db.refresh(row)

    return row


async def activate_registered_model(
    db: AsyncSession,
    *,
    model_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    settings: Settings,
    client_ip: str | None = None,
) -> ModelRegistry:
    row = await _get_model_or_404(db, model_id, for_update=True)
    # Re-validate SSRF constraints before allowing activation (closes policy tightening gaps)
    try:
        validate_model_endpoint_for_provider(
            provider_type=row.provider_type,
            api_base=row.api_base,
            settings=settings,
        )
    except SsrfValidationError as exc:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="ssrf_policy_violation",
            message=f"Cannot activate model due to egress policy: {exc}",
        ) from exc

    if not row.is_active:
        row.is_active = True
        row.deactivated_at = None
        row.config_version = int(row.config_version) + 1
        row.sync_status = ModelSyncStatus.PENDING.value
        row.last_sync_error = None
        row.updated_by_user_id = actor_user_id
        await append_model_registry_audit(
            db,
            model=row,
            action=ModelAuditAction.ACTIVATED,
            actor_kind=ModelActorKind.ADMIN_USER,
            actor_user_id=actor_user_id,
            diff_summary={"is_active": True},
            client_ip=client_ip,
        )
        await db.commit()
        await db.refresh(row)
    return row


async def deactivate_registered_model(
    db: AsyncSession,
    *,
    model_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    client_ip: str | None = None,
) -> ModelRegistry:
    """Safely deactivate model: rejects new requests, clears default, never kills active Step 6 settlement."""
    row = await _get_model_or_404(db, model_id, for_update=True)
    if row.is_active or row.is_default:
        was_default = bool(row.is_default)
        row.is_active = False
        row.is_default = False
        row.deactivated_at = datetime.now(timezone.utc)
        row.config_version = int(row.config_version) + 1
        row.sync_status = ModelSyncStatus.DISABLED.value
        row.updated_by_user_id = actor_user_id
        await append_model_registry_audit(
            db,
            model=row,
            action=ModelAuditAction.DEACTIVATED,
            actor_kind=ModelActorKind.ADMIN_USER,
            actor_user_id=actor_user_id,
            diff_summary={"is_active": False, "cleared_default": was_default},
            client_ip=client_ip,
        )
        await db.commit()
        await db.refresh(row)
    return row


async def set_default_registered_model(
    db: AsyncSession,
    *,
    model_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    client_ip: str | None = None,
) -> ModelRegistry:
    """Atomically switch active default model within one scope without violating unique index."""
    row = await _get_model_or_404(db, model_id, for_update=True)
    if not row.is_active:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="model_inactive",
            message="Only an active model can be marked as default.",
        )

    if not row.is_default:
        await db.execute(
            update(ModelRegistry)
            .where(
                ModelRegistry.scope == row.scope,
                ModelRegistry.is_default.is_(True),
                ModelRegistry.id != row.id,
            )
            .values(is_default=False, updated_by_user_id=actor_user_id)
        )
        await db.flush()
        row.is_default = True
        row.config_version = int(row.config_version) + 1
        row.updated_by_user_id = actor_user_id
        await append_model_registry_audit(
            db,
            model=row,
            action=ModelAuditAction.SET_DEFAULT,
            actor_kind=ModelActorKind.ADMIN_USER,
            actor_user_id=actor_user_id,
            diff_summary={"scope": row.scope, "is_default": True},
            client_ip=client_ip,
        )
        await db.commit()
        await db.refresh(row)
    return row


async def run_model_health_check(
    db: AsyncSession,
    *,
    model_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    settings: Settings,
    client_ip: str | None = None,
    transport_override=None,
    resolver=None,
    force: bool = False,
) -> ModelRegistryHealthResponse:
    """Run rate-limited bounded SSRF-safe health check (<=3s, zero quota usage)."""
    row = await _get_model_or_404(db, model_id, for_update=True)
    now = datetime.now(timezone.utc)
    cooldown = int(settings.model_health_check_min_interval_seconds)
    if (
        not force
        and cooldown > 0
        and row.last_health_checked_at is not None
        and (now - row.last_health_checked_at) < timedelta(seconds=cooldown)
    ):
        return ModelRegistryHealthResponse(
            model=to_model_registry_item(row),
            probe_status_code=None,
            rate_limited=True,
        )

    result: EndpointHealthResult = await check_model_endpoint_health(
        provider_type=row.provider_type,
        api_base=row.api_base,
        secret_ref=row.secret_ref,
        settings=settings,
        resolver=resolver,
        transport_override=transport_override,
    )
    row.health_status = result.health_status
    row.last_health_checked_at = now
    row.last_health_error = result.error_message[:512] if result.error_message else None
    row.updated_by_user_id = actor_user_id

    await append_model_registry_audit(
        db,
        model=row,
        action=ModelAuditAction.HEALTH_CHECKED,
        actor_kind=ModelActorKind.ADMIN_USER,
        actor_user_id=actor_user_id,
        diff_summary={
            "health_status": result.health_status,
            "probe_status_code": result.status_code,
        },
        client_ip=client_ip,
        also_auth_audit=False,
    )
    await db.commit()
    await db.refresh(row)
    return ModelRegistryHealthResponse(
        model=to_model_registry_item(row),
        probe_status_code=result.status_code,
        rate_limited=False,
    )


async def list_model_audit_logs(
    db: AsyncSession,
    *,
    model_id: uuid.UUID | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[ModelRegistryAuditLog], int]:
    base_stmt = select(ModelRegistryAuditLog)
    count_stmt = select(func.count(ModelRegistryAuditLog.id))
    if model_id is not None:
        base_stmt = base_stmt.where(ModelRegistryAuditLog.model_id == model_id)
        count_stmt = count_stmt.where(ModelRegistryAuditLog.model_id == model_id)
    total = int((await db.execute(count_stmt)).scalar_one() or 0)
    rows = list(
        (
            await db.execute(
                base_stmt.order_by(desc(ModelRegistryAuditLog.created_at))
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return rows, total


async def resolve_callable_models_context(
    db: AsyncSession, settings: Settings
) -> tuple[set[str], set[str], set[str]]:
    """Return (deployed_aliases, deactivated_aliases, student_restricted_aliases) safely.

    Preserves Steps 1-7 ALLOWED_GATEWAY_MODELS compatibility while strictly enforcing
    model_registry lifecycle (active+synced additions and explicit deactivation blocks).
    """
    baseline_env_models = set(settings.parsed_allowed_gateway_models)
    rows = list((await db.execute(select(ModelRegistry))).scalars().all())
    if not rows:
        restricted = {"vk-campus-reasoning"} if not settings.student_allow_reasoning else set()
        return baseline_env_models, set(), restricted

    by_alias = {r.alias: r for r in rows}
    deactivated_aliases = {r.alias for r in rows if not r.is_active}
    synced_active_aliases = {
        r.alias
        for r in rows
        if r.is_active and r.sync_status == ModelSyncStatus.SYNCED.value
    }
    unsynced_active_aliases = {
        r.alias
        for r in rows
        if r.is_active and r.sync_status != ModelSyncStatus.SYNCED.value
    }

    # Built-in YAML aliases remain callable unless registered and deactivated/unsynced in registry.
    deployed = (baseline_env_models - deactivated_aliases - unsynced_active_aliases) | synced_active_aliases

    restricted: set[str] = set()
    for alias in deployed:
        reg = by_alias.get(alias)
        if reg is not None:
            if not reg.student_allowed:
                restricted.add(alias)
        elif alias == "vk-campus-reasoning" and not settings.student_allow_reasoning:
            restricted.add(alias)
    return deployed, deactivated_aliases, restricted


def filter_caller_models(
    *,
    user: User | None,
    deployed_aliases: set[str],
    student_restricted_aliases: set[str],
    key_allowed_models: list[str] | None,
) -> list[str]:
    """Compute sorted callable aliases for JWT, Tier 1, or Tier 2 callers."""
    eligible = set(deployed_aliases)
    if user is not None and user.role == "student":
        eligible -= student_restricted_aliases
    if key_allowed_models is None:
        return sorted(eligible)
    return sorted(m for m in key_allowed_models if m in eligible and m != "*")
