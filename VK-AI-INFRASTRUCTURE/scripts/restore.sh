#!/usr/bin/env bash
set -euo pipefail

# VK Campus AI (VK-AI-INFRASTRUCTURE) — H4.3 Profile-Aware Restore Script
#
# Safety invariants:
#   - Refuses to overwrite live/production data without explicit target & overwrite confirmations
#   - Verifies SHA256SUMS, SQL dump completeness markers, and secret exclusion BEFORE mutating state
#   - Restores vk_ai_db and litellm_db consistently while write-generating services are stopped
#   - Runs Alembic state validation, table sanity checks, and post-restore smoke checks

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

PROFILE=""
MONITORING=0
ENV_FILE=".env"
PROJECT_NAME="${COMPOSE_PROJECT_NAME:-}"
BACKUP_DIR=""
TARGET_PROJECT=""
CONFIRM_OVERWRITE=0
ALLOW_PROD_RESTORE=0
SKIP_SMOKE=0
EXTRA_COMPOSE=""

usage() {
    cat <<'EOF'
Usage: ./scripts/restore.sh --backup-dir <dir> --target-project <name> --confirm-overwrite [options]

Required Safety Flags:
  --backup-dir <path>           Verified backup directory containing SHA256SUMS & dumps
  --target-project <name>       Explicit Docker Compose project name to restore into
  --confirm-overwrite           Explicit acknowledgment that target DB state will be replaced

Additional Options:
  --allow-production-restore    Required in addition to --confirm-overwrite when APP_ENV=production
  --profile <name>              Deployment profile (defaults to metadata.json profile or laptop)
  --monitoring                  Include monitoring profile stack
  --env-file <path>             Env file path (default: .env)
  --project-name <name>         Docker Compose project override (must match --target-project)
  --skip-smoke                  Skip HTTP smoke check (database & Alembic checks still run)
  -h, --help                    Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --backup-dir)
            [ "$#" -ge 2 ] || vk_die "--backup-dir requires a value"
            BACKUP_DIR="$2"
            shift 2
            ;;
        --target-project)
            [ "$#" -ge 2 ] || vk_die "--target-project requires a value"
            TARGET_PROJECT="$2"
            shift 2
            ;;
        --confirm-overwrite)
            CONFIRM_OVERWRITE=1
            shift
            ;;
        --allow-production-restore)
            ALLOW_PROD_RESTORE=1
            shift
            ;;
        --profile)
            [ "$#" -ge 2 ] || vk_die "--profile requires a value"
            PROFILE="$2"
            shift 2
            ;;
        --monitoring)
            MONITORING=1
            shift
            ;;
        --env-file)
            [ "$#" -ge 2 ] || vk_die "--env-file requires a value"
            ENV_FILE="$2"
            shift 2
            ;;
        --project-name)
            [ "$#" -ge 2 ] || vk_die "--project-name requires a value"
            PROJECT_NAME="$2"
            shift 2
            ;;
        --compose-override)
            [ "$#" -ge 2 ] || vk_die "--compose-override requires a value"
            EXTRA_COMPOSE="$2"
            shift 2
            ;;
        --skip-smoke)
            SKIP_SMOKE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            vk_die "Unknown option '$1'. Use --help for usage."
            ;;
    esac
done

cd "${PROJECT_ROOT}"

# ---------------------------------------------------------------------------
# 1. Explicit Safety & Target Confirmation Gates
# ---------------------------------------------------------------------------
[ -n "${BACKUP_DIR}" ] || vk_die "--backup-dir is required."
[ -n "${TARGET_PROJECT}" ] || vk_die "--target-project <compose_project_name> is required to confirm destination."
[ "${CONFIRM_OVERWRITE}" -eq 1 ] || vk_die "Refusing to overwrite target databases without explicit --confirm-overwrite."

vk_load_env_file "${ENV_FILE}"
: "${POSTGRES_DB:=vk_ai_db}"
: "${POSTGRES_USER:=vk_postgres_admin}"
: "${LITELLM_DB_NAME:=litellm_db}"
: "${LITELLM_DB_USER:=litellm_user}"
: "${MIGRATION_DATABASE_URL:?MIGRATION_DATABASE_URL is required}"

APP_ENV_LOWER="$(printf '%s' "${APP_ENV:-development}" | tr '[:upper:]' '[:lower:]')"
if [ "${APP_ENV_LOWER}" = "production" ] || [ "${APP_ENV_LOWER}" = "prod" ]; then
    if [ "${ALLOW_PROD_RESTORE}" -ne 1 ]; then
        vk_die "Refusing production restore (APP_ENV=${APP_ENV}) without explicit --allow-production-restore."
    fi
fi

# ---------------------------------------------------------------------------
# 2. Pre-Restore Backup Integrity & Checksum Verification
# ---------------------------------------------------------------------------
vk_log_info "[1/6] Verifying backup integrity and checksums before modifying any target..."
bash "${SCRIPT_DIR}/backup.sh" --verify-only "${BACKUP_DIR}"

META_PROFILE="$(
python3 - "${BACKUP_DIR}/metadata.json" <<'PY'
import json, sys
from pathlib import Path
meta = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
print(meta.get("profile", "laptop"))
PY
)"
if [ -z "${PROFILE}" ]; then
    PROFILE="${META_PROFILE}"
fi

if [ -z "${PROJECT_NAME}" ]; then
    PROJECT_NAME="${TARGET_PROJECT}"
elif [ "${PROJECT_NAME}" != "${TARGET_PROJECT}" ]; then
    vk_die "--project-name '${PROJECT_NAME}' does not match --target-project '${TARGET_PROJECT}'."
fi

vk_build_compose_args "${PROFILE}" "${MONITORING}" "${PROJECT_NAME}" "${EXTRA_COMPOSE}"
vk_log_info "Target verified: project=${VK_PROJECT_NAME}, profile=${VK_RESOLVED_PROFILE}."

# ---------------------------------------------------------------------------
# 3. Quiesce App Writers & Ensure DB Tier Healthy
# ---------------------------------------------------------------------------
vk_log_info "[2/6] Ensuring PostgreSQL services are healthy and quiescing writer services..."
vk_compose --env-file "${ENV_FILE}" up -d --no-build --wait postgres litellm_db redis

# Wait for TCP listener on 127.0.0.1:5432 inside each DB container so first-boot initdb
# temporary Unix-socket server restarts have completed before psql restore begins.
for db_pair in "postgres:${POSTGRES_USER}:${POSTGRES_DB}" "litellm_db:${LITELLM_DB_USER}:${LITELLM_DB_NAME}"; do
    IFS=':' read -r svc db_user db_name <<< "${db_pair}"
    for _attempt in $(seq 1 30); do
        if vk_compose exec -T "${svc}" psql -h 127.0.0.1 -U "${db_user}" -d "${db_name}" -tAc "SELECT 1;" >/dev/null 2>&1; then
            break
        fi
        sleep 1
    done
done

for writer in fastapi litellm_sync litellm frontend; do
    if [ -n "$(vk_compose ps -q "${writer}" 2>/dev/null || true)" ]; then
        vk_compose --env-file "${ENV_FILE}" stop "${writer}" >/dev/null || true
    fi
done

PG_CID="$(vk_compose ps -q postgres)"
# Ensure optional monitoring DB role exists on target cluster if dump contains vk_monitoring_user grants
if grep -q "vk_monitoring_user" "${BACKUP_DIR}/vk_ai_db.sql"; then
    vk_compose exec -T postgres psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d postgres -c \
        "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'vk_monitoring_user') THEN CREATE ROLE vk_monitoring_user NOLOGIN INHERIT; END IF; END \$\$;" >/dev/null
    if [ -n "${POSTGRES_EXPORTER_PASSWORD:-}" ] && [ -f "${SCRIPT_DIR}/provision-monitoring-role.sh" ] && [ -n "${PG_CID}" ]; then
        VK_POSTGRES_CONTAINER="${PG_CID}" bash "${SCRIPT_DIR}/provision-monitoring-role.sh" >/dev/null 2>&1 || true
    fi
fi

# ---------------------------------------------------------------------------
# 4. Consistent PostgreSQL Restoration (vk_ai_db + litellm_db)
# ---------------------------------------------------------------------------
vk_log_info "[3/6] Restoring vk_ai_db (${POSTGRES_DB})..."
vk_compose exec -T postgres psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d postgres -c \
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${POSTGRES_DB}' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
vk_compose exec -T postgres psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
    < "${BACKUP_DIR}/vk_ai_db.sql" >/dev/null

vk_log_info "[4/6] Restoring litellm_db (${LITELLM_DB_NAME})..."
vk_compose exec -T litellm_db psql -v ON_ERROR_STOP=1 -U "${LITELLM_DB_USER}" -d postgres -c \
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '${LITELLM_DB_NAME}' AND pid <> pg_backend_pid();" >/dev/null 2>&1 || true
vk_compose exec -T litellm_db psql -v ON_ERROR_STOP=1 -U "${LITELLM_DB_USER}" -d "${LITELLM_DB_NAME}" \
    < "${BACKUP_DIR}/litellm_db.sql" >/dev/null

# Optional B1 components: restore only if present in backup AND deployed on target
while IFS='=' read -r comp status; do
    if [ "${status}" = "backed_up" ]; then
        vk_log_info "Optional B1 component '${comp}' present in backup; checking target container..."
        if [ "${comp}" = "qdrant" ] && [ -n "$(vk_compose ps -q qdrant 2>/dev/null || true)" ] && [ -f "${BACKUP_DIR}/b1_qdrant/qdrant_storage.tar.gz" ]; then
            vk_compose exec -T qdrant sh -c 'rm -rf /qdrant/storage/* && tar -xzf - -C /qdrant/storage' < "${BACKUP_DIR}/b1_qdrant/qdrant_storage.tar.gz"
        elif [ "${comp}" = "mcp_replay_ledger" ] && [ -n "$(vk_compose ps -q mcp_relay 2>/dev/null || true)" ] && [ -f "${BACKUP_DIR}/b1_mcp_replay/replay_wal_consistent.db" ]; then
            vk_compose exec -T mcp_relay sh -c 'cat > /var/lib/vk-mcp-replay/replay.db' < "${BACKUP_DIR}/b1_mcp_replay/replay_wal_consistent.db"
        else
            vk_log_warn "Target service for backed-up B1 component '${comp}' is not deployed; skipping."
        fi
    else
        vk_log_info "Optional B1 component '${comp}' status in backup: ${status}."
    fi
done < <(python3 - "${BACKUP_DIR}/metadata.json" <<'PY'
import json, sys
from pathlib import Path
meta = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for name in ("qdrant", "mcp_replay_ledger"):
    st = meta.get("components", {}).get(name, {}).get("status", "not_present")
    print(f"{name}={st}")
PY
)

# ---------------------------------------------------------------------------
# 5. Restart Services & Verify Database Integrity / Alembic State
# ---------------------------------------------------------------------------
vk_log_info "[5/6] Bringing stack online and validating Alembic & PostgreSQL state..."
APP_SERVICES=(llm_egress_proxy)
case "${VK_RESOLVED_PROFILE}" in
    laptop|external) APP_SERVICES+=(mock_llm) ;;
    laptop-demo) APP_SERVICES+=(mock_llm ollama) ;;
    nvidia) APP_SERVICES+=(vllm) ;;
esac
APP_SERVICES+=(litellm litellm_sync fastapi frontend)
vk_compose --env-file "${ENV_FILE}" up -d --no-build --wait "${APP_SERVICES[@]}"

ALEMBIC_CURRENT="$(
    vk_compose --env-file "${ENV_FILE}" exec -T \
        -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
        fastapi alembic current 2>&1
)"
if ! printf '%s\n' "${ALEMBIC_CURRENT}" | grep -q "(head)"; then
    vk_die "Post-restore Alembic current does not match head: ${ALEMBIC_CURRENT}"
fi

# Verify core application & LiteLLM schemas exist and are queryable
VK_TBL_COUNT="$(vk_compose exec -T postgres psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -tAc \
    "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('users','api_keys','model_registry','quota_policies');" | tr -d '[:space:]')"
if [ "${VK_TBL_COUNT}" != "4" ]; then
    vk_die "Post-restore vk_ai_db integrity check failed: expected 4 core tables, found ${VK_TBL_COUNT}."
fi

# ---------------------------------------------------------------------------
# 6. Post-Restore Smoke Tests
# ---------------------------------------------------------------------------
vk_log_info "[6/6] Running post-restore smoke checks..."
if [ "${SKIP_SMOKE}" -ne 1 ]; then
    vk_compose --env-file "${ENV_FILE}" exec -T fastapi python -c "
import json, urllib.error, urllib.request
for path in ('/health/live', '/health/ready'):
    r = urllib.request.urlopen(f'http://127.0.0.1:8000{path}', timeout=5)
    assert r.status == 200, f'{path} returned {r.status}'
try:
    urllib.request.urlopen('http://127.0.0.1:8000/v1/models', timeout=5)
    raise AssertionError('Expected 401 on unauthenticated /v1/models')
except urllib.error.HTTPError as exc:
    assert exc.code == 401
print('Post-restore /health/live, /health/ready, and /v1/models fail-closed smoke checks passed.')
"
else
    vk_log_warn "HTTP smoke checks skipped via --skip-smoke."
fi

vk_log_info "Restore completed and verified cleanly into project '${VK_PROJECT_NAME}' (Alembic: $(printf '%s' "${ALEMBIC_CURRENT}" | tr '\n' ' '))."
