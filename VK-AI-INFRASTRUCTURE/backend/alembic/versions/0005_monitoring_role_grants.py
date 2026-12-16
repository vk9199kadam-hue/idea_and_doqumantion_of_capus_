"""Verify and enforce least-privilege schema and table grants for vk_monitoring_user.

Revision ID: 0005_monitoring_role_grants
Revises: 0004_quota_and_usage_ledger
Create Date: 2026-12-15

Note: vk_migrator intentionally has NOCREATEROLE and is not a superuser. Cluster-level
role creation/attribute sync and pg_monitor membership are provisioned idempotently by
scripts/provision-monitoring-role.sh (and database/init/01-init-app-user.sh on fresh
volumes) using vk_postgres_admin. This migration enforces schema/object-level REVOKEs
for objects owned by vk_migrator cleanly and repeatably.
"""

from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005_monitoring_role_grants"
down_revision: Union[str, None] = "0004_quota_and_usage_ledger"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SENSITIVE_TABLES_ARRAY_SQL = (
    "ARRAY["
    "'users', "
    "'refresh_sessions', "
    "'auth_audit_logs', "
    "'api_keys', "
    "'usage_ledger_events', "
    "'inference_requests', "
    "'quota_policies', "
    "'quota_outbox_events', "
    "'alembic_version', "
    "'infra_metadata'"
    "]"
)


def upgrade() -> None:
    op.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC")
    op.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC")
    op.execute(
        "ALTER DEFAULT PRIVILEGES FOR ROLE vk_migrator IN SCHEMA public "
        "REVOKE ALL ON TABLES FROM PUBLIC"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES FOR ROLE vk_migrator IN SCHEMA public "
        "REVOKE ALL ON SEQUENCES FROM PUBLIC"
    )

    op.execute(
        f"""
        DO $$
        DECLARE
            tbl text;
            sensitive_tables text[] := {_SENSITIVE_TABLES_ARRAY_SQL};
        BEGIN
            FOREACH tbl IN ARRAY sensitive_tables LOOP
                IF to_regclass('public.' || tbl) IS NOT NULL THEN
                    EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', tbl);
                END IF;
            END LOOP;

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vk_monitoring_user') THEN
                REVOKE CREATE ON SCHEMA public FROM vk_monitoring_user;
                REVOKE ALL ON ALL TABLES IN SCHEMA public FROM vk_monitoring_user;
                REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM vk_monitoring_user;
                ALTER DEFAULT PRIVILEGES FOR ROLE vk_migrator IN SCHEMA public
                    REVOKE ALL ON TABLES FROM vk_monitoring_user;
                ALTER DEFAULT PRIVILEGES FOR ROLE vk_migrator IN SCHEMA public
                    REVOKE ALL ON SEQUENCES FROM vk_monitoring_user;

                FOREACH tbl IN ARRAY sensitive_tables LOOP
                    IF to_regclass('public.' || tbl) IS NOT NULL THEN
                        EXECUTE format(
                            'REVOKE ALL ON TABLE public.%I FROM vk_monitoring_user',
                            tbl
                        );
                    END IF;
                END LOOP;
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    # Intentionally preserve least-privilege revocations across downgrades.
    pass
