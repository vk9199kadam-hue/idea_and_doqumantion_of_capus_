"""Pydantic schemas for Phase H2 dynamic model registry, lifecycle, health, and audit APIs."""

from datetime import datetime
import re
from typing import Any
import uuid

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.model_registry import (
    ModelActorKind,
    ModelAuditAction,
    ModelHealthStatus,
    ModelProviderType,
    ModelScope,
    ModelSyncStatus,
)

_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$")
_SECRET_REF_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,127}$")
_RAW_SECRET_PREFIXES = ("sk-", "vk-campus-", "vk-user-", "bearer ", "ghp_")


class ModelRegistryCreateRequest(BaseModel):
    """Admin request to register a new model entry in model_registry."""

    alias: str = Field(..., min_length=3, max_length=128)
    display_name: str = Field(..., min_length=2, max_length=160)
    provider_type: ModelProviderType
    upstream_model_id: str = Field(..., min_length=2, max_length=255)
    api_base: str = Field(..., min_length=5, max_length=512)
    secret_ref: str | None = Field(default=None, max_length=128)
    context_length: int = Field(default=4096, ge=256, le=1_048_576)
    max_output_tokens: int = Field(default=1024, ge=1, le=32_768)
    supports_streaming: bool = True
    supports_reasoning: bool = False
    supports_tools: bool = False
    student_allowed: bool = True
    scope: ModelScope = ModelScope.CAMPUS

    @field_validator("alias")
    @classmethod
    def normalize_and_validate_alias(cls, value: str) -> str:
        clean = value.strip().lower()
        if clean == "*" or not _ALIAS_RE.fullmatch(clean):
            raise ValueError(
                "alias must be 3-128 lowercase chars matching ^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$."
            )
        return clean

    @field_validator("secret_ref")
    @classmethod
    def validate_secret_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            return None
        lowered = clean.lower()
        if lowered.startswith(_RAW_SECRET_PREFIXES) or not _SECRET_REF_RE.fullmatch(clean):
            raise ValueError(
                "secret_ref must be an uppercase env reference name (e.g. VLLM_API_KEY), never a raw key."
            )
        return clean

    @model_validator(mode="after")
    def validate_output_vs_context(self) -> "ModelRegistryCreateRequest":
        if self.max_output_tokens > self.context_length:
            raise ValueError("max_output_tokens must not exceed context_length.")
        return self


class ModelRegistryUpdateRequest(BaseModel):
    """Admin partial update for mutable model registry metadata (bumps config_version)."""

    display_name: str | None = Field(default=None, min_length=2, max_length=160)
    upstream_model_id: str | None = Field(default=None, min_length=2, max_length=255)
    api_base: str | None = Field(default=None, min_length=5, max_length=512)
    secret_ref: str | None = Field(default=None, max_length=128)
    clear_secret_ref: bool = False
    context_length: int | None = Field(default=None, ge=256, le=1_048_576)
    max_output_tokens: int | None = Field(default=None, ge=1, le=32_768)
    supports_streaming: bool | None = None
    supports_reasoning: bool | None = None
    supports_tools: bool | None = None
    student_allowed: bool | None = None

    @field_validator("secret_ref")
    @classmethod
    def validate_secret_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            return None
        lowered = clean.lower()
        if lowered.startswith(_RAW_SECRET_PREFIXES) or not _SECRET_REF_RE.fullmatch(clean):
            raise ValueError(
                "secret_ref must be an uppercase env reference name (e.g. VLLM_API_KEY), never a raw key."
            )
        return clean


class ModelRegistryItemResponse(BaseModel):
    """Safe admin representation of a registered model (never includes raw secrets)."""

    id: uuid.UUID
    alias: str
    display_name: str
    provider_type: ModelProviderType
    upstream_model_id: str
    api_base: str
    secret_ref: str | None
    has_secret_ref: bool
    context_length: int
    max_output_tokens: int
    supports_streaming: bool
    supports_reasoning: bool
    supports_tools: bool
    student_allowed: bool
    scope: ModelScope
    is_active: bool
    is_default: bool
    config_version: int
    sync_status: ModelSyncStatus
    synced_config_version: int | None
    is_drifted: bool
    litellm_model_id: str | None
    last_synced_at: datetime | None
    last_sync_error: str | None
    health_status: ModelHealthStatus
    last_health_checked_at: datetime | None
    last_health_error: str | None
    deactivated_at: datetime | None
    created_by_user_id: uuid.UUID | None
    updated_by_user_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class ModelRegistryListResponse(BaseModel):
    """Paginated/filtered list of registered models + summary counts."""

    items: list[ModelRegistryItemResponse]
    total: int
    active_count: int
    synced_count: int
    drifted_count: int
    failed_sync_count: int


class ModelRegistryAuditItemResponse(BaseModel):
    """Immutable audit log item for model registry changes and sync transitions."""

    id: uuid.UUID
    model_id: uuid.UUID
    model_alias: str
    config_version: int
    action: ModelAuditAction
    actor_kind: ModelActorKind
    actor_user_id: uuid.UUID | None
    diff_summary: dict[str, Any]
    client_ip: str | None
    created_at: datetime


class ModelRegistryAuditListResponse(BaseModel):
    """Paginated audit log list."""

    items: list[ModelRegistryAuditItemResponse]
    total: int


class ModelRegistryHealthResponse(BaseModel):
    """Result of an explicit bounded health probe."""

    model: ModelRegistryItemResponse
    probe_status_code: int | None = None
    rate_limited: bool = False
