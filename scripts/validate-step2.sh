#!/usr/bin/env bash
set -euo pipefail

# Complete Step 2 validation:
# - Compose validation & internal network isolation (gateway_net, litellm_db_net, control_net)
# - Zero host ports on postgres, redis, litellm, litellm_db, mock_llm
# - FastAPI env excludes LITELLM_ADMIN_KEY and LITELLM_TEST_KEY
# - LiteLLM /health/liveliness and /health/readiness
# - Full pytest suite (7 Step 1 tests + 8 Step 2 integration tests, 0 skipped)
# - Zero leaked keys or prompts in container logs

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

: "${TEST_DATABASE_URL:?TEST_DATABASE_URL is required in .env}"
: "${LITELLM_GATEWAY_KEY:?LITELLM_GATEWAY_KEY is required in .env (run ./scripts/provision-litellm-keys.sh)}"
: "${LITELLM_TEST_KEY:?LITELLM_TEST_KEY is required in .env (run ./scripts/provision-litellm-keys.sh)}"
: "${LITELLM_ADMIN_KEY:?LITELLM_ADMIN_KEY is required in .env}"

echo "[1/7] Validating Compose config..."
docker compose --profile laptop config >/dev/null

echo "[2/7] Checking network internal flags..."
for net in control_net gateway_net litellm_db_net; do
    internal_flag="$(docker network inspect "vk-ai-infrastructure_${net}" --format '{{.Internal}}')"
    if [ "${internal_flag}" != "true" ]; then
        echo "ERROR: Network ${net} must have Internal=true (got ${internal_flag})." >&2
        exit 1
    fi
done
echo "All internal networks verified (control_net, gateway_net, litellm_db_net)."

echo "[3/7] Checking zero host ports on internal services..."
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
        echo "ERROR: Service '${svc}' exposes host ports: ${bindings}" >&2
        exit 1
    fi
    local cp
    cp="$(docker compose --profile laptop port "${svc}" "${cport}" 2>/dev/null || true)"
    if [ -n "${cp}" ] && [ "${cp}" != ":0" ]; then
        echo "ERROR: Service '${svc}' publishes port ${cport}: ${cp}" >&2
        exit 1
    fi
}
check_no_host_port postgres 5432
check_no_host_port redis 6379
check_no_host_port litellm 4000
check_no_host_port litellm_db 5432
check_no_host_port mock_llm 8001

FASTAPI_PORT="$(docker compose --profile laptop port fastapi 8000 2>/dev/null || true)"
if [ "${FASTAPI_PORT}" != "127.0.0.1:8000" ]; then
    echo "ERROR: Expected fastapi bound to 127.0.0.1:8000, got ${FASTAPI_PORT}" >&2
    exit 1
fi
echo "Port isolation passed for all Step 1 + Step 2 containers."

echo "[4/7] Verifying FastAPI runtime env excludes LITELLM_ADMIN_KEY and LITELLM_TEST_KEY..."
if docker compose --profile laptop exec -T fastapi env | grep -Eq '^(LITELLM_ADMIN_KEY|LITELLM_TEST_KEY)='; then
    echo "ERROR: Persistent FastAPI runtime must never hold LITELLM_ADMIN_KEY or LITELLM_TEST_KEY!" >&2
    exit 1
fi

echo "[5/7] Checking LiteLLM /health/liveliness and /health/readiness..."
docker compose --profile laptop exec -T litellm python3 -c "
import urllib.request
for p in ['/health/liveliness', '/health/readiness']:
    r = urllib.request.urlopen(f'http://127.0.0.1:4000{p}', timeout=3)
    print(p, r.status, r.read().decode())
"

echo "[6/7] Running full pytest suite (Step 1 + Step 2 integration tests)..."
docker compose --profile laptop exec -T \
    -e "TEST_DATABASE_URL=${TEST_DATABASE_URL}" \
    -e "LITELLM_TEST_KEY=${LITELLM_TEST_KEY}" \
    fastapi pytest -v

echo "[7/7] Checking container logs for leaked keys or test prompts..."
LOGS="$(docker compose --profile laptop logs --no-color)"
for secret in "${LITELLM_ADMIN_KEY}" "${LITELLM_GATEWAY_KEY}" "${LITELLM_TEST_KEY}" "SECRET_PROMPT_DO_NOT_LOG_12345"; do
    if printf "%s" "${LOGS}" | grep -Fq "${secret}"; then
        echo "ERROR: Sensitive secret/prompt leaked into container logs!" >&2
        exit 1
    fi
done
echo "Log hygiene verified: zero keys or prompts leaked."
echo "Step 2 validation passed."
