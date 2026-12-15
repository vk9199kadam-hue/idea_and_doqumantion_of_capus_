"""Pydantic schemas for Step 5 Phase 5.4 administrator Tier 1 API key management."""

from datetime import datetime, timezone
import re
import uuid
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.api_keys import ApiKeyStatus, ApiKeyTier

_SERVICE_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,79}$")
MAX_TIER1_EXPIRY_DAYS = 3650
DEFAULT_TIER2_EXPIRY_DAYS = 90
MAX_TIER2_EXPIRY_DAYS = 365
MAX_TIER2_ACTIVE_KEYS_PER_USER = 10


class AdminCreateTier1ApiKeyRequest(BaseModel):
    """Strict request schema for creating an internal Tier 1 college service API key."""

    model_config = ConfigDict(extra="forbid")

    service_name: str = Field(..., min_length=2, max_length=80)
    name: str = Field(..., min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    allowed_models: list[str] | None = Field(default=None, max_length=20)
    expires_in_days: int | None = Field(default=None, ge=1, le=MAX_TIER1_EXPIRY_DAYS)
    expires_at: datetime | None = None

    @field_validator("service_name")
    @classmethod
    def validate_service_name(cls, value: str) -> str:
        cleaned = value.strip()
        if _SERVICE_NAME_PATTERN.fullmatch(cleaned) is None:
            raise ValueError(
                "service_name must be 2-80 lowercase characters matching ^[a-z0-9][a-z0-9_-]{1,79}$."
            )
        return cleaned

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("name must contain at least 2 visible characters.")
        return cleaned

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @field_validator("expires_at")
    @classmethod
    def normalize_expires_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("expires_at must include an explicit timezone offset (e.g. Z).")
        return value.astimezone(timezone.utc)


class AdminRevokeApiKeyRequest(BaseModel):
    """Optional validated revocation metadata for admin key revocation."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, min_length=2, max_length=120)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("reason must contain at least 2 visible characters.")
        return cleaned


class AdminApiKeyItemResponse(BaseModel):
    """Sanitized API key metadata returned by admin list, detail, and revoke endpoints."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    key_prefix: str
    tier: ApiKeyTier
    status: ApiKeyStatus
    effective_status: str
    is_expired: bool
    hmac_key_version: int
    service_name: str | None = None
    owner_user_id: uuid.UUID | None = None
    name: str
    description: str | None = None
    allowed_models: list[str] | None = None
    effective_allowed_models: list[str]
    created_by_user_id: uuid.UUID | None = None
    revoked_by_user_id: uuid.UUID | None = None
    rotated_from_key_id: uuid.UUID | None = None
    replaced_by_key_id: uuid.UUID | None = None
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revocation_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class AdminApiKeyCreateResponse(AdminApiKeyItemResponse):
    """Creation-only response containing the raw one-time Tier 1 API key."""

    api_key: str


class AdminApiKeyPageResponse(BaseModel):
    """Paginated list of sanitized API key metadata records."""

    items: list[AdminApiKeyItemResponse]
    total: int
    page: int
    page_size: int


class UserCreateTier2ApiKeyRequest(BaseModel):
    """Strict request schema for creating a personal Tier 2 developer API key."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    allowed_models: list[str] | None = Field(default=None, max_length=20)
    expires_in_days: int | None = Field(default=None, ge=1, le=MAX_TIER2_EXPIRY_DAYS)
    expires_at: datetime | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("name must contain at least 2 visible characters.")
        return cleaned

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @field_validator("expires_at")
    @classmethod
    def normalize_expires_at(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("expires_at must include an explicit timezone offset (e.g. Z).")
        return value.astimezone(timezone.utc)


class UserRevokeApiKeyRequest(BaseModel):
    """Optional validated revocation metadata for owner Tier 2 revocation."""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, min_length=2, max_length=120)

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("reason must contain at least 2 visible characters.")
        return cleaned


class UserApiKeyItemResponse(BaseModel):
    """Sanitized personal Tier 2 API key metadata returned to the owning user."""

    model_config = ConfigDict(extra="forbid")

    id: uuid.UUID
    key_prefix: str
    tier: ApiKeyTier
    status: ApiKeyStatus
    effective_status: str
    is_expired: bool
    hmac_key_version: int
    owner_user_id: uuid.UUID
    name: str
    description: str | None = None
    allowed_models: list[str] | None = None
    effective_allowed_models: list[str]
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    revocation_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class UserApiKeyCreateResponse(UserApiKeyItemResponse):
    """Creation-only response containing the one-time raw Tier 2 API key."""

    api_key: str


class UserApiKeyPageResponse(BaseModel):
    """Paginated list of the authenticated user's personal Tier 2 API keys."""

    items: list[UserApiKeyItemResponse]
    total: int
    page: int
    page_size: int
