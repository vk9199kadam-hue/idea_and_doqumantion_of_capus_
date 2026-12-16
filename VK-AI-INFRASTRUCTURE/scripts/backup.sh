#!/usr/bin/env bash
set -euo pipefail

# VK Campus AI (VK-AI-INFRASTRUCTURE) — H4.3 Profile-Aware Backup Script
#
# Backs up:
#   1. vk_ai_db PostgreSQL database (Control Plane, users, API keys, quotas, model registry)
#   2. litellm_db PostgreSQL database (LiteLLM virtual keys & synced models)
#   3. Safe deployment configuration templates & manifests (NEVER .env or plaintext secrets)
#   4. Profile-aware runtime state (Redis RDB when available) + B1 detection hooks
#      (Qdrant snapshots & vk_mcp_replay_data SQLite WAL — never faked when absent)
#
# Produces timestamped 0700 directory with 0600 files, metadata.json, and SHA256SUMS,
# verifies integrity + zero leaked secrets, and exits nonzero on incomplete backup.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

PROFILE="${VK_DEPLOY_PROFILE:-laptop}"
MONITORING=0
ENV_FILE=".env"
PROJECT_NAME="${COMPOSE_PROJECT_NAME:-}"
BACKUP_DIR=""
VERIFY_ONLY_DIR=""
EXTRA_COMPOSE=""

usage() {
    cat <<'EOF'
Usage: ./scripts/backup.sh [options]

Options:
  --profile <name>        Deployment profile: laptop (default), laptop-demo, nvidia, external
  --monitoring            Include monitoring profile context
  --env-file <path>       Env file path (default: .env)
  --project-name <name>   Docker Compose project name override
  --output-dir <path>     Explicit backup destination directory (default: backups/<UTC_TS>)
  --verify-only <path>    Verify an existing backup directory and exit without writing
  -h, --help              Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --profile)
            [ "$#" -ge 2 ] || vk_die "--profile requires a value"
            PROFILE="$2"
            shift 2
            ;;
        --laptop)
            PROFILE="laptop"
            shift
            ;;
        --nvidia)
            PROFILE="nvidia"
            shift
            ;;
        --external)
            PROFILE="external"
            shift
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
        --output-dir)
            [ "$#" -ge 2 ] || vk_die "--output-dir requires a value"
            BACKUP_DIR="$2"
            shift 2
            ;;
        --compose-override)
            [ "$#" -ge 2 ] || vk_die "--compose-override requires a value"
            EXTRA_COMPOSE="$2"
            shift 2
            ;;
        --verify-only)
            [ "$#" -ge 2 ] || vk_die "--verify-only requires a value"
            VERIFY_ONLY_DIR="$2"
            shift 2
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

verify_backup_dir() {
    local target_dir="$1"
    [ -d "${target_dir}" ] || vk_die "Backup directory does not exist: ${target_dir}"
    [ -f "${target_dir}/vk_ai_db.sql" ] || vk_die "Missing vk_ai_db.sql in ${target_dir}"
    [ -f "${target_dir}/litellm_db.sql" ] || vk_die "Missing litellm_db.sql in ${target_dir}"
    [ -f "${target_dir}/metadata.json" ] || vk_die "Missing metadata.json in ${target_dir}"
    [ -f "${target_dir}/SHA256SUMS" ] || vk_die "Missing SHA256SUMS in ${target_dir}"

    if [ -e "${target_dir}/.env" ] || find "${target_dir}" -maxdepth 3 \( -name ".env" -o -name "*.env" -o -name "*.key" -o -name "*.pem" \) | grep -q .; then
        vk_die "SECURITY VIOLATION: Forbidden env or private key file found inside ${target_dir}!"
    fi

    grep -qF -- "-- PostgreSQL database dump complete" "${target_dir}/vk_ai_db.sql" || \
        vk_die "vk_ai_db.sql is incomplete (missing PostgreSQL completion marker)."
    grep -qF -- "-- PostgreSQL database dump complete" "${target_dir}/litellm_db.sql" || \
        vk_die "litellm_db.sql is incomplete (missing PostgreSQL completion marker)."

    vk_verify_checksums "${target_dir}" || vk_die "SHA256SUMS verification failed for ${target_dir}"

    python3 - "${target_dir}/metadata.json" <<'PY'
import json, sys
from pathlib import Path

meta = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for key in ("timestamp_utc", "profile", "databases", "components", "alembic_current"):
    if key not in meta:
        raise SystemExit(f"metadata.json missing required key: {key}")
if meta["components"].get("vk_ai_db", {}).get("status") != "backed_up":
    raise SystemExit("metadata.json indicates vk_ai_db backup was not completed")
if meta["components"].get("litellm_db", {}).get("status") != "backed_up":
    raise SystemExit("metadata.json indicates litellm_db backup was not completed")
PY
    vk_log_info "Backup integrity and metadata verified: ${target_dir}"
}

if [ -n "${VERIFY_ONLY_DIR}" ]; then
    verify_backup_dir "${VERIFY_ONLY_DIR}"
    exit 0
fi

vk_load_env_file "${ENV_FILE}"
: "${POSTGRES_DB:=vk_ai_db}"
: "${POSTGRES_USER:=vk_postgres_admin}"
: "${LITELLM_DB_NAME:=litellm_db}"
: "${LITELLM_DB_USER:=litellm_user}"

vk_build_compose_args "${PROFILE}" "${MONITORING}" "${PROJECT_NAME}" "${EXTRA_COMPOSE}"

if [ -z "${BACKUP_DIR}" ]; then
    TS_UTC="$(date -u +%Y%m%d_%H%M%S)"
    BACKUP_DIR="${PROJECT_ROOT}/backups/${TS_UTC}_${VK_RESOLVED_PROFILE}"
    if [ -e "${BACKUP_DIR}" ]; then
        BACKUP_DIR="${BACKUP_DIR}_$$"
    fi
else
    case "${BACKUP_DIR}" in
        /*) ;;
        *) BACKUP_DIR="${PROJECT_ROOT}/${BACKUP_DIR}" ;;
    esac
fi

umask 077
mkdir -p "${BACKUP_DIR}/config"
chmod 700 "${BACKUP_DIR}" "${BACKUP_DIR}/config"

# Fail early if core DB services are not running in this profile/project
PG_CID="$(vk_compose ps -q postgres 2>/dev/null || true)"
LITELLM_DB_CID="$(vk_compose ps -q litellm_db 2>/dev/null || true)"
if [ -z "${PG_CID}" ] || [ -z "${LITELLM_DB_CID}" ]; then
    vk_die "postgres or litellm_db container is not running for profile=${VK_RESOLVED_PROFILE}, project=${VK_PROJECT_NAME}."
fi

vk_log_info "[1/5] Backing up VK database (${POSTGRES_DB}) for profile=${VK_RESOLVED_PROFILE}..."
vk_compose exec -T postgres \
    pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" \
    --clean --if-exists \
    > "${BACKUP_DIR}/vk_ai_db.sql"

vk_log_info "[2/5] Backing up LiteLLM database (${LITELLM_DB_NAME})..."
vk_compose exec -T litellm_db \
    pg_dump -U "${LITELLM_DB_USER}" -d "${LITELLM_DB_NAME}" \
    --clean --if-exists --no-owner \
    > "${BACKUP_DIR}/litellm_db.sql"

PG_VERSION="$(vk_compose exec -T postgres psql -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -tAc "SHOW server_version;" 2>/dev/null | tr -d '[:space:]' || echo "unknown")"
LITELLM_PG_VERSION="$(vk_compose exec -T litellm_db psql -U "${LITELLM_DB_USER}" -d "${LITELLM_DB_NAME}" -tAc "SHOW server_version;" 2>/dev/null | tr -d '[:space:]' || echo "unknown")"

ALEMBIC_CURRENT="unknown"
FASTAPI_CID="$(vk_compose ps -q fastapi 2>/dev/null || true)"
if [ -n "${FASTAPI_CID}" ] && [ -n "${MIGRATION_DATABASE_URL:-}" ]; then
    ALEMBIC_CURRENT="$(
        vk_compose exec -T \
            -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
            fastapi alembic current 2>/dev/null | tail -n1 | tr -d '\r' || echo "unknown"
    )"
fi

vk_log_info "[3/5] Capturing safe configuration manifests (no .env or plaintext secrets)..."
for safe_item in \
    docker-compose.yml \
    docker-compose.laptop-demo.yml \
    docker-compose.nvidia.yml \
    docker-compose.monitoring.yml \
    .env.example \
    .env.production.example \
    frontend/nginx.conf \
    litellm/config/config.yaml \
    litellm/config/config.nvidia.yaml \
    deploy/nginx/prod-tls.conf
do
    if [ -f "${PROJECT_ROOT}/${safe_item}" ]; then
        dest_dir="${BACKUP_DIR}/config/$(dirname "${safe_item}")"
        mkdir -p "${dest_dir}"
        cp "${PROJECT_ROOT}/${safe_item}" "${dest_dir}/"
    fi
done

# Optional Redis RDB snapshot when Redis container is running
REDIS_STATUS="not_present"
REDIS_FILE=""
REDIS_CID="$(vk_compose ps -q redis 2>/dev/null || true)"
if [ -n "${REDIS_CID}" ] && [ -n "${REDIS_PASSWORD:-}" ]; then
    if vk_compose exec -T -e "REDISCLI_AUTH=${REDIS_PASSWORD}" redis redis-cli --rdb - > "${BACKUP_DIR}/redis_dump.rdb" 2>/dev/null && [ -s "${BACKUP_DIR}/redis_dump.rdb" ]; then
        REDIS_STATUS="backed_up"
        REDIS_FILE="redis_dump.rdb"
    else
        rm -f "${BACKUP_DIR}/redis_dump.rdb"
        REDIS_STATUS="unavailable_reconcilable_from_pg"
    fi
fi

# Future Track B1 Component Hooks: detect presence honestly, NEVER fake backups
QDRANT_STATUS="not_present"
QDRANT_CID="$(vk_compose ps -q qdrant 2>/dev/null || true)"
if [ -n "${QDRANT_CID}" ]; then
    QDRANT_SNAP_DIR="${BACKUP_DIR}/b1_qdrant"
    mkdir -p "${QDRANT_SNAP_DIR}"
    if vk_compose exec -T qdrant sh -c 'tar -czf - -C /qdrant/storage .' > "${QDRANT_SNAP_DIR}/qdrant_storage.tar.gz" 2>/dev/null && [ -s "${QDRANT_SNAP_DIR}/qdrant_storage.tar.gz" ]; then
        QDRANT_STATUS="backed_up"
    else
        rm -rf "${QDRANT_SNAP_DIR}"
        vk_die "Qdrant service detected but snapshot export failed."
    fi
fi

MCP_REPLAY_STATUS="not_present"
MCP_CID="$(vk_compose ps -q mcp_relay 2>/dev/null || true)"
if [ -n "${MCP_CID}" ]; then
    MCP_BACKUP_DIR="${BACKUP_DIR}/b1_mcp_replay"
    mkdir -p "${MCP_BACKUP_DIR}"
    if vk_compose exec -T mcp_relay python3 -c '
import sqlite3, sys
from pathlib import Path
src = Path("/var/lib/vk-mcp-replay/replay.db")
if not src.exists():
    sys.exit(2)
with sqlite3.connect(str(src)) as sconn, sqlite3.connect("/tmp/replay_backup.db") as dconn:
    sconn.backup(dconn)
sys.stdout.buffer.write(Path("/tmp/replay_backup.db").read_bytes())
' > "${MCP_BACKUP_DIR}/replay_wal_consistent.db" 2>/dev/null && [ -s "${MCP_BACKUP_DIR}/replay_wal_consistent.db" ]; then
        MCP_REPLAY_STATUS="backed_up"
    else
        rm -rf "${MCP_BACKUP_DIR}"
        MCP_REPLAY_STATUS="present_no_db_yet"
    fi
fi

vk_log_info "[4/5] Writing metadata and scanning backup for leaked secrets..."
GIT_HEAD="$(git rev-parse HEAD 2>/dev/null || echo "unavailable")"
python3 - "${BACKUP_DIR}/metadata.json" "${VK_RESOLVED_PROFILE}" "${VK_MONITORING_ENABLED}" "${VK_PROJECT_NAME}" \
    "${POSTGRES_DB}" "${LITELLM_DB_NAME}" "${PG_VERSION}" "${LITELLM_PG_VERSION}" "${ALEMBIC_CURRENT}" \
    "${GIT_HEAD}" "${REDIS_STATUS}" "${QDRANT_STATUS}" "${MCP_REPLAY_STATUS}" <<'PY'
import datetime, json, sys
from pathlib import Path

out_file = Path(sys.argv[1])
meta = {
    "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "profile": sys.argv[2],
    "monitoring_enabled": sys.argv[3] == "1",
    "compose_project": sys.argv[4],
    "databases": {
        "vk_ai_db": sys.argv[5],
        "litellm_db": sys.argv[6],
    },
    "versions": {
        "vk_ai_db_postgres": sys.argv[7],
        "litellm_db_postgres": sys.argv[8],
    },
    "alembic_current": sys.argv[9],
    "git_head": sys.argv[10],
    "components": {
        "vk_ai_db": {"status": "backed_up", "file": "vk_ai_db.sql"},
        "litellm_db": {"status": "backed_up", "file": "litellm_db.sql"},
        "safe_config": {"status": "backed_up", "directory": "config/"},
        "redis": {"status": sys.argv[11], "backed_up": sys.argv[11] == "backed_up"},
        "qdrant": {"status": sys.argv[12], "backed_up": sys.argv[12] == "backed_up"},
        "mcp_replay_ledger": {"status": sys.argv[13], "backed_up": sys.argv[13] == "backed_up"},
    },
}
out_file.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
PY

# Explicit secret leak scan across all backup files
SECRET_SCAN_VARS=(
    POSTGRES_PASSWORD
    VK_DB_MIGRATION_PASSWORD
    VK_DB_APP_PASSWORD
    REDIS_PASSWORD
    LITELLM_DB_PASSWORD
    LITELLM_ADMIN_KEY
    LITELLM_GATEWAY_KEY
    LITELLM_TEST_KEY
    LITELLM_SALT_KEY
    JWT_SECRET_KEY
    CSRF_SECRET_KEY
    API_KEY_HMAC_SECRET
    POSTGRES_EXPORTER_PASSWORD
    GRAFANA_ADMIN_PASSWORD
    VLLM_API_KEY
)
for svar in "${SECRET_SCAN_VARS[@]}"; do
    sval="${!svar:-}"
    if [ -n "${sval}" ] && [ "${#sval}" -ge 8 ]; then
        if grep -rFq -- "${sval}" "${BACKUP_DIR}" 2>/dev/null; then
            rm -rf "${BACKUP_DIR}"
            vk_die "SECURITY VIOLATION: Plaintext secret '${svar}' leaked into backup directory! Backup aborted and removed."
        fi
    fi
done

vk_log_info "[5/5] Restricting permissions and generating SHA256SUMS..."
find "${BACKUP_DIR}" -type d -exec chmod 700 {} +
find "${BACKUP_DIR}" -type f -exec chmod 600 {} +

(
    cd "${BACKUP_DIR}"
    find . -type f ! -name "SHA256SUMS" | LC_ALL=C sort | xargs sha256sum > SHA256SUMS
)
chmod 600 "${BACKUP_DIR}/SHA256SUMS"

FS_TYPE="$(stat -f -c '%T' "${BACKUP_DIR}" 2>/dev/null || echo "unknown")"
if [ "${FS_TYPE}" != "v9fs" ] && [ "${FS_TYPE}" != "9p" ] && [ "${FS_TYPE}" != "drvfs" ]; then
    DIR_MODE="$(stat -c '%a' "${BACKUP_DIR}")"
    if [ "${DIR_MODE}" != "700" ]; then
        vk_die "Backup directory permissions check failed (expected 700, got ${DIR_MODE})."
    fi
else
    vk_log_warn "Host filesystem (${FS_TYPE}) does not preserve Linux POSIX mode bits; chmod 0700/0600 applied."
fi

verify_backup_dir "${BACKUP_DIR}"
vk_log_info "Backup completed cleanly: ${BACKUP_DIR}"
