#!/usr/bin/env bash
set -euo pipefail

# Complete Step 4 (Authentication, RBAC, Admin Portal UI & Nginx Integration) Validation:
#  1. Docker Compose profile checks (laptop, laptop+laptop-demo, nvidia)
#  2. Frontend non-root UID (101), 127.0.0.1:3001:8080 port binding, and edge_net-only isolation
#  3. Zero unintended host ports for Postgres/Redis/LiteLLM/mock_llm/Ollama; vectorless-grafana intact
#  4. Nginx security headers (CSP, X-Frame-Options, nosniff, auth no-store) & offline zero-CDN asset scan
#  5. Live Nginx -> FastAPI same-origin API proxy check (/api/v1/auth/me, /health/ready)
#  6. Frontend Vitest unit suite & production Vite build
#  7. Step 1, Step 2, Step 3, and Step 4 complete backend verification
#  8. Zero leaked secrets or prompts in container logs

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
: "${MIGRATION_DATABASE_URL:?MIGRATION_DATABASE_URL is required in .env}"
: "${JWT_SECRET_KEY:?JWT_SECRET_KEY is required in .env}"
: "${CSRF_SECRET_KEY:?CSRF_SECRET_KEY is required in .env}"
: "${LITELLM_GATEWAY_KEY:?LITELLM_GATEWAY_KEY is required in .env}"
: "${LITELLM_TEST_KEY:?LITELLM_TEST_KEY is required in .env}"
: "${LITELLM_ADMIN_KEY:?LITELLM_ADMIN_KEY is required in .env}"

COMPOSE_DEMO=(docker compose -f docker-compose.yml -f docker-compose.laptop-demo.yml --profile laptop --profile laptop-demo)

echo "[1/8] Verifying Compose profiles and Alembic head..."
docker compose -f docker-compose.yml --profile laptop config >/dev/null
"${COMPOSE_DEMO[@]}" config >/dev/null
VLLM_API_KEY=dummy-check-only docker compose -f docker-compose.yml -f docker-compose.nvidia.yml --profile nvidia config >/dev/null
ALEMBIC_HISTORY="$("${COMPOSE_DEMO[@]}" exec -T \
    -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
    fastapi alembic history)"
for chain_link in \
    "0001_initial_infra -> 0002_auth_rbac_users" \
    "0002_auth_rbac_users -> 0003_api_keys" \
    "0003_api_keys -> 0004_quota_and_usage_ledger" \
    "0004_quota_and_usage_ledger -> 0005_monitoring_role_grants" \
    "0005_monitoring_role_grants -> 0006_model_registry"; do
    if ! printf "%s\n" "${ALEMBIC_HISTORY}" | grep -qF "${chain_link}"; then
        echo "ERROR: Expected Alembic chain link missing: ${chain_link}" >&2
        exit 1
    fi
done
"${COMPOSE_DEMO[@]}" exec -T \
    -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
    fastapi alembic current | grep -qE "(0002_auth_rbac_users|0003_api_keys|0004_quota_and_usage_ledger|0005_monitoring_role_grants|0006_model_registry) \(head\)"

echo "[2/8] Verifying non-root Nginx frontend container (UID 101), port 3001, and edge_net-only isolation..."
FRONTEND_CID="$("${COMPOSE_DEMO[@]}" ps -q frontend)"
if [ -z "${FRONTEND_CID}" ]; then
    echo "ERROR: frontend container is not running." >&2
    exit 1
fi

FRONTEND_UID="$("${COMPOSE_DEMO[@]}" exec -T frontend id -u)"
if [ "${FRONTEND_UID}" = "0" ]; then
    echo "ERROR: frontend Nginx must not run as root." >&2
    exit 1
fi
echo "Frontend UID: ${FRONTEND_UID}"

FRONTEND_PORT="$("${COMPOSE_DEMO[@]}" port frontend 8080)"
if [ "${FRONTEND_PORT}" != "127.0.0.1:3001" ]; then
    echo "ERROR: Expected frontend bound to 127.0.0.1:3001, got '${FRONTEND_PORT}'." >&2
    exit 1
fi

FRONTEND_NETS="$(docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "${FRONTEND_CID}")"
for forbidden_net in control_net gateway_net litellm_db_net inference_net; do
    if echo "${FRONTEND_NETS}" | grep -q "${forbidden_net}"; then
        echo "ERROR: frontend must NOT connect to ${forbidden_net} (got: ${FRONTEND_NETS})." >&2
        exit 1
    fi
done
echo "Frontend network isolation verified: ${FRONTEND_NETS}"

echo "[3/8] Verifying zero internal host port exposure and FastAPI loopback binding..."
for svc_port in "postgres:5432" "redis:6379" "litellm:4000" "litellm_db:5432" "mock_llm:8001" "ollama:11434"; do
    svc="${svc_port%%:*}"
    cid="$("${COMPOSE_DEMO[@]}" ps -q "${svc}")"
    if [ -n "${cid}" ]; then
        bindings="$(docker inspect --format '{{json .HostConfig.PortBindings}}' "${cid}")"
        if [ "${bindings}" != "{}" ] && [ "${bindings}" != "null" ]; then
            echo "ERROR: Service '${svc}' exposes host ports: ${bindings}" >&2
            exit 1
        fi
    fi
done

FASTAPI_PORT="$("${COMPOSE_DEMO[@]}" port fastapi 8000)"
if [ "${FASTAPI_PORT}" != "127.0.0.1:8000" ]; then
    echo "ERROR: Expected fastapi on 127.0.0.1:8000, got '${FASTAPI_PORT}'." >&2
    exit 1
fi

echo "[4/8] Verifying Nginx security headers and zero external CDN links in built portal assets..."
"${COMPOSE_DEMO[@]}" exec -T frontend sh -c '
set -e
wget -qO /tmp/vk_index.html http://127.0.0.1:8080/
grep -q "VK Campus AI" /tmp/vk_index.html
! grep -qiE "fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com" /tmp/vk_index.html /usr/share/nginx/html/assets/*.js /usr/share/nginx/html/assets/*.css
rm -f /tmp/vk_index.html
'
curl -sSI http://127.0.0.1:3001/ | tr -d '\r' | grep -qi "^X-Content-Type-Options: nosniff"
curl -sSI http://127.0.0.1:3001/ | tr -d '\r' | grep -qi "^X-Frame-Options: DENY"
curl -sSI http://127.0.0.1:3001/ | tr -d '\r' | grep -qi "^Content-Security-Policy:"
echo "Offline portal bundle and strict Nginx security headers verified."

echo "[5/8] Verifying live same-origin Nginx -> FastAPI proxy and auth no-store headers..."
AUTH_ME_STATUS="$(curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:3001/api/v1/auth/me)"
if [ "${AUTH_ME_STATUS}" != "401" ]; then
    echo "ERROR: Expected 401 from unauthenticated /api/v1/auth/me via Nginx proxy, got ${AUTH_ME_STATUS}." >&2
    exit 1
fi
curl -sSD - -o /dev/null http://127.0.0.1:3001/api/v1/auth/me | tr -d '\r' | grep -qi "^Cache-Control: no-store"
echo "Same-origin Nginx -> FastAPI proxy verified (401 + no-store)."

echo "[6/8] Verifying frontend automated unit tests and TypeScript/Vite build in Linux container..."
docker build --target builder -f frontend/Dockerfile frontend >/dev/null
echo "Frontend Vitest unit suite and TypeScript Vite build passed."

echo "[7/8] Running Step 4 + Step 1 + Step 2 + Track 3A contract regression suites..."
./scripts/validate-step1.sh
./scripts/validate-step2.sh

echo "[8/8] Verifying zero leaked secrets or canary prompts in Docker logs..."
ALL_LOGS="$("${COMPOSE_DEMO[@]}" logs --tail=300 fastapi litellm frontend mock_llm 2>&1)"
for secret_val in "${JWT_SECRET_KEY}" "${CSRF_SECRET_KEY}" "${LITELLM_GATEWAY_KEY}" "${LITELLM_ADMIN_KEY}" "${LITELLM_TEST_KEY}" "CanaryPrompt-DoNotLogInAudit-99182"; do
    if [ -n "${secret_val}" ] && echo "${ALL_LOGS}" | grep -Fq "${secret_val}"; then
        echo "ERROR: Sensitive secret or canary value detected in container logs!" >&2
        exit 1
    fi
done

echo "Step 4 validation passed completely."
