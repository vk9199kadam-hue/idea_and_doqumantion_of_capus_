"""SQLAlchemy ORM model and enums for Step 5 centralized Tier 1 / Tier 2 API keys."""

from datetime import datetime
from enum import Enum
import uuid
from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ApiKeyTier(str, Enum):
    """Supported API key tiers."""

    TIER1 = "tier1"
    TIER2 = "tier2"


class ApiKeyStatus(str, Enum):
    """Lifecycle states for persisted API keys."""

    ACTIVE = "active"
    REVOKED = "revoked"
    ROTATED = "rotated"


class ApiKey(Base):
    """Centralized Tier 1 (service) and Tier 2 (user) API key metadata and HMAC digest."""

    __tablename__ = "api_keys"
    __table_args__ = (
        CheckConstraint(
            "tier IN ('tier1', 'tier2')",
            name="ck_api_keys_tier",
        ),
        CheckConstraint(
            "status IN ('active', 'revoked', 'rotated')",
            name="ck_api_keys_status",
        ),
        CheckConstraint(
            "(tier = 'tier1' AND key_prefix ~ '^vk-campus-[0-9a-f]{12}$') "
            "OR (tier = 'tier2' AND key_prefix ~ '^vk-user-[0-9a-f]{12}$')",
            name="ck_api_keys_prefix_format",
        ),
        CheckConstraint(
            "hmac_key_version >= 1",
            name="ck_api_keys_hmac_key_version",
        ),
        CheckConstraint(
            "(tier = 'tier1' AND owner_user_id IS NULL "
            "AND service_name IS NOT NULL AND length(btrim(service_name)) >= 1) "
            "OR (tier = 'tier2' AND owner_user_id IS NOT NULL AND service_name IS NULL)",
            name="ck_api_keys_tier_ownership",
        ),
        Index("ix_api_keys_tier", "tier"),
        Index("ix_api_keys_owner_user_id", "owner_user_id"),
        Index("ix_api_keys_service_name", "service_name"),
        Index("ix_api_keys_status", "status"),
        Index("ix_api_keys_expires_at", "expires_at"),
        Index("ix_api_keys_hmac_key_version", "hmac_key_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    hmac_key_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    key_prefix: Mapped[str] = mapped_column(String(32), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ApiKeyStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    service_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_models: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    revoked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    rotated_from_key_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="SET NULL"),
        nullable=True,
    )
    replaced_by_key_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("api_keys.id", ondelete="SET NULL"),
        nullable=True,
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revocation_reason: Mapped[str | None] = mapped_column(String(120), nullable=True)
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
