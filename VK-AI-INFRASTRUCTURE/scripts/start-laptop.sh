#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

WITH_DEMO=0
for arg in "$@"; do
    case "${arg}" in
        --with-demo)
            WITH_DEMO=1
            ;;
        *nvidia*|--nvidia)
            echo "ERROR: Incompatible profile combination: 'nvidia' cannot be used with start-laptop.sh." >&2
            exit 1
            ;;
        *)
            echo "ERROR: Unknown argument '${arg}'. Supported flag: --with-demo" >&2
            exit 1
            ;;
    esac
done

# Enforce mutual exclusion against COMPOSE_PROFILES containing nvidia
if [ -n "${COMPOSE_PROFILES:-}" ]; then
    IFS=',' read -r -a env_profiles <<< "${COMPOSE_PROFILES}"
    for prof in "${env_profiles[@]}"; do
        prof="$(printf "%s" "${prof}" | tr -d '[:space:]')"
        case "${prof}" in
            ""|laptop) ;;
            laptop-demo)
                WITH_DEMO=1
                ;;
            nvidia)
                echo "ERROR: COMPOSE_PROFILES='${COMPOSE_PROFILES}' combines incompatible 'nvidia' profile with laptop startup." >&2
                exit 1
                ;;
            *)
                echo "ERROR: Unsupported profile '${prof}' in COMPOSE_PROFILES." >&2
                exit 1
                ;;
        esac
    done
fi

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

if [ "${WITH_DEMO}" -eq 1 ]; then
    COMPOSE_CMD=(docker compose -f docker-compose.yml -f docker-compose.laptop-demo.yml --profile laptop --profile laptop-demo)
    PROFILE_LABEL="laptop + laptop-demo"
else
    COMPOSE_CMD=(docker compose -f docker-compose.yml --profile laptop)
    PROFILE_LABEL="laptop"
fi

echo "[1/4] Validating Docker Compose config (${PROFILE_LABEL})..."
"${COMPOSE_CMD[@]}" config >/dev/null

echo "[2/4] Building and starting services (${PROFILE_LABEL})..."
"${COMPOSE_CMD[@]}" up -d --build --wait

echo "[3/4] Running Alembic migrations with separate migration credentials..."
"${COMPOSE_CMD[@]}" exec -T \
    -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL:?MIGRATION_DATABASE_URL is required in .env}" \
    fastapi alembic upgrade head

echo "[4/4] Verifying FastAPI readiness endpoint..."
"${COMPOSE_CMD[@]}" exec -T fastapi python -c \
    "import urllib.request; resp = urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=3); print(resp.read().decode())"

echo "VK-AI-INFRASTRUCTURE (${PROFILE_LABEL}) is up and healthy on http://127.0.0.1:8000"
