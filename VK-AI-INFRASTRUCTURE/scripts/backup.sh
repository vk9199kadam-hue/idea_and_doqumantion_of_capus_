#!/usr/bin/env bash
set -euo pipefail

# Back up both vk_ai_db (VK Control Plane) and litellm_db (LiteLLM virtual keys)
# internally via docker compose exec without publishing database ports.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

if [ ! -f ".env" ]; then
    echo "ERROR: .env not found." >&2
    exit 1
fi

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
    export "${key}=${val}"
done < .env

TIMESTAMP="$(date -u +%Y%m%d_%H%M%S)"
BACKUP_DIR="${PROJECT_ROOT}/backups/${TIMESTAMP}"
mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

echo "[1/2] Backing up VK database (${POSTGRES_DB:-vk_ai_db})..."
docker compose --profile laptop exec -T postgres \
    pg_dump -U "${POSTGRES_USER:-vk_postgres_admin}" -d "${POSTGRES_DB:-vk_ai_db}" \
    --clean --if-exists \
    > "${BACKUP_DIR}/vk_ai_db.sql"

echo "[2/2] Backing up LiteLLM database (${LITELLM_DB_NAME:-litellm_db})..."
docker compose --profile laptop exec -T litellm_db \
    pg_dump -U "${LITELLM_DB_USER:-litellm_user}" -d "${LITELLM_DB_NAME:-litellm_db}" \
    --clean --if-exists --no-owner \
    > "${BACKUP_DIR}/litellm_db.sql"

chmod 600 "${BACKUP_DIR}/vk_ai_db.sql" "${BACKUP_DIR}/litellm_db.sql"
echo "Backups written to backups/${TIMESTAMP}/ (vk_ai_db.sql, litellm_db.sql)"
