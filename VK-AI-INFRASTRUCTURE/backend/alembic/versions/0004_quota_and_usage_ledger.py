"""Create Step 6 quota policies, inference requests, immutable usage ledger, and outbox tables.

Revision ID: 0004_quota_and_usage_ledger
Revises: 0003_api_keys
Create Date: 2026-12-15

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0004_quota_and_usage_ledger"
down_revision: Union[str, None] = "0003_api_keys"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. quota_policies
    op.create_table(
        "quota_policies",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("scope_type", sa.String(length=32), nullable=False),
        sa.Column("scope_key", sa.String(length=128), nullable=False),
        sa.Column("role_name", sa.String(length=32), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("api_key_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("rpm_limit", sa.Integer(), nullable=False),
        sa.Column("tpm_limit", sa.BigInteger(), nullable=False),
        sa.Column("daily_token_limit", sa.BigInteger(), nullable=False),
        sa.Column("monthly_token_limit", sa.BigInteger(), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column("notes", sa.Text(), nullable=True),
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
            "scope_type IN ('role_default', 'tier1_default', 'tier2_default', 'user_override', 'api_key_override')",
            name="ck_quota_policies_scope_type",
        ),
        sa.CheckConstraint(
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
        sa.CheckConstraint(
            "rpm_limit >= 1 AND rpm_limit <= 1000000 "
            "AND tpm_limit >= 1 AND tpm_limit <= 1000000000 "
            "AND daily_token_limit >= 1 AND daily_token_limit <= 10000000000 "
            "AND monthly_token_limit >= 1 AND monthly_token_limit <= 100000000000 "
            "AND max_output_tokens >= 1 AND max_output_tokens <= 32768",
            name="ck_quota_policies_limits_positive",
        ),
        sa.CheckConstraint(
            "monthly_token_limit >= daily_token_limit",
            name="ck_quota_policies_monthly_gte_daily",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["updated_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scope_key", name="uq_quota_policies_scope_key"),
    )
    op.create_index("ix_quota_policies_scope_type", "quota_policies", ["scope_type"], unique=False)
    op.create_index("ix_quota_policies_user_id", "quota_policies", ["user_id"], unique=False)
    op.create_index("ix_quota_policies_api_key_id", "quota_policies", ["api_key_id"], unique=False)
    op.create_index("ix_quota_policies_is_enabled", "quota_policies", ["is_enabled"], unique=False)

    op.execute("REVOKE ALL ON TABLE quota_policies FROM PUBLIC")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE quota_policies TO vk_app_user")

    # 2. inference_requests
    op.create_table(
        "inference_requests",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("caller_kind", sa.String(length=16), nullable=False),
        sa.Column("auth_method", sa.String(length=32), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("api_key_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("service_name", sa.String(length=80), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'CREATED'"),
            nullable=False,
        ),
        sa.Column(
            "reserved_input_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "reserved_output_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "reserved_total_tokens",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("actual_input_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_output_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_reasoning_tokens", sa.Integer(), nullable=True),
        sa.Column("actual_total_tokens", sa.BigInteger(), nullable=True),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("inference_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_type", sa.String(length=64), nullable=True),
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
            "caller_kind IN ('user', 'service')",
            name="ck_inference_requests_caller_kind",
        ),
        sa.CheckConstraint(
            "auth_method IN ('jwt', 'api_key_tier1', 'api_key_tier2')",
            name="ck_inference_requests_auth_method",
        ),
        sa.CheckConstraint(
            "(auth_method = 'jwt' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier2' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier1' AND caller_kind = 'service' AND user_id IS NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NOT NULL AND length(btrim(service_name)) >= 1)",
            name="ck_inference_requests_attribution",
        ),
        sa.CheckConstraint(
            "status IN ('CREATED', 'RESERVED', 'INFERENCE_RUNNING', 'COMPLETED', 'FAILED', 'REJECTED_QUOTA', 'UNKNOWN')",
            name="ck_inference_requests_status",
        ),
        sa.CheckConstraint(
            "reserved_input_tokens >= 0 AND reserved_output_tokens >= 0 AND reserved_total_tokens >= 0 "
            "AND reserved_total_tokens = reserved_input_tokens + reserved_output_tokens "
            "AND (actual_input_tokens IS NULL OR actual_input_tokens >= 0) "
            "AND (actual_output_tokens IS NULL OR actual_output_tokens >= 0) "
            "AND (actual_reasoning_tokens IS NULL OR actual_reasoning_tokens >= 0) "
            "AND (actual_total_tokens IS NULL OR actual_total_tokens >= 0)",
            name="ck_inference_requests_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "actual_total_tokens IS NULL OR actual_total_tokens = COALESCE(actual_input_tokens, 0)::bigint + COALESCE(actual_output_tokens, 0)::bigint",
            name="ck_inference_requests_actual_total_consistent",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("request_id", name="uq_inference_requests_request_id"),
    )
    op.create_index("ix_inference_requests_status", "inference_requests", ["status"], unique=False)
    op.create_index("ix_inference_requests_user_id", "inference_requests", ["user_id"], unique=False)
    op.create_index("ix_inference_requests_api_key_id", "inference_requests", ["api_key_id"], unique=False)
    op.create_index("ix_inference_requests_service_name", "inference_requests", ["service_name"], unique=False)
    op.create_index("ix_inference_requests_created_at", "inference_requests", ["created_at"], unique=False)
    op.create_index(
        "ix_inference_requests_lease_expires_at",
        "inference_requests",
        ["lease_expires_at"],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_inference_request_transition()
        RETURNS trigger AS $$
        BEGIN
            IF NEW.status = OLD.status THEN
                RETURN NEW;
            END IF;
            IF OLD.status = 'CREATED' AND NEW.status IN ('RESERVED', 'REJECTED_QUOTA', 'FAILED') THEN
                RETURN NEW;
            ELSIF OLD.status = 'RESERVED' AND NEW.status IN ('INFERENCE_RUNNING', 'FAILED', 'UNKNOWN') THEN
                RETURN NEW;
            ELSIF OLD.status = 'INFERENCE_RUNNING' AND NEW.status IN ('COMPLETED', 'FAILED', 'UNKNOWN') THEN
                RETURN NEW;
            ELSIF OLD.status = 'UNKNOWN' AND NEW.status IN ('COMPLETED', 'FAILED') THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'Invalid inference_requests state transition: % -> %', OLD.status, NEW.status;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_inference_requests_state_transition
        BEFORE UPDATE ON inference_requests
        FOR EACH ROW
        EXECUTE FUNCTION enforce_inference_request_transition();
        """
    )

    op.execute("REVOKE ALL ON TABLE inference_requests FROM PUBLIC")
    op.execute("REVOKE DELETE, TRUNCATE ON TABLE inference_requests FROM vk_app_user")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE inference_requests TO vk_app_user")

    # 3. usage_ledger_events (append-only, immutable)
    op.create_table(
        "usage_ledger_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("inference_request_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("caller_kind", sa.String(length=16), nullable=False),
        sa.Column("auth_method", sa.String(length=32), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("api_key_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("service_name", sa.String(length=80), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("outcome", sa.String(length=32), nullable=False),
        sa.Column(
            "input_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "output_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "reasoning_tokens",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "total_tokens",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("quota_day", sa.Date(), nullable=False),
        sa.Column("quota_month", sa.String(length=7), nullable=False),
        sa.Column(
            "metadata_json",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "caller_kind IN ('user', 'service')",
            name="ck_usage_ledger_events_caller_kind",
        ),
        sa.CheckConstraint(
            "auth_method IN ('jwt', 'api_key_tier1', 'api_key_tier2')",
            name="ck_usage_ledger_events_auth_method",
        ),
        sa.CheckConstraint(
            "(auth_method = 'jwt' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier2' AND caller_kind = 'user' AND user_id IS NOT NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NULL) "
            "OR (auth_method = 'api_key_tier1' AND caller_kind = 'service' AND user_id IS NULL "
            "AND api_key_id IS NOT NULL AND service_name IS NOT NULL AND length(btrim(service_name)) >= 1)",
            name="ck_usage_ledger_events_attribution",
        ),
        sa.CheckConstraint(
            "outcome IN ('completed', 'failed', 'unknown_settled')",
            name="ck_usage_ledger_events_outcome",
        ),
        sa.CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND reasoning_tokens >= 0 AND total_tokens >= 0",
            name="ck_usage_ledger_events_tokens_non_negative",
        ),
        sa.CheckConstraint(
            "total_tokens = (input_tokens::bigint + output_tokens::bigint)",
            name="ck_usage_ledger_events_total_no_double_count",
        ),
        sa.CheckConstraint(
            "quota_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'",
            name="ck_usage_ledger_events_quota_month",
        ),
        sa.ForeignKeyConstraint(
            ["inference_request_id"], ["inference_requests.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("request_id", name="uq_usage_ledger_events_request_id"),
        sa.UniqueConstraint(
            "inference_request_id", name="uq_usage_ledger_events_inference_request_id"
        ),
    )
    op.create_index(
        "ix_usage_ledger_events_user_period",
        "usage_ledger_events",
        ["user_id", "quota_day", "quota_month"],
        unique=False,
    )
    op.create_index(
        "ix_usage_ledger_events_api_key_period",
        "usage_ledger_events",
        ["api_key_id", "quota_day", "quota_month"],
        unique=False,
    )
    op.create_index(
        "ix_usage_ledger_events_service_period",
        "usage_ledger_events",
        ["service_name", "quota_day", "quota_month"],
        unique=False,
    )
    op.create_index("ix_usage_ledger_events_model", "usage_ledger_events", ["model"], unique=False)
    op.create_index(
        "ix_usage_ledger_events_quota_day", "usage_ledger_events", ["quota_day"], unique=False
    )
    op.create_index(
        "ix_usage_ledger_events_quota_month", "usage_ledger_events", ["quota_month"], unique=False
    )
    op.create_index(
        "ix_usage_ledger_events_created_at", "usage_ledger_events", ["created_at"], unique=False
    )

    op.execute(
        "REVOKE ALL ON TABLE usage_ledger_events FROM PUBLIC"
    )
    op.execute(
        "REVOKE UPDATE, DELETE, TRUNCATE ON TABLE usage_ledger_events FROM vk_app_user, PUBLIC"
    )
    op.execute("GRANT SELECT, INSERT ON TABLE usage_ledger_events TO vk_app_user")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_usage_ledger_mutation()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'usage_ledger_events is append-only: % is prohibited', TG_OP;
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_usage_ledger_events_append_only
        BEFORE UPDATE OR DELETE ON usage_ledger_events
        FOR EACH ROW
        EXECUTE FUNCTION prevent_usage_ledger_mutation();
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_usage_ledger_events_no_truncate
        BEFORE TRUNCATE ON usage_ledger_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION prevent_usage_ledger_mutation();
        """
    )

    # 4. quota_outbox_events
    op.create_table(
        "quota_outbox_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "event_id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("request_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "attempt_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_type", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'published', 'dead_letter')",
            name="ck_quota_outbox_events_status",
        ),
        sa.CheckConstraint("attempt_count >= 0", name="ck_quota_outbox_events_attempt_count"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("event_id", name="uq_quota_outbox_events_event_id"),
        sa.UniqueConstraint("request_id", "event_type", name="uq_quota_outbox_events_req_type"),
    )
    op.create_index(
        "ix_quota_outbox_events_status_retry",
        "quota_outbox_events",
        ["status", "next_retry_at", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_quota_outbox_events_request_id", "quota_outbox_events", ["request_id"], unique=False
    )

    op.execute("REVOKE ALL ON TABLE quota_outbox_events FROM PUBLIC")
    op.execute("REVOKE DELETE, TRUNCATE ON TABLE quota_outbox_events FROM vk_app_user")
    op.execute("GRANT SELECT, INSERT, UPDATE ON TABLE quota_outbox_events TO vk_app_user")


def downgrade() -> None:
    op.drop_index("ix_quota_outbox_events_request_id", table_name="quota_outbox_events")
    op.drop_index("ix_quota_outbox_events_status_retry", table_name="quota_outbox_events")
    op.drop_table("quota_outbox_events")

    op.execute("DROP TRIGGER IF EXISTS trg_usage_ledger_events_no_truncate ON usage_ledger_events")
    op.execute("DROP TRIGGER IF EXISTS trg_usage_ledger_events_append_only ON usage_ledger_events")
    op.execute("DROP FUNCTION IF EXISTS prevent_usage_ledger_mutation()")
    op.drop_index("ix_usage_ledger_events_created_at", table_name="usage_ledger_events")
    op.drop_index("ix_usage_ledger_events_quota_month", table_name="usage_ledger_events")
    op.drop_index("ix_usage_ledger_events_quota_day", table_name="usage_ledger_events")
    op.drop_index("ix_usage_ledger_events_model", table_name="usage_ledger_events")
    op.drop_index("ix_usage_ledger_events_service_period", table_name="usage_ledger_events")
    op.drop_index("ix_usage_ledger_events_api_key_period", table_name="usage_ledger_events")
    op.drop_index("ix_usage_ledger_events_user_period", table_name="usage_ledger_events")
    op.drop_table("usage_ledger_events")

    op.execute(
        "DROP TRIGGER IF EXISTS trg_inference_requests_state_transition ON inference_requests"
    )
    op.execute("DROP FUNCTION IF EXISTS enforce_inference_request_transition()")
    op.drop_index("ix_inference_requests_lease_expires_at", table_name="inference_requests")
    op.drop_index("ix_inference_requests_created_at", table_name="inference_requests")
    op.drop_index("ix_inference_requests_service_name", table_name="inference_requests")
    op.drop_index("ix_inference_requests_api_key_id", table_name="inference_requests")
    op.drop_index("ix_inference_requests_user_id", table_name="inference_requests")
    op.drop_index("ix_inference_requests_status", table_name="inference_requests")
    op.drop_table("inference_requests")

    op.drop_index("ix_quota_policies_is_enabled", table_name="quota_policies")
    op.drop_index("ix_quota_policies_api_key_id", table_name="quota_policies")
    op.drop_index("ix_quota_policies_user_id", table_name="quota_policies")
    op.drop_index("ix_quota_policies_scope_type", table_name="quota_policies")
    op.drop_table("quota_policies")
