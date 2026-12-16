#!/usr/bin/env bash
set -euo pipefail

# =============================================================================
# VK Campus AI — Phase 7.1 Idempotent PostgreSQL Monitoring Role Provisioner
# Provisions/synchronizes least-privilege `vk_monitoring_user` on BOTH existing
# already-initialized PostgreSQL volumes (vk_ai_db, vk_ai_test) and fresh DBs.
# Executes as designated PostgreSQL administrator (POSTGRES_USER), NEVER via
# NOCREATEROLE vk_migrator, and never prints or logs passwords.
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

if [ -f ".env" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%$'\r'}"
        case "$line" in
            ''|\#*) continue ;;
        esac
        key="${line%%=*}"
        val="${line#*=}"
        val="${val#\"}"
        val="${val%\"}"
        val="${val#\'}"
        val="${val%\'}"
        # Respect explicit caller environment overrides; populate missing values from .env
        if [ -z "${!key+x}" ]; then
            export "${key}=${val}"
        fi
    done < .env
fi

POSTGRES_CONTAINER="${VK_POSTGRES_CONTAINER:-vk-ai-infrastructure-postgres-1}"
POSTGRES_USER="${POSTGRES_USER:-vk_postgres_admin}"
POSTGRES_DB="${POSTGRES_DB:-vk_ai_db}"
POSTGRES_TEST_DB="${POSTGRES_TEST_DB:-vk_ai_test}"
VK_DB_MIGRATION_USER="${VK_DB_MIGRATION_USER:-vk_migrator}"
VK_DB_APP_USER="${VK_DB_APP_USER:-vk_app_user}"
POSTGRES_EXPORTER_USER="${POSTGRES_EXPORTER_USER:-vk_monitoring_user}"
POSTGRES_EXPORTER_PASSWORD="${POSTGRES_EXPORTER_PASSWORD:-}"

if [ -z "${POSTGRES_EXPORTER_PASSWORD}" ]; then
    echo "ERROR: POSTGRES_EXPORTER_PASSWORD must be configured (non-empty) in .env or environment." >&2
    exit 1
fi

if [ "${#POSTGRES_EXPORTER_PASSWORD}" -lt 16 ]; then
    echo "ERROR: POSTGRES_EXPORTER_PASSWORD must be at least 16 characters." >&2
    exit 1
fi

lowered_pw="$(printf "%s" "${POSTGRES_EXPORTER_PASSWORD}" | tr '[:upper:]' '[:lower:]')"
case "${lowered_pw}" in
    *change_me*|*change-me*|*changeme*|*placeholder*|*replace_with*|*replace-with*|password|secret|default)
        echo "ERROR: POSTGRES_EXPORTER_PASSWORD must not use a placeholder or default value." >&2
        exit 1
        ;;
esac

validate_ident() {
    case "$1" in
        ''|*[!a-z0-9_]*|[0-9]*)
            echo "ERROR: Invalid PostgreSQL identifier '$1' (lowercase letters, digits, underscore only)." >&2
            exit 1
            ;;
    esac
}

validate_ident "${POSTGRES_USER}"
validate_ident "${POSTGRES_DB}"
validate_ident "${POSTGRES_TEST_DB}"
validate_ident "${VK_DB_MIGRATION_USER}"
validate_ident "${VK_DB_APP_USER}"
validate_ident "${POSTGRES_EXPORTER_USER}"

case "${POSTGRES_EXPORTER_USER}" in
    postgres|"${POSTGRES_USER}"|"${VK_DB_MIGRATION_USER}"|"${VK_DB_APP_USER}"|litellm_user)
        echo "ERROR: POSTGRES_EXPORTER_USER must be a dedicated monitoring role, not '${POSTGRES_EXPORTER_USER}'." >&2
        exit 1
        ;;
esac

escape_sql_literal() {
    printf "%s" "$1" | sed "s/'/''/g"
}

MON_PASS_ESC="$(escape_sql_literal "${POSTGRES_EXPORTER_PASSWORD}")"

# 1. Verify administrator role privilege before role provisioning.
IS_ADMIN_PRIVILEGED="$(
    docker exec -i "${POSTGRES_CONTAINER}" psql -tAc \
        "SELECT CASE WHEN rolsuper OR rolcreaterole THEN '1' ELSE '0' END FROM pg_roles WHERE rolname = '${POSTGRES_USER}'" \
        --username "${POSTGRES_USER}" --dbname postgres
)"
if [ "${IS_ADMIN_PRIVILEGED}" != "1" ]; then
    echo "ERROR: POSTGRES_USER '${POSTGRES_USER}' lacks role administration privilege." >&2
    exit 1
fi

# 2. Idempotently create or update cluster role + password + pg_monitor membership ONLY.
#    Wait: SQL passes via stdin (never argv) and output is suppressed to avoid secret exposure.
docker exec -i "${POSTGRES_CONTAINER}" psql -v ON_ERROR_STOP=1 -q --username "${POSTGRES_USER}" --dbname postgres >/dev/null <<EOSQL
DO \$\$
DECLARE
    unintended_role text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${POSTGRES_EXPORTER_USER}') THEN
        CREATE ROLE ${POSTGRES_EXPORTER_USER} WITH
            LOGIN
            INHERIT
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOREPLICATION
            NOBYPASSRLS
            PASSWORD '${MON_PASS_ESC}';
    ELSE
        ALTER ROLE ${POSTGRES_EXPORTER_USER} WITH
            LOGIN
            INHERIT
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOREPLICATION
            NOBYPASSRLS
            PASSWORD '${MON_PASS_ESC}';
    END IF;

    -- Remove any unintended role memberships other than pg_monitor
    FOR unintended_role IN
        SELECT r.rolname
        FROM pg_auth_members m
        JOIN pg_roles r ON r.oid = m.roleid
        JOIN pg_roles member ON member.oid = m.member
        WHERE member.rolname = '${POSTGRES_EXPORTER_USER}'
          AND r.rolname <> 'pg_monitor'
    LOOP
        EXECUTE format('REVOKE %I FROM %I', unintended_role, '${POSTGRES_EXPORTER_USER}');
    END LOOP;
END
\$\$;

GRANT pg_monitor TO ${POSTGRES_EXPORTER_USER};
EOSQL

# 3. Apply least-privilege database, schema, table, sequence, and default-privilege locks
#    across both primary runtime DB and test DB.
for target_db in "${POSTGRES_DB}" "${POSTGRES_TEST_DB}"; do
    DB_EXISTS="$(
        docker exec -i "${POSTGRES_CONTAINER}" psql -tAc \
            "SELECT 1 FROM pg_database WHERE datname = '${target_db}'" \
            --username "${POSTGRES_USER}" --dbname postgres
    )"
    if [ "${DB_EXISTS}" != "1" ]; then
        echo "ERROR: Target database '${target_db}' does not exist." >&2
        exit 1
    fi

    docker exec -i "${POSTGRES_CONTAINER}" psql -v ON_ERROR_STOP=1 -q --username "${POSTGRES_USER}" --dbname "${target_db}" >/dev/null <<EOSQL
REVOKE ALL ON DATABASE ${target_db} FROM PUBLIC;
REVOKE ALL ON DATABASE ${target_db} FROM ${POSTGRES_EXPORTER_USER};
GRANT CONNECT ON DATABASE ${target_db} TO ${POSTGRES_EXPORTER_USER};
GRANT CONNECT ON DATABASE ${target_db} TO ${VK_DB_MIGRATION_USER};
EOSQL

    if [ "${target_db}" = "${POSTGRES_DB}" ]; then
        docker exec -i "${POSTGRES_CONTAINER}" psql -v ON_ERROR_STOP=1 -q --username "${POSTGRES_USER}" --dbname "${target_db}" >/dev/null <<EOSQL
GRANT CONNECT ON DATABASE ${target_db} TO ${VK_DB_APP_USER};
EOSQL
    else
        docker exec -i "${POSTGRES_CONTAINER}" psql -v ON_ERROR_STOP=1 -q --username "${POSTGRES_USER}" --dbname "${target_db}" >/dev/null <<EOSQL
GRANT CONNECT, TEMPORARY ON DATABASE ${target_db} TO ${VK_DB_MIGRATION_USER};
EOSQL
    fi

    docker exec -i "${POSTGRES_CONTAINER}" psql -v ON_ERROR_STOP=1 -q --username "${POSTGRES_USER}" --dbname "${target_db}" >/dev/null <<EOSQL
REVOKE CREATE ON SCHEMA public FROM PUBLIC, ${POSTGRES_EXPORTER_USER}, ${VK_DB_APP_USER};
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC, ${POSTGRES_EXPORTER_USER};
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC, ${POSTGRES_EXPORTER_USER};

DO \$\$
DECLARE
    tbl text;
    sensitive_tables text[] := ARRAY[
        'users',
        'refresh_sessions',
        'auth_audit_logs',
        'api_keys',
        'usage_ledger_events',
        'inference_requests',
        'quota_policies',
        'quota_outbox_events',
        'alembic_version',
        'infra_metadata'
    ];
BEGIN
    FOREACH tbl IN ARRAY sensitive_tables LOOP
        IF to_regclass('public.' || tbl) IS NOT NULL THEN
            EXECUTE format(
                'REVOKE ALL ON TABLE public.%I FROM PUBLIC, %I',
                tbl,
                '${POSTGRES_EXPORTER_USER}'
            );
        END IF;
    END LOOP;
END
\$\$;

-- Default-privilege revocations for both vk_migrator and vk_postgres_admin
ALTER DEFAULT PRIVILEGES FOR ROLE ${VK_DB_MIGRATION_USER} IN SCHEMA public
    REVOKE ALL ON TABLES FROM PUBLIC, ${POSTGRES_EXPORTER_USER};
ALTER DEFAULT PRIVILEGES FOR ROLE ${VK_DB_MIGRATION_USER} IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM PUBLIC, ${POSTGRES_EXPORTER_USER};
ALTER DEFAULT PRIVILEGES FOR ROLE ${POSTGRES_USER} IN SCHEMA public
    REVOKE ALL ON TABLES FROM PUBLIC, ${POSTGRES_EXPORTER_USER};
ALTER DEFAULT PRIVILEGES FOR ROLE ${POSTGRES_USER} IN SCHEMA public
    REVOKE ALL ON SEQUENCES FROM PUBLIC, ${POSTGRES_EXPORTER_USER};
EOSQL
done

# 4. Print sanitized verification summary (no credentials).
docker exec -i "${POSTGRES_CONTAINER}" psql --username "${POSTGRES_USER}" --dbname "${POSTGRES_DB}" -c "
SELECT rolname, rolcanlogin, rolinherit, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls
FROM pg_roles
WHERE rolname = '${POSTGRES_EXPORTER_USER}';
SELECT r.rolname AS granted_role, m.admin_option
FROM pg_auth_members m
JOIN pg_roles r ON r.oid = m.roleid
JOIN pg_roles u ON u.oid = m.member
WHERE u.rolname = '${POSTGRES_EXPORTER_USER}';
"

echo "Idempotent monitoring role provisioning completed for '${POSTGRES_EXPORTER_USER}' on '${POSTGRES_DB}' and '${POSTGRES_TEST_DB}'."
