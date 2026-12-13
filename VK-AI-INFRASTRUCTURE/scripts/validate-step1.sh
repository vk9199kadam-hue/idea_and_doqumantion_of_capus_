#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

if [ ! -f ".env" ]; then
    echo "ERROR: .env not found. Copy .env.example to .env first." >&2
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

echo "[1/6] Validating Docker Compose configuration..."
docker compose --profile laptop config >/dev/null

echo "[2/6] Verifying running container health and non-root FastAPI user..."
docker compose --profile laptop ps
FASTAPI_UID="$(docker compose --profile laptop exec -T fastapi id -u)"
if [ "${FASTAPI_UID}" = "0" ]; then
    echo "ERROR: FastAPI must not run as root (uid=0)." >&2
    exit 1
fi
echo "FastAPI non-root uid: ${FASTAPI_UID}"

echo "[3/6] Verifying no unintended public ports (5432/6379) and localhost-only FastAPI binding..."
docker compose --profile laptop ps --format 'table {{.Name}}\t{{.Status}}\t{{.Ports}}'

check_no_host_port() {
    local svc="$1"
    local cport="$2"
    local cid
    cid="$(docker compose --profile laptop ps -q "${svc}")"
    if [ -z "${cid}" ]; then
        echo "ERROR: Service '${svc}' is not running." >&2
        exit 1
    fi

    local bindings
    bindings="$(docker inspect --format '{{json .HostConfig.PortBindings}}' "${cid}")"
    if [ "${bindings}" != "{}" ] && [ "${bindings}" != "null" ]; then
        echo "ERROR: Service '${svc}' has host port bindings configured: ${bindings}" >&2
        exit 1
    fi

    local compose_port
    compose_port="$(docker compose --profile laptop port "${svc}" "${cport}" 2>/dev/null || true)"
    if [ -n "${compose_port}" ] && [ "${compose_port}" != ":0" ]; then
        echo "ERROR: Service '${svc}' exposes port ${cport} on host: ${compose_port}" >&2
        exit 1
    fi
}

check_no_host_port postgres 5432
check_no_host_port redis 6379

FASTAPI_PORT="$(docker compose --profile laptop port fastapi 8000 2>/dev/null || true)"
if [ "${FASTAPI_PORT}" != "127.0.0.1:8000" ]; then
    echo "ERROR: Expected fastapi port 8000 bound strictly to 127.0.0.1:8000, got: '${FASTAPI_PORT}'" >&2
    exit 1
fi
echo "Port isolation verified: postgres/redis unpublished, fastapi bound to ${FASTAPI_PORT}."

echo "[4/6] Running Alembic upgrade head with migration credentials..."
docker compose --profile laptop exec -T \
    -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL:?MIGRATION_DATABASE_URL is required in .env}" \
    fastapi alembic upgrade head

echo "[5/6] Running pytest suite (health, credential isolation, disposable DB migration rollback)..."
docker compose --profile laptop exec -T \
    -e "TEST_DATABASE_URL=${TEST_DATABASE_URL:?TEST_DATABASE_URL is required in .env}" \
    fastapi pytest -v

echo "[6/6] Checking /health/live, /health/ready, and /health..."
docker compose --profile laptop exec -T fastapi python -c "
import urllib.request
for path in ['/health/live', '/health/ready', '/health']:
    r = urllib.request.urlopen(f'http://127.0.0.1:8000{path}', timeout=3)
    print(path, r.status, r.read().decode())
"

echo "Step 1 validation passed."
