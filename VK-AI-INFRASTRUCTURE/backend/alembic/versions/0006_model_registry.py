"""Create Phase H2 dynamic model registry and append-only configuration audit log tables.

Revision ID: 0006_model_registry
Revises: 0005_monitoring_role_grants
Create Date: 2026-12-16

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0006_model_registry"
down_revision: Union[str, None] = "0005_monitoring_role_grants"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. model_registry
    op.create_table(
        "model_registry",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("alias", sa.String(length=128), nullable=False),
        sa.Column("display_name", sa.String(length=160), nullable=False),
        sa.Column("provider_type", sa.String(length=32), nullable=False),
        sa.Column("upstream_model_id", sa.String(length=255), nullable=False),
        sa.Column("api_base", sa.String(length=512), nullable=False),
        sa.Column("secret_ref", sa.String(length=128), nullable=True),
        sa.Column(
            "context_length",
            sa.Integer(),
            server_default=sa.text("4096"),
            nullable=False,
        ),
        sa.Column(
            "max_output_tokens",
            sa.Integer(),
            server_default=sa.text("1024"),
            nullable=False,
        ),
        sa.Column(
            "supports_streaming",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "supports_reasoning",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "supports_tools",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "student_allowed",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "scope",
            sa.String(length=32),
            server_default=sa.text("'campus'"),
            nullable=False,
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "is_default",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "config_version",
            sa.Integer(),
            server_default=sa.text("1"),
            nullable=False,
        ),
        sa.Column(
            "sync_status",
            sa.String(length=32),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("synced_config_version", sa.Integer(), nullable=True),
        sa.Column("litellm_model_id", sa.String(length=128), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_error", sa.String(length=512), nullable=True),
        sa.Column(
            "health_status",
            sa.String(length=32),
            server_default=sa.text("'unknown'"),
            nullable=False,
        ),
        sa.Column("last_health_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_health_error", sa.String(length=512), nullable=True),
        sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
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
        sa.CheckConstraint(
            "alias = lower(btrim(alias)) AND alias ~ '^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$'",
            name="ck_model_registry_alias_format",
        ),
        sa.CheckConstraint(
            "provider_type IN ('mock_llm', 'ollama', 'external_vllm', 'docker_vllm')",
            name="ck_model_registry_provider_type",
        ),
        sa.CheckConstraint(
            "secret_ref IS NULL OR secret_ref ~ '^[A-Z][A-Z0-9_]{1,127}$'",
            name="ck_model_registry_secret_ref_format",
        ),
        sa.CheckConstraint(
            "context_length >= 256 AND context_length <= 1048576",
            name="ck_model_registry_context_length",
        ),
        sa.CheckConstraint(
            "max_output_tokens >= 1 AND max_output_tokens <= 32768 AND max_output_tokens <= context_length",
            name="ck_model_registry_max_output_tokens",
        ),
        sa.CheckConstraint(
            "scope IN ('campus', 'demo', 'internal')",
            name="ck_model_registry_scope",
        ),
        sa.CheckConstraint(
            "NOT (is_default AND NOT is_active)",
            name="ck_model_registry_default_requires_active",
        ),
        sa.CheckConstraint(
            "config_version >= 1",
            name="ck_model_registry_config_version",
        ),
        sa.CheckConstraint(
            "sync_status IN ('pending', 'synced', 'failed', 'drifted', 'disabled')",
            name="ck_model_registry_sync_status",
        ),
        sa.CheckConstraint(
            "health_status IN ('unknown', 'healthy', 'degraded', 'unavailable')",
            name="ck_model_registry_health_status",
        ),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["updated_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("alias", name="uq_model_registry_alias"),
    )
    op.create_index(
        "ix_model_registry_provider_active",
        "model_registry",
        ["provider_type", "is_active"],
        unique=False,
    )
    op.create_index(
        "ix_model_registry_sync_status",
        "model_registry",
        ["sync_status"],
        unique=False,
    )
    op.create_index(
        "uq_model_registry_active_default_per_scope",
        "model_registry",
        ["scope"],
        unique=True,
        postgresql_where=sa.text("is_default = true AND is_active = true"),
    )

    op.execute("REVOKE ALL ON TABLE model_registry FROM PUBLIC")
    op.execute("REVOKE DELETE, TRUNCATE ON TABLE model_registry FROM vk_app_user")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE model_registry TO vk_app_user")

    # 2. model_registry_audit_logs (append-only, immutable)
    op.create_table(
        "model_registry_audit_logs",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("model_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("model_alias", sa.String(length=128), nullable=False),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("actor_kind", sa.String(length=32), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "diff_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("client_ip", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "config_version >= 1",
            name="ck_model_registry_audit_logs_version",
        ),
        sa.CheckConstraint(
            "action IN ('registered', 'updated', 'activated', 'deactivated', 'set_default', "
            "'health_checked', 'sync_succeeded', 'sync_failed', 'drift_detected')",
            name="ck_model_registry_audit_logs_action",
        ),
        sa.CheckConstraint(
            "actor_kind IN ('admin_user', 'sync_operator', 'system')",
            name="ck_model_registry_audit_logs_actor_kind",
        ),
        sa.ForeignKeyConstraint(["model_id"], ["model_registry.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_model_registry_audit_logs_model_created",
        "model_registry_audit_logs",
        ["model_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_model_registry_audit_logs_created_at",
        "model_registry_audit_logs",
        ["created_at"],
        unique=False,
    )

    op.execute("REVOKE ALL ON TABLE model_registry_audit_logs FROM PUBLIC")
    op.execute(
        "REVOKE UPDATE, DELETE, TRUNCATE ON TABLE model_registry_audit_logs FROM vk_app_user, PUBLIC"
    )
    op.execute("GRANT SELECT, INSERT ON TABLE model_registry_audit_logs TO vk_app_user")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_model_registry_audit_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'model_registry_audit_logs is append-only: % is prohibited', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_model_registry_audit_append_only
        BEFORE UPDATE OR DELETE ON model_registry_audit_logs
        FOR EACH ROW
        EXECUTE FUNCTION prevent_model_registry_audit_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_model_registry_audit_no_truncate
        BEFORE TRUNCATE ON model_registry_audit_logs
        FOR EACH STATEMENT
        EXECUTE FUNCTION prevent_model_registry_audit_mutation();
        """
    )

    # Explicitly preserve least privilege for vk_monitoring_user
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vk_monitoring_user') THEN
                REVOKE ALL ON TABLE model_registry FROM vk_monitoring_user;
                REVOKE ALL ON TABLE model_registry_audit_logs FROM vk_monitoring_user;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.execute(
        "DROP TRIGGER IF EXISTS trg_model_registry_audit_no_truncate ON model_registry_audit_logs"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS trg_model_registry_audit_append_only ON model_registry_audit_logs"
    )
    op.execute("DROP FUNCTION IF EXISTS prevent_model_registry_audit_mutation()")
    op.drop_index(
        "ix_model_registry_audit_logs_created_at", table_name="model_registry_audit_logs"
    )
    op.drop_index(
        "ix_model_registry_audit_logs_model_created", table_name="model_registry_audit_logs"
    )
    op.drop_table("model_registry_audit_logs")

    op.drop_index("uq_model_registry_active_default_per_scope", table_name="model_registry")
    op.drop_index("ix_model_registry_sync_status", table_name="model_registry")
    op.drop_index("ix_model_registry_provider_active", table_name="model_registry")
    op.drop_table("model_registry")
