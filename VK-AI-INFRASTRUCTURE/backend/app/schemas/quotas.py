"""Pydantic schemas for Phase 6.6 user usage APIs, portal quota summary, and admin quota policies."""

from datetime import datetime
import re
from typing import Literal
import uuid
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.api_keys import ApiKeyTier
from app.models.auth import UserRole

_SAFE_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9:_-]{1,32}$")


class ScopeQuotaStatusResponse(BaseModel):
    """Live quota allowance, remaining headroom, and reset windows for one scope."""

    scope_id: str
    scope_kind: str
    policy_source: str
    rpm_limit: int
    rpm_used: int
    rpm_remaining: int
    tpm_limit: int
    tpm_used: int
    tpm_remaining: int
    daily_token_limit: int
    daily_tokens_used: int
    daily_tokens_remaining: int
    monthly_token_limit: int
    monthly_tokens_used: int
    monthly_tokens_remaining: int
    max_output_tokens: int
    quota_day: str
    quota_month: str
    rpm_reset_at: datetime
    tpm_reset_at: datetime
    daily_reset_at: datetime
    monthly_reset_at: datetime


class PortalQuotaSummary(BaseModel):
    """Compact live quota summary embedded in /api/v1/portal/overview."""

    quota_engine_status: Literal["active", "degraded"]
    policy_source: str
    rpm_limit: int
    rpm_used: int
    rpm_remaining: int
    tpm_limit: int
    tpm_used: int
    tpm_remaining: int
    daily_token_limit: int
    daily_tokens_used: int
    daily_tokens_remaining: int
    monthly_token_limit: int
    monthly_tokens_used: int
    monthly_tokens_remaining: int
    max_output_tokens: int
    quota_day: str
    quota_month: str


class UserUsageSummaryResponse(BaseModel):
    """Authenticated user's live Redis headroom and durable PostgreSQL ledger totals."""

    user_id: uuid.UUID
    role: UserRole
    quota_engine_status: Literal["active", "degraded"]
    quota_day: str
    quota_month: str
    user_scope: ScopeQuotaStatusResponse
    today_requests: int
    today_input_tokens: int
    today_output_tokens: int
    today_reasoning_tokens: int
    today_total_tokens: int
    month_requests: int
    month_input_tokens: int
    month_output_tokens: int
    month_reasoning_tokens: int
    month_total_tokens: int


class UserApiKeyUsageResponse(BaseModel):
    """Personal Tier 2 API key usage alongside its enforced shared owner-user budget."""

    api_key_id: uuid.UUID
    key_prefix: str
    name: str
    tier: ApiKeyTier
    status: str
    quota_engine_status: Literal["active", "degraded"]
    quota_day: str
    quota_month: str
    key_scope: ScopeQuotaStatusResponse
    owner_user_scope: ScopeQuotaStatusResponse
    shared_user_budget_note: str
    today_key_requests: int
    today_key_total_tokens: int
    month_key_requests: int
    month_key_total_tokens: int


class QuotaPolicyUpsertRequest(BaseModel):
    """Strict validated admin payload for role defaults, user overrides, or key overrides."""

    model_config = ConfigDict(extra="forbid")

    rpm_limit: int = Field(..., ge=1)
    tpm_limit: int = Field(..., ge=1)
    daily_token_limit: int = Field(..., ge=1)
    monthly_token_limit: int = Field(..., ge=1)
    max_output_tokens: int = Field(..., ge=1)
    is_enabled: bool = True
    notes: str | None = Field(default=None, max_length=500)

    @field_validator("notes")
    @classmethod
    def normalize_notes(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None

    @model_validator(mode="after")
    def check_monthly_gte_daily(self) -> "QuotaPolicyUpsertRequest":
        if self.monthly_token_limit < self.daily_token_limit:
            raise ValueError("monthly_token_limit must be greater than or equal to daily_token_limit.")
        return self


class QuotaPolicyItemResponse(BaseModel):
    """Sanitized quota_policies database record returned by admin endpoints."""

    id: uuid.UUID
    scope_type: str
    scope_key: str
    role_name: str | None = None
    user_id: uuid.UUID | None = None
    api_key_id: uuid.UUID | None = None
    rpm_limit: int
    tpm_limit: int
    daily_token_limit: int
    monthly_token_limit: int
    max_output_tokens: int
    is_enabled: bool
    notes: str | None = None
    created_at: datetime
    updated_at: datetime


class QuotaLimitsSnapshot(BaseModel):
    """Serialized limit configuration values for defaults/ceilings inspection."""

    rpm_limit: int
    tpm_limit: int
    daily_token_limit: int
    monthly_token_limit: int
    max_output_tokens: int


class QuotaPolicyPageResponse(BaseModel):
    """Paginated list of database quota policies plus configured defaults and deployment ceilings."""

    items: list[QuotaPolicyItemResponse]
    total: int
    page: int
    page_size: int
    configurable_defaults: dict[str, QuotaLimitsSnapshot]
    safety_ceilings: QuotaLimitsSnapshot


class QuotaPolicyDeleteResponse(BaseModel):
    """Confirmation payload after removing a user or API key quota override."""

    status: Literal["deleted"] = "deleted"
    scope_type: str
    scope_key: str


class AdminUsageSummaryItem(BaseModel):
    """Single aggregated usage bucket across durable usage_ledger_events."""

    group_key: str
    caller_kind: str
    auth_method: str
    user_id: uuid.UUID | None = None
    user_email: str | None = None
    user_role: str | None = None
    api_key_id: uuid.UUID | None = None
    service_name: str | None = None
    model: str | None = None
    request_count: int
    completed_count: int
    failed_count: int
    unknown_settled_count: int
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    total_tokens: int


class AdminUsageTotals(BaseModel):
    """Grand totals matching the filtered ledger query."""

    request_count: int
    completed_count: int
    failed_count: int
    unknown_settled_count: int
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    total_tokens: int


class AdminUsageSummaryResponse(BaseModel):
    """Paginated administrative usage analytics across services, users, roles, and models."""

    items: list[AdminUsageSummaryItem]
    totals: AdminUsageTotals
    total: int
    page: int
    page_size: int
    group_by: Literal["caller", "model", "service", "user"]


class QuotaReconcileRequest(BaseModel):
    """Optional validated parameters for explicit admin Redis-from-PostgreSQL rebuild."""

    model_config = ConfigDict(extra="forbid")

    namespace: str = Field(default="quota", min_length=1, max_length=32)
    reason: str | None = Field(default=None, max_length=160)

    @field_validator("namespace")
    @classmethod
    def validate_namespace(cls, value: str) -> str:
        cleaned = value.strip()
        if _SAFE_NAMESPACE_RE.fullmatch(cleaned) is None:
            raise ValueError("namespace must match ^[A-Za-z0-9:_-]{1,32}$.")
        return cleaned

    @field_validator("reason")
    @classmethod
    def normalize_reason(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None


class QuotaReconcileResponse(BaseModel):
    """Result summary returned by POST /api/v1/admin/quotas/reconcile."""

    executed: bool
    reason: str
    epoch: int
    quota_day: str
    quota_month: str
    scopes_rebuilt: int
    journal_entries_replayed: int
    superseded_outbox_count: int
