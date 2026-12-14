"""Pydantic schemas for Step 4 administrator user management and audit endpoints."""

from datetime import datetime
from typing import Any
import uuid
from pydantic import BaseModel, EmailStr, Field

from app.models.auth import UserRole


class AdminCreateUserRequest(BaseModel):
    """Admin request to provision a student, teacher, or admin account."""

    email: EmailStr
    full_name: str = Field(..., min_length=2, max_length=160)
    role: UserRole
    password: str = Field(..., min_length=10, max_length=128)
    campus_id: str | None = Field(default=None, min_length=2, max_length=64)
    department: str | None = Field(default=None, max_length=120)
    must_change_password: bool = True


class AdminUpdateUserRequest(BaseModel):
    """Admin partial update payload for user profile, role, active/lock flags."""

    full_name: str | None = Field(default=None, min_length=2, max_length=160)
    department: str | None = Field(default=None, max_length=120)
    campus_id: str | None = Field(default=None, min_length=2, max_length=64)
    role: UserRole | None = None
    is_active: bool | None = None
    is_locked: bool | None = None
    must_change_password: bool | None = None


class AdminResetPasswordRequest(BaseModel):
    """Admin request to assign a temporary password and revoke sessions."""

    temporary_password: str = Field(..., min_length=10, max_length=128)
    must_change_password: bool = True


class AdminUserItemResponse(BaseModel):
    """Sanitized admin view of a user account."""

    id: uuid.UUID
    email: str
    campus_id: str | None = None
    full_name: str
    department: str | None = None
    role: UserRole
    token_version: int
    is_active: bool
    is_locked: bool
    failed_login_attempts: int
    locked_until: datetime | None = None
    must_change_password: bool
    created_by: uuid.UUID | None = None
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    active_sessions_count: int = 0


class AdminUsersPageResponse(BaseModel):
    """Paginated user directory response."""

    items: list[AdminUserItemResponse]
    total: int
    page: int
    page_size: int


class AuditLogItemResponse(BaseModel):
    """Sanitized authentication/RBAC audit log record."""

    id: uuid.UUID
    actor_user_id: uuid.UUID | None = None
    target_user_id: uuid.UUID | None = None
    event_type: str
    outcome: str
    ip_address: str | None = None
    user_agent: str | None = None
    request_id: str | None = None
    details_json: dict[str, Any]
    created_at: datetime


class AuditLogsPageResponse(BaseModel):
    """Paginated audit log response."""

    items: list[AuditLogItemResponse]
    total: int
    page: int
    page_size: int


class AdminSystemOverviewResponse(BaseModel):
    """Admin-only sanitized infrastructure health and active gateway configuration overview."""

    status: str
    postgres: str
    redis: str
    litellm: str
    deployment_mode: str
    allowed_gateway_models: list[str]
    total_users: int
    active_users: int
    active_refresh_sessions: int
