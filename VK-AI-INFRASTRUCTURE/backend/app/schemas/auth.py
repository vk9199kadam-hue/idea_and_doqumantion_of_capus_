"""Pydantic schemas for Step 4 centralized authentication endpoints."""

from datetime import datetime
from typing import Literal
import uuid
from pydantic import BaseModel, EmailStr, Field

from app.models.auth import UserRole
from app.schemas.quotas import PortalQuotaSummary


class UserPublicResponse(BaseModel):
    """Sanitized user representation (never includes hashes or internal tokens)."""

    id: uuid.UUID
    email: str
    campus_id: str | None = None
    full_name: str
    department: str | None = None
    role: UserRole
    is_active: bool
    is_locked: bool
    must_change_password: bool
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    allowed_models: list[str] = Field(default_factory=list)


class LoginRequest(BaseModel):
    """Email and password login request."""

    email: EmailStr
    password: str = Field(..., min_length=1, max_length=256)
    client_mode: Literal["browser", "api"] = "browser"


class RefreshRequest(BaseModel):
    """Optional JSON body for explicit non-browser API-client refresh calls."""

    refresh_token: str | None = Field(default=None, min_length=16, max_length=512)
    client_mode: Literal["browser", "api"] = "browser"


class LogoutRequest(BaseModel):
    """Optional JSON body for API-client single-session logout."""

    refresh_token: str | None = Field(default=None, min_length=16, max_length=512)


class ChangePasswordRequest(BaseModel):
    """Self-service password rotation request."""

    current_password: str = Field(..., min_length=1, max_length=256)
    new_password: str = Field(..., min_length=10, max_length=128)


class TokenAuthResponse(BaseModel):
    """Issued access token + user context (refresh_token omitted in browser cookie mode)."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    csrf_token: str | None = None
    refresh_token: str | None = None
    user: UserPublicResponse


class AuthActionStatusResponse(BaseModel):
    """Simple confirmation payload for logout and password-change endpoints."""

    status: str
    revoked_sessions: int | None = None


class PortalOverviewResponse(BaseModel):
    """Sanitized workspace summary for authenticated Student, Teacher, or Admin users."""

    user: UserPublicResponse
    active_sessions_count: int
    deployment_mode: str
    allowed_models: list[str]
    quota_engine_status: str = "active"
    quota_summary: PortalQuotaSummary | None = None
