"""Create api_keys table with tier/ownership constraints and soft-revoke privileges.

Revision ID: 0003_api_keys
Revises: 0002_auth_rbac_users
Create Date: 2026-12-15

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0003_api_keys"
down_revision: Union[str, None] = "0002_auth_rbac_users"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "api_keys",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "hmac_key_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column("key_prefix", sa.String(length=32), nullable=False),
        sa.Column("tier", sa.String(length=16), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'active'"),
            nullable=False,
        ),
        sa.Column("owner_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("service_name", sa.String(length=80), nullable=True),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "allowed_models",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("revoked_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rotated_from_key_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("replaced_by_key_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revocation_reason", sa.String(length=120), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("tier IN ('tier1', 'tier2')", name="ck_api_keys_tier"),
        sa.CheckConstraint(
            "status IN ('active', 'revoked', 'rotated')",
            name="ck_api_keys_status",
        ),
        sa.CheckConstraint(
            "(tier = 'tier1' AND key_prefix ~ '^vk-campus-[0-9a-f]{12}$') "
            "OR (tier = 'tier2' AND key_prefix ~ '^vk-user-[0-9a-f]{12}$')",
            name="ck_api_keys_prefix_format",
        ),
        sa.CheckConstraint("hmac_key_version >= 1", name="ck_api_keys_hmac_key_version"),
        sa.CheckConstraint(
            "(tier = 'tier1' AND owner_user_id IS NULL "
            "AND service_name IS NOT NULL AND length(btrim(service_name)) >= 1) "
            "OR (tier = 'tier2' AND owner_user_id IS NOT NULL AND service_name IS NULL)",
            name="ck_api_keys_tier_ownership",
        ),
        sa.ForeignKeyConstraint(["owner_user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["revoked_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["rotated_from_key_id"], ["api_keys.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["replaced_by_key_id"], ["api_keys.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )

    op.create_index("ix_api_keys_tier", "api_keys", ["tier"], unique=False)
    op.create_index("ix_api_keys_owner_user_id", "api_keys", ["owner_user_id"], unique=False)
    op.create_index("ix_api_keys_service_name", "api_keys", ["service_name"], unique=False)
    op.create_index("ix_api_keys_status", "api_keys", ["status"], unique=False)
    op.create_index("ix_api_keys_expires_at", "api_keys", ["expires_at"], unique=False)
    op.create_index(
        "ix_api_keys_hmac_key_version", "api_keys", ["hmac_key_version"], unique=False
    )

    # Override PostgreSQL default privileges so vk_app_user can never DELETE or TRUNCATE api_keys
    op.execute("REVOKE DELETE, TRUNCATE ON TABLE api_keys FROM vk_app_user")
    op.execute("REVOKE DELETE, TRUNCATE ON TABLE api_keys FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE api_keys TO vk_app_user")


def downgrade() -> None:
    op.drop_index("ix_api_keys_hmac_key_version", table_name="api_keys")
    op.drop_index("ix_api_keys_expires_at", table_name="api_keys")
    op.drop_index("ix_api_keys_status", table_name="api_keys")
    op.drop_index("ix_api_keys_service_name", table_name="api_keys")
    op.drop_index("ix_api_keys_owner_user_id", table_name="api_keys")
    op.drop_index("ix_api_keys_tier", table_name="api_keys")
    op.drop_table("api_keys")
