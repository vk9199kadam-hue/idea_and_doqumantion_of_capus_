#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

# Enforce mutual exclusion against laptop / laptop-demo via CLI args or COMPOSE_PROFILES
for arg in "$@"; do
    case "${arg}" in
        *laptop*|--with-demo)
            echo "ERROR: Incompatible profile combination: '${arg}' cannot be combined with nvidia production startup." >&2
            exit 1
            ;;
        *)
            echo "ERROR: Unknown argument '${arg}'." >&2
            exit 1
            ;;
    esac
done

if [ -n "${COMPOSE_PROFILES:-}" ]; then
    IFS=',' read -r -a env_profiles <<< "${COMPOSE_PROFILES}"
    for prof in "${env_profiles[@]}"; do
        prof="$(printf "%s" "${prof}" | tr -d '[:space:]')"
        case "${prof}" in
            ""|nvidia) ;;
            laptop|laptop-demo)
                echo "ERROR: COMPOSE_PROFILES='${COMPOSE_PROFILES}' combines incompatible '${prof}' profile with nvidia production startup." >&2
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

if [ "${VK_STEP3B_HARDWARE_APPROVED:-false}" != "true" ]; then
    echo "ERROR: TRACK 3B BLOCKED — HARDWARE NOT VERIFIED." >&2
    echo "Run Step 3B.1 hardware audit on the college Ubuntu GPU server before activating nvidia profile." >&2
    exit 1
fi

if ! command -v nvidia-smi >/dev/null 2>&1 || ! command -v nvidia-ctk >/dev/null 2>&1; then
    echo "ERROR: NVIDIA driver or NVIDIA Container Toolkit (nvidia-ctk) is not installed on this host." >&2
    exit 1
fi

: "${VLLM_API_KEY:?VLLM_API_KEY is required in .env for nvidia profile}"

COMPOSE_CMD=(docker compose -f docker-compose.yml -f docker-compose.nvidia.yml --profile nvidia)

echo "[1/4] Validating Docker Compose config (nvidia profile)..."
"${COMPOSE_CMD[@]}" config >/dev/null

echo "[2/4] Starting production NVIDIA GPU services..."
"${COMPOSE_CMD[@]}" up -d --build --wait

echo "[3/4] Running Alembic migrations with separate migration credentials..."
"${COMPOSE_CMD[@]}" exec -T \
    -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL:?MIGRATION_DATABASE_URL is required in .env}" \
    fastapi alembic upgrade head

echo "[4/4] Verifying FastAPI readiness endpoint..."
"${COMPOSE_CMD[@]}" exec -T fastapi python -c \
    "import urllib.request; resp = urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=3); print(resp.read().decode())"

echo "VK-AI-INFRASTRUCTURE (nvidia profile) is up and healthy on http://127.0.0.1:8000"
