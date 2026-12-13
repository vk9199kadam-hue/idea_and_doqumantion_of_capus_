#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

if [ ! -f ".env" ]; then
    echo "ERROR: .env not found. Copy .env.example to .env and configure local passwords first." >&2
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

echo "[1/4] Validating Docker Compose config (laptop profile)..."
docker compose --profile laptop config >/dev/null

echo "[2/4] Building and starting postgres, redis, and fastapi..."
docker compose --profile laptop up -d --build --wait

echo "[3/4] Running Alembic migrations with separate migration credentials..."
docker compose --profile laptop exec -T \
    -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL:?MIGRATION_DATABASE_URL is required in .env}" \
    fastapi alembic upgrade head

echo "[4/4] Verifying FastAPI readiness endpoint..."
docker compose --profile laptop exec -T fastapi python -c \
    "import urllib.request; resp = urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=3); print(resp.read().decode())"

echo "VK-AI-INFRASTRUCTURE Step 1 (laptop profile) is up and healthy on http://127.0.0.1:8000"
