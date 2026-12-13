#!/bin/sh
set -eu

# Initializes non-superuser migration/test role and least-privilege runtime role.
# Runs automatically on first PostgreSQL data directory initialization.

: "${POSTGRES_USER:?POSTGRES_USER is required}"
: "${POSTGRES_DB:?POSTGRES_DB is required}"
: "${POSTGRES_TEST_DB:?POSTGRES_TEST_DB is required}"
: "${VK_DB_MIGRATION_USER:?VK_DB_MIGRATION_USER is required}"
: "${VK_DB_MIGRATION_PASSWORD:?VK_DB_MIGRATION_PASSWORD is required}"
: "${VK_DB_APP_USER:?VK_DB_APP_USER is required}"
: "${VK_DB_APP_PASSWORD:?VK_DB_APP_PASSWORD is required}"

validate_ident() {
    case "$1" in
        ''|*[!a-zA-Z0-9_]*)
            echo "ERROR: Invalid SQL identifier: $1" >&2
            exit 1
            ;;
    esac
}

escape_sql_literal() {
    printf "%s" "$1" | sed "s/'/''/g"
}

validate_ident "${POSTGRES_DB}"
validate_ident "${POSTGRES_TEST_DB}"
validate_ident "${VK_DB_MIGRATION_USER}"
validate_ident "${VK_DB_APP_USER}"

MIG_PASS_ESC="$(escape_sql_literal "${VK_DB_MIGRATION_PASSWORD}")"
APP_PASS_ESC="$(escape_sql_literal "${VK_DB_APP_PASSWORD}")"

psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER}" --dbname "${POSTGRES_DB}" <<EOSQL
DO \$\$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${VK_DB_MIGRATION_USER}') THEN
        CREATE ROLE ${VK_DB_MIGRATION_USER} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD '${MIG_PASS_ESC}';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${VK_DB_APP_USER}') THEN
        CREATE ROLE ${VK_DB_APP_USER} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD '${APP_PASS_ESC}';
    END IF;
END
\$\$;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM ${VK_DB_APP_USER};

GRANT CONNECT ON DATABASE ${POSTGRES_DB} TO ${VK_DB_MIGRATION_USER};
GRANT USAGE, CREATE ON SCHEMA public TO ${VK_DB_MIGRATION_USER};
ALTER SCHEMA public OWNER TO ${VK_DB_MIGRATION_USER};

GRANT CONNECT ON DATABASE ${POSTGRES_DB} TO ${VK_DB_APP_USER};
GRANT USAGE ON SCHEMA public TO ${VK_DB_APP_USER};

ALTER DEFAULT PRIVILEGES FOR ROLE ${VK_DB_MIGRATION_USER} IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ${VK_DB_APP_USER};
ALTER DEFAULT PRIVILEGES FOR ROLE ${VK_DB_MIGRATION_USER} IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO ${VK_DB_APP_USER};
EOSQL

# Create disposable test database owned by migration/test role (if missing)
TEST_DB_EXISTS="$(psql -tAc "SELECT 1 FROM pg_database WHERE datname = '${POSTGRES_TEST_DB}'" --username "${POSTGRES_USER}" --dbname postgres)"
if [ "${TEST_DB_EXISTS}" != "1" ]; then
    psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER}" --dbname postgres -c "CREATE DATABASE ${POSTGRES_TEST_DB} OWNER ${VK_DB_MIGRATION_USER};"
fi

psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER}" --dbname "${POSTGRES_TEST_DB}" <<EOSQL
REVOKE ALL ON DATABASE ${POSTGRES_TEST_DB} FROM PUBLIC;
GRANT CONNECT, TEMPORARY ON DATABASE ${POSTGRES_TEST_DB} TO ${VK_DB_MIGRATION_USER};
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM ${VK_DB_APP_USER};
GRANT USAGE, CREATE ON SCHEMA public TO ${VK_DB_MIGRATION_USER};
ALTER SCHEMA public OWNER TO ${VK_DB_MIGRATION_USER};
EOSQL

echo "Initialized roles (${VK_DB_MIGRATION_USER}, ${VK_DB_APP_USER}) and test DB (${POSTGRES_TEST_DB})."
