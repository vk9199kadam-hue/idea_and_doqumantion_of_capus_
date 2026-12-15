"""SQLAlchemy ORM models and enums for Step 6 quota policies, requests, usage ledger, and outbox."""

from datetime import date, datetime, timezone
from enum import Enum
import uuid
from typing import Any
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.config import (
    MAX_BOUND_DAILY_TOKENS,
    MAX_BOUND_MONTHLY_TOKENS,
    MAX_BOUND_OUTPUT_TOKENS,
    MAX_BOUND_RPM,
    MAX_BOUND_TPM,
)
from app.models.base import Base


class QuotaPolicyScopeType(str, Enum):
    """Supported policy scopes in quota_policies."""

    ROLE_DEFAULT = "role_default"
    TIER1_DEFAULT = "tier1_default"
    TIER2_DEFAULT = "tier2_default"
    USER_OVERRIDE = "user_override"
    API_KEY_OVERRIDE = "api_key_override"


class InferenceRequestState(str, Enum):
    """Durable Step 6 request lifecycle state machine."""

    CREATED = "CREATED"
    RESERVED = "RESERVED"
    INFERENCE_RUNNING = "INFERENCE_RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REJECTED_QUOTA = "REJECTED_QUOTA"
    UNKNOWN = "UNKNOWN"


class UsageLedgerOutcome(str, Enum):
    """Finalized accounting outcome recorded in usage_ledger_events."""

    COMPLETED = "completed"
    FAILED = "failed"
    UNKNOWN_SETTLED = "unknown_settled"


class QuotaOutboxStatus(str, Enum):
    """Delivery states for quota_outbox_events."""

    PENDING = "pending"
    PUBLISHED = "published"
    DEAD_LETTER = "dead_letter"


TERMINAL_INFERENCE_STATES: frozenset[str] = frozenset(
    {
        InferenceRequestState.COMPLETED.value,
        InferenceRequestState.FAILED.value,
        InferenceRequestState.REJECTED_QUOTA.value,
    }
)

VALID_INFERENCE_STATE_TRANSITIONS: dict[str, frozenset[str]] = {
    InferenceRequestState.CREATED.value: frozenset(
        {
            InferenceRequestState.CREATED.value,
            InferenceRequestState.RESERVED.value,
            InferenceRequestState.REJECTED_QUOTA.value,
            InferenceRequestState.FAILED.value,
        }
    ),
    InferenceRequestState.RESERVED.value: frozenset(
        {
            InferenceRequestState.RESERVED.value,
            InferenceRequestState.INFERENCE_RUNNING.value,
            InferenceRequestState.FAILED.value,
            InferenceRequestState.UNKNOWN.value,
        }
    ),
    InferenceRequestState.INFERENCE_RUNNING.value: frozenset(
        {
            InferenceRequestState.INFERENCE_RUNNING.value,
            InferenceRequestState.COMPLETED.value,
            InferenceRequestState.FAILED.value,
            InferenceRequestState.UNKNOWN.value,
        }
    ),
    InferenceRequestState.UNKNOWN.value: frozenset(
        {
            InferenceRequestState.UNKNOWN.value,
            InferenceRequestState.COMPLETED.value,
            InferenceRequestState.FAILED.value,
        }
    ),
    InferenceRequestState.COMPLETED.value: frozenset({InferenceRequestState.COMPLETED.value}),
    InferenceRequestState.FAILED.value: frozenset({InferenceRequestState.FAILED.value}),
    InferenceRequestState.REJECTED_QUOTA.value: frozenset(
        {InferenceRequestState.REJECTED_QUOTA.value}
    ),
}


def calculate_billed_total_tokens(input_tokens: int, output_tokens: int) -> int:
    """Compute billed total tokens without double-counting reasoning tokens already inside output."""
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("Token counts must be non-negative.")
    return int(input_tokens) + int(output_tokens)


def utc_quota_period(ts: datetime | None = None) -> tuple[date, str]:
    """Return canonical UTC (quota_day, quota_month='YYYY-MM') for usage attribution."""
    current = (ts or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return current.date(), current.strftime("%Y-%m")


class QuotaPolicy(Base):
    """Configurable Step 6 quota policy defaults and per-user/per-key overrides."""

    __tablename__ = "quota_policies"
    __table_args__ = (
        CheckConstraint(
            "scope_type IN ('role_default', 'tier1_default', 'tier2_default', 'user_override', 'api_key_override')",
            name="ck_quota_policies_scope_type",
        ),
        CheckConstraint(
            "(scope_type = 'role_default' AND role_name IN ('student', 'teacher', 'admin') "
            "AND user_id IS NULL AND api_key_id IS NULL AND scope_key = 'role:' || role_name) "
            "OR (scope_type = 'tier1_default' AND role_name IS NULL AND user_id IS NULL "
            "AND api_key_id IS NULL AND scope_key = 'tier:tier1') "
            "OR (scope_type = 'tier2_default' AND role_name IS NULL AND user_id IS NULL "
            "AND api_key_id IS NULL AND scope_key = 'tier:tier2') "
            "OR (scope_type = 'user_override' AND role_name IS NULL AND user_id IS NOT NULL "
            "AND api_key_id IS NULL AND scope_key = 'user:' || user_id::text) "
            "OR (scope_type = 'api_key_override' AND role_name IS NULL AND user_id IS NULL "
            "AND api_key_id IS NOT NULL AND scope_key = 'api_key:' || api_key_id::text)",
            name="ck_quota_policies_scope_target",
        ),
        CheckConstraint(
            f"rpm_limit >= 1 AND rpm_limit <= {MAX_BOUND_RPM} "
            f"AND tpm_limit >= 1 AND tpm_limit <= {MAX_BOUND_TPM} "
            f"AND daily_token_limit >= 1 AND daily_token_limit <= {MAX_BOUND_DAILY_TOKENS} "
            f"AND monthly_token_limit >= 1 AND monthly_token_limit <= {MAX_BOUND_MONTHLY_TOKENS} "
            f"AND max_output_tokens >= 1 AND max_output_tokens <= {MAX_BOUND_OUTPUT_TOKENS}",
            name="ck_quota_policies_limits_positive",
        ),
        CheckConstraint(
            "monthly_token_limit >= daily_token_limit",
            name="ck_quota_policies_monthly_gte_daily",
        ),
        UniqueConstraint("scope_key", name="uq_quota_policies_scope_key"),
        Index("ix_quota_policies_scope_type", "scope_type"),
        Index("ix_quota_policies_user_id", "user_id"),
        Index("ix_quota_policies_api_key_id", "api_key_id"),
        Index("ix_quota_policies_is_enabled", "is_enabled"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    scope_type: Mapped[str] = mapped_column(String(32), nullable=False)
    scope_key: Mapped[str] = mapped_column(String(128), nullable=False)
    role_name: Mapped[str | None] = mapped_column(String(32), nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
    )
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="CASCADE"),
        nullable=True,
    )
    rpm_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    tpm_limit: Mapped[int] = mapped_column(BigInteger, nullable=False)
    daily_token_limit: Mapped[int] = mapped_column(BigInteger, nullable=False)
    monthly_token_limit: Mapped[int] = mapped_column(BigInteger, nullable=False)
    max_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    is_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    updated_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class InferenceRequest(Base):
    """Durable Step 6 inference request and conservative reservation lifecycle record."""

    __tablename__ = "inference_requests"
    __table_args__ = (
        CheckConstraint(
            "caller_kind IN ('user', 'service')",
            name="ck_inference_requests_caller_kind",
        ),
        CheckConstraint(
            "auth_method IN ('jwt', 'api_key_tier1', 'api_key_tier2')",
            name="ck_inference_requests_auth_method",
        ),
        CheckConstraint(
            "(auth_method = 'jwt' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier2' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier1' AND caller_kind = 'service' AND user_id IS NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NOT NULL AND length(btrim(service_name)) >= 1)",
            name="ck_inference_requests_attribution",
        ),
        CheckConstraint(
            "status IN ('CREATED', 'RESERVED', 'INFERENCE_RUNNING', 'COMPLETED', 'FAILED', 'REJECTED_QUOTA', 'UNKNOWN')",
            name="ck_inference_requests_status",
        ),
        CheckConstraint(
            "reserved_input_tokens >= 0 AND reserved_output_tokens >= 0 AND reserved_total_tokens >= 0 "
            "AND reserved_total_tokens = reserved_input_tokens + reserved_output_tokens "
            "AND (actual_input_tokens IS NULL OR actual_input_tokens >= 0) "
            "AND (actual_output_tokens IS NULL OR actual_output_tokens >= 0) "
            "AND (actual_reasoning_tokens IS NULL OR actual_reasoning_tokens >= 0) "
            "AND (actual_total_tokens IS NULL OR actual_total_tokens >= 0)",
            name="ck_inference_requests_tokens_non_negative",
        ),
        CheckConstraint(
            "actual_total_tokens IS NULL OR actual_total_tokens = COALESCE(actual_input_tokens, 0)::bigint + COALESCE(actual_output_tokens, 0)::bigint",
            name="ck_inference_requests_actual_total_consistent",
        ),
        UniqueConstraint("request_id", name="uq_inference_requests_request_id"),
        Index("ix_inference_requests_status", "status"),
        Index("ix_inference_requests_user_id", "user_id"),
        Index("ix_inference_requests_api_key_id", "api_key_id"),
        Index("ix_inference_requests_service_name", "service_name"),
        Index("ix_inference_requests_created_at", "created_at"),
        Index("ix_inference_requests_lease_expires_at", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    caller_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    auth_method: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="RESTRICT"),
        nullable=True,
    )
    service_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=InferenceRequestState.CREATED.value,
        server_default=text("'CREATED'"),
    )
    reserved_input_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    reserved_output_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    reserved_total_tokens: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    actual_input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_reasoning_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_total_tokens: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    inference_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class UsageLedgerEvent(Base):
    """Append-only, immutable authoritative token usage ledger event."""

    __tablename__ = "usage_ledger_events"
    __table_args__ = (
        CheckConstraint(
            "caller_kind IN ('user', 'service')",
            name="ck_usage_ledger_events_caller_kind",
        ),
        CheckConstraint(
            "auth_method IN ('jwt', 'api_key_tier1', 'api_key_tier2')",
            name="ck_usage_ledger_events_auth_method",
        ),
        CheckConstraint(
            "(auth_method = 'jwt' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier2' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier1' AND caller_kind = 'service' AND user_id IS NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NOT NULL AND length(btrim(service_name)) >= 1)",
            name="ck_usage_ledger_events_attribution",
        ),
        CheckConstraint(
            "outcome IN ('completed', 'failed', 'unknown_settled')",
            name="ck_usage_ledger_events_outcome",
        ),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND reasoning_tokens >= 0 AND total_tokens >= 0",
            name="ck_usage_ledger_events_tokens_non_negative",
        ),
        CheckConstraint(
            "total_tokens = (input_tokens::bigint + output_tokens::bigint)",
            name="ck_usage_ledger_events_total_no_double_count",
        ),
        CheckConstraint(
            "quota_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'",
            name="ck_usage_ledger_events_quota_month",
        ),
        UniqueConstraint("request_id", name="uq_usage_ledger_events_request_id"),
        UniqueConstraint(
            "inference_request_id", name="uq_usage_ledger_events_inference_request_id"
        ),
        Index("ix_usage_ledger_events_user_period", "user_id", "quota_day", "quota_month"),
        Index("ix_usage_ledger_events_api_key_period", "api_key_id", "quota_day", "quota_month"),
        Index(
            "ix_usage_ledger_events_service_period", "service_name", "quota_day", "quota_month"
        ),
        Index("ix_usage_ledger_events_model", "model"),
        Index("ix_usage_ledger_events_quota_day", "quota_day"),
        Index("ix_usage_ledger_events_quota_month", "quota_month"),
        Index("ix_usage_ledger_events_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    inference_request_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("inference_requests.id", ondelete="RESTRICT"),
        nullable=False,
    )
    caller_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    auth_method: Mapped[str] = mapped_column(String(32), nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    api_key_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="RESTRICT"),
        nullable=True,
    )
    service_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    input_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    reasoning_tokens: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    total_tokens: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    quota_day: Mapped[date] = mapped_column(Date, nullable=False)
    quota_month: Mapped[str] = mapped_column(String(7), nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class QuotaOutboxEvent(Base):
    """Transactional outbox record for future idempotent Redis reconciliation."""

    __tablename__ = "quota_outbox_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'published', 'dead_letter')",
            name="ck_quota_outbox_events_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_quota_outbox_events_attempt_count"),
        UniqueConstraint("event_id", name="uq_quota_outbox_events_event_id"),
        UniqueConstraint("request_id", "event_type", name="uq_quota_outbox_events_req_type"),
        Index("ix_quota_outbox_events_status_retry", "status", "next_retry_at", "created_at"),
        Index("ix_quota_outbox_events_request_id", "request_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    event_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    request_id: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default=QuotaOutboxStatus.PENDING.value,
        server_default=text("'pending'"),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
