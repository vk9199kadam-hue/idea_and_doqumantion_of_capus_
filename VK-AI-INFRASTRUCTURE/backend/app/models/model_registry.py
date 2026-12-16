"""SQLAlchemy ORM models and enums for Phase H2 dynamic model registry and append-only audit logs."""

from datetime import datetime
from enum import Enum
from typing import Any
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ModelProviderType(str, Enum):
    """Supported upstream inference provider types managed through LiteLLM."""

    MOCK_LLM = "mock_llm"
    OLLAMA = "ollama"
    EXTERNAL_VLLM = "external_vllm"
    DOCKER_VLLM = "docker_vllm"


class ModelSyncStatus(str, Enum):
    """Synchronization states between PostgreSQL model_registry and LiteLLM."""

    PENDING = "pending"
    SYNCED = "synced"
    FAILED = "failed"
    DRIFTED = "drifted"
    DISABLED = "disabled"


class ModelHealthStatus(str, Enum):
    """Bounded readiness states reported by health checks."""

    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class ModelScope(str, Enum):
    """Applicable deployment scopes for registered model defaults."""

    CAMPUS = "campus"
    DEMO = "demo"
    INTERNAL = "internal"


class ModelAuditAction(str, Enum):
    """Audited lifecycle and sync events for model_registry_audit_logs."""

    REGISTERED = "registered"
    UPDATED = "updated"
    ACTIVATED = "activated"
    DEACTIVATED = "deactivated"
    SET_DEFAULT = "set_default"
    HEALTH_CHECKED = "health_checked"
    SYNC_SUCCEEDED = "sync_succeeded"
    SYNC_FAILED = "sync_failed"
    DRIFT_DETECTED = "drift_detected"


class ModelActorKind(str, Enum):
    """Actor classification for model configuration audit entries."""

    ADMIN_USER = "admin_user"
    SYNC_OPERATOR = "sync_operator"
    SYSTEM = "system"


class ModelRegistry(Base):
    """Centralized authoritative model catalog and lifecycle state (Phase H2)."""

    __tablename__ = "model_registry"
    __table_args__ = (
        CheckConstraint(
            "alias = lower(btrim(alias)) AND alias ~ '^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$'",
            name="ck_model_registry_alias_format",
        ),
        CheckConstraint(
            "provider_type IN ('mock_llm', 'ollama', 'external_vllm', 'docker_vllm')",
            name="ck_model_registry_provider_type",
        ),
        CheckConstraint(
            "secret_ref IS NULL OR secret_ref ~ '^[A-Z][A-Z0-9_]{1,127}$'",
            name="ck_model_registry_secret_ref_format",
        ),
        CheckConstraint(
            "context_length >= 256 AND context_length <= 1048576",
            name="ck_model_registry_context_length",
        ),
        CheckConstraint(
            "max_output_tokens >= 1 AND max_output_tokens <= 32768 AND max_output_tokens <= context_length",
            name="ck_model_registry_max_output_tokens",
        ),
        CheckConstraint(
            "scope IN ('campus', 'demo', 'internal')",
            name="ck_model_registry_scope",
        ),
        CheckConstraint(
            "NOT (is_default AND NOT is_active)",
            name="ck_model_registry_default_requires_active",
        ),
        CheckConstraint(
            "config_version >= 1",
            name="ck_model_registry_config_version",
        ),
        CheckConstraint(
            "sync_status IN ('pending', 'synced', 'failed', 'drifted', 'disabled')",
            name="ck_model_registry_sync_status",
        ),
        CheckConstraint(
            "health_status IN ('unknown', 'healthy', 'degraded', 'unavailable')",
            name="ck_model_registry_health_status",
        ),
        Index("ix_model_registry_provider_active", "provider_type", "is_active"),
        Index("ix_model_registry_sync_status", "sync_status"),
        Index(
            "uq_model_registry_active_default_per_scope",
            "scope",
            unique=True,
            postgresql_where=text("is_default = true AND is_active = true"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    alias: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(160), nullable=False)
    provider_type: Mapped[str] = mapped_column(String(32), nullable=False)
    upstream_model_id: Mapped[str] = mapped_column(String(255), nullable=False)
    api_base: Mapped[str] = mapped_column(String(512), nullable=False)
    secret_ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    context_length: Mapped[int] = mapped_column(
        Integer, nullable=False, default=4096, server_default=text("4096")
    )
    max_output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1024, server_default=text("1024")
    )
    supports_streaming: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    supports_reasoning: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    supports_tools: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    student_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    scope: Mapped[str] = mapped_column(
        String(32), nullable=False, default=ModelScope.CAMPUS.value, server_default=text("'campus'")
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    config_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    sync_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ModelSyncStatus.PENDING.value,
        server_default=text("'pending'"),
    )
    synced_config_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    litellm_model_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    health_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ModelHealthStatus.UNKNOWN.value,
        server_default=text("'unknown'"),
    )
    last_health_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_health_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ModelRegistryAuditLog(Base):
    """Immutable append-only audit trail for model_registry configuration and sync events."""

    __tablename__ = "model_registry_audit_logs"
    __table_args__ = (
        CheckConstraint(
            "config_version >= 1",
            name="ck_model_registry_audit_logs_version",
        ),
        CheckConstraint(
            "action IN ('registered', 'updated', 'activated', 'deactivated', 'set_default', "
            "'health_checked', 'sync_succeeded', 'sync_failed', 'drift_detected')",
            name="ck_model_registry_audit_logs_action",
        ),
        CheckConstraint(
            "actor_kind IN ('admin_user', 'sync_operator', 'system')",
            name="ck_model_registry_audit_logs_actor_kind",
        ),
        Index("ix_model_registry_audit_logs_model_created", "model_id", "created_at"),
        Index("ix_model_registry_audit_logs_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    model_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("model_registry.id", ondelete="RESTRICT"),
        nullable=False,
    )
    model_alias: Mapped[str] = mapped_column(String(128), nullable=False)
    config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    diff_summary: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
