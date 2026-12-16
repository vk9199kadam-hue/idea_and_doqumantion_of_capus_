#!/usr/bin/env bash
set -euo pipefail

# VK Campus AI (VK-AI-INFRASTRUCTURE) — H4.5 Unified Hosting Validation Script
#
# Coordinates profile-aware validation across Steps 1–7, H2, H3, and H4:
#   - Compose & profile mutual exclusion
#   - Container health & network isolation
#   - Zero unintended public ports & FastAPI secret isolation
#   - Alembic migration state & /health/live + /health/ready
#   - Backend complete regression suite + egress proxy tests + frontend Vitest/Vite build
#   - Nginx security headers, /v1/ routing, SSE buffering settings, offline zero-CDN bundle
#   - Production TLS config / container verification
#   - Backup integrity verification & optional disposable restore test
#   - Log hygiene (zero secret leaks)
#
# Outputs explicit PASS / FAIL / SKIP / BLOCKED counters. A skipped or blocked
# check is NEVER counted as PASS.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

PROFILE="${VK_DEPLOY_PROFILE:-laptop}"
MONITORING=0
ENV_FILE=".env"
PROJECT_NAME="${COMPOSE_PROJECT_NAME:-}"
WITH_RESTORE_TEST=0
WITH_TLS_TEST=0
RUN_PYTEST=1
RUN_FRONTEND_BUILD=1

PASS_COUNT=0
FAIL_COUNT=0
SKIP_COUNT=0
BLOCKED_COUNT=0
RESULTS_LOG=()

usage() {
    cat <<'EOF'
Usage: ./scripts/validate-hosting.sh [options]

Options:
  --profile <name>         Deployment profile: laptop (default), laptop-demo, nvidia, external
  --monitoring             Include monitoring stack checks (--profile monitoring)
  --env-file <path>        Env file path (default: .env)
  --project-name <name>    Docker Compose project name override
  --with-restore-test      Run full isolated disposable PostgreSQL backup/restore test
  --with-tls-test          Run live Nginx TLS container test (ports 18080/18443)
  --skip-pytest            Skip container pytest suite (explicitly reported as SKIP)
  --skip-frontend-build    Skip frontend Docker builder test (explicitly reported as SKIP)
  -h, --help               Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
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
        --with-restore-test)
            WITH_RESTORE_TEST=1
            shift
            ;;
        --with-tls-test)
            WITH_TLS_TEST=1
            shift
            ;;
        --skip-pytest)
            RUN_PYTEST=0
            shift
            ;;
        --skip-frontend-build)
            RUN_FRONTEND_BUILD=0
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

record_pass() {
    PASS_COUNT=$((PASS_COUNT + 1))
    RESULTS_LOG+=("[PASS] $1")
    printf '[PASS] %s\n' "$1"
}

record_fail() {
    FAIL_COUNT=$((FAIL_COUNT + 1))
    RESULTS_LOG+=("[FAIL] $1")
    printf '[FAIL] %s\n' "$1" >&2
}

record_skip() {
    SKIP_COUNT=$((SKIP_COUNT + 1))
    RESULTS_LOG+=("[SKIP] $1")
    printf '[SKIP] %s\n' "$1"
}

record_blocked() {
    BLOCKED_COUNT=$((BLOCKED_COUNT + 1))
    RESULTS_LOG+=("[BLOCKED] $1")
    printf '[BLOCKED] %s\n' "$1"
}

vk_load_env_file "${ENV_FILE}"
vk_build_compose_args "${PROFILE}" "${MONITORING}" "${PROJECT_NAME}"

vk_log_info "Starting unified hosting validation (profile=${VK_RESOLVED_PROFILE}, monitoring=${MONITORING})..."

# ---------------------------------------------------------------------------
# 1. Compose Configurations & Profile Mutual-Exclusion Guards
# ---------------------------------------------------------------------------
if docker compose -f docker-compose.yml --profile laptop config >/dev/null 2>&1 \
    && docker compose -f docker-compose.yml -f docker-compose.laptop-demo.yml --profile laptop --profile laptop-demo config >/dev/null 2>&1 \
    && VLLM_API_KEY="${VLLM_API_KEY:-dummy-syntax-check-only}" docker compose -f docker-compose.yml -f docker-compose.nvidia.yml --profile nvidia config >/dev/null 2>&1 \
    && POSTGRES_EXPORTER_PASSWORD="${POSTGRES_EXPORTER_PASSWORD:-dummy-syntax-check}" GRAFANA_ADMIN_PASSWORD="${GRAFANA_ADMIN_PASSWORD:-dummy-syntax-check}" docker compose -f docker-compose.yml -f docker-compose.monitoring.yml --profile laptop --profile monitoring config >/dev/null 2>&1 \
    && VK_TLS_CERT_PATH="/etc/vk-ai/certs/fullchain.pem" VK_TLS_KEY_PATH="/etc/vk-ai/certs/privkey.pem" docker compose -f docker-compose.yml -f deploy/nginx/docker-compose.prod-tls.yml --profile laptop config >/dev/null 2>&1; then
    record_pass "All Docker Compose profiles and TLS/monitoring overlays validate cleanly"
else
    record_fail "One or more Docker Compose profile configurations failed validation"
fi

# Profile mutual-exclusion rejection checks
if ! ./scripts/start-laptop.sh --nvidia >/dev/null 2>&1 \
    && ! env COMPOSE_PROFILES="laptop,nvidia" ./scripts/start-laptop.sh >/dev/null 2>&1 \
    && ! ./scripts/start-nvidia.sh --laptop >/dev/null 2>&1 \
    && ! env COMPOSE_PROFILES="laptop-demo,nvidia" ./scripts/start-nvidia.sh >/dev/null 2>&1; then
    record_pass "Profile mutual exclusion guards reject incompatible laptop/nvidia combinations"
else
    record_fail "Profile mutual exclusion guard failed to reject incompatible profile arguments"
fi

# ---------------------------------------------------------------------------
# 2. Profile Container Health
# ---------------------------------------------------------------------------
EXPECTED_SERVICES=(postgres redis fastapi litellm_db llm_egress_proxy litellm litellm_sync frontend)
case "${VK_RESOLVED_PROFILE}" in
    laptop|external) EXPECTED_SERVICES+=(mock_llm) ;;
    laptop-demo) EXPECTED_SERVICES+=(mock_llm ollama) ;;
    nvidia) EXPECTED_SERVICES+=(vllm) ;;
esac
if [ "${MONITORING}" -eq 1 ]; then
    EXPECTED_SERVICES+=(metrics_bridge postgres_exporter redis_exporter alertmanager prometheus grafana)
fi

HEALTH_FAIL=0
for svc in "${EXPECTED_SERVICES[@]}"; do
    cid="$(vk_compose ps -q "${svc}" 2>/dev/null || true)"
    if [ -z "${cid}" ]; then
        record_fail "Service '${svc}' container missing/not running for profile=${VK_RESOLVED_PROFILE}"
        HEALTH_FAIL=1
        continue
    fi
    state="$(docker inspect --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "${cid}")"
    case "${state}" in
        "running|healthy"|"running|none") ;;
        *)
            record_fail "Service '${svc}' unhealthy (${state})"
            HEALTH_FAIL=1
            ;;
    esac
done
if [ "${HEALTH_FAIL}" -eq 0 ]; then
    record_pass "All expected containers running and healthy (${#EXPECTED_SERVICES[@]} services)"
fi

# ---------------------------------------------------------------------------
# 3. Network Isolation & Port Exposure
# ---------------------------------------------------------------------------
NET_FAIL=0
NET_CHECK_LIST=(control_net gateway_net litellm_db_net inference_net)
if [ "${MONITORING}" -eq 1 ]; then
    NET_CHECK_LIST+=(monitoring_net postgres_exporter_net redis_exporter_net grafana_net)
fi
for net_short in "${NET_CHECK_LIST[@]}"; do
    full_net="${VK_PROJECT_NAME}_${net_short}"
    if docker network inspect "${full_net}" >/dev/null 2>&1; then
        is_int="$(docker network inspect "${full_net}" --format '{{.Internal}}')"
        if [ "${is_int}" != "true" ]; then
            record_fail "Docker network '${full_net}' must have Internal=true (got '${is_int}')"
            NET_FAIL=1
        fi
    fi
done

for svc in postgres redis litellm litellm_db litellm_sync llm_egress_proxy mock_llm ollama vllm; do
    cid="$(vk_compose ps -q "${svc}" 2>/dev/null || true)"
    [ -z "${cid}" ] && continue
    bindings="$(docker inspect --format '{{json .HostConfig.PortBindings}}' "${cid}")"
    if [ "${bindings}" != "{}" ] && [ "${bindings}" != "null" ]; then
        record_fail "Internal service '${svc}' exposes forbidden host port bindings: ${bindings}"
        NET_FAIL=1
    fi
done

FASTAPI_CID="$(vk_compose ps -q fastapi 2>/dev/null || true)"
if [ -n "${FASTAPI_CID}" ]; then
    FASTAPI_NETS="$(docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "${FASTAPI_CID}")"
    if printf '%s' "${FASTAPI_NETS}" | grep -qE "litellm_db_net|inference_net"; then
        record_fail "FastAPI connected to forbidden network: ${FASTAPI_NETS}"
        NET_FAIL=1
    fi
    if vk_compose exec -T fastapi env | grep -Eq '^(LITELLM_ADMIN_KEY|LITELLM_TEST_KEY|LITELLM_SALT_KEY)='; then
        record_fail "FastAPI runtime environment leaks forbidden LiteLLM admin/test/salt keys"
        NET_FAIL=1
    fi
fi

if [ "${NET_FAIL}" -eq 0 ]; then
    record_pass "Internal network isolation, zero unintended host ports, and FastAPI key boundary verified"
fi

# ---------------------------------------------------------------------------
# 4. FastAPI Readiness & Alembic Head
# ---------------------------------------------------------------------------
if [ -n "${FASTAPI_CID}" ] && vk_compose exec -T fastapi python -c "
import json, urllib.request
for path in ('/health/live', '/health/ready'):
    r = urllib.request.urlopen(f'http://127.0.0.1:8000{path}', timeout=5)
    assert r.status == 200
print('ok')
" >/dev/null 2>&1; then
    record_pass "FastAPI /health/live and /health/ready return HTTP 200"
else
    record_fail "FastAPI /health/live or /health/ready check failed"
fi

if [ -n "${FASTAPI_CID}" ] && [ -n "${MIGRATION_DATABASE_URL:-}" ]; then
    ALEMBIC_CUR="$(vk_compose exec -T -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" fastapi alembic current 2>&1 || true)"
    if printf '%s\n' "${ALEMBIC_CUR}" | grep -q "0006_model_registry (head)"; then
        record_pass "Alembic current matches 0006_model_registry (head)"
    else
        record_fail "Alembic current check failed: ${ALEMBIC_CUR}"
    fi
else
    record_fail "Cannot check Alembic state (fastapi container or MIGRATION_DATABASE_URL missing)"
fi

# ---------------------------------------------------------------------------
# 5. Live Nginx Edge, Security Headers, /v1/ Routing & Offline Zero-CDN Bundle
# ---------------------------------------------------------------------------
FRONTEND_CID="$(vk_compose ps -q frontend 2>/dev/null || true)"
if [ -n "${FRONTEND_CID}" ]; then
    FRONTEND_ADDR="$(vk_compose port frontend 8080 2>/dev/null || true)"
    BASE_URL="http://${FRONTEND_ADDR:-127.0.0.1:3001}"
    if curl -sSI "${BASE_URL}/" | tr -d '\r' | grep -qi "^X-Content-Type-Options: nosniff" \
        && curl -sSI "${BASE_URL}/" | tr -d '\r' | grep -qi "^X-Frame-Options: DENY" \
        && curl -sSI "${BASE_URL}/" | tr -d '\r' | grep -qi "^Content-Security-Policy:"; then
        record_pass "Live Nginx security headers verified (${BASE_URL})"
    else
        record_fail "Live Nginx security headers missing at ${BASE_URL}"
    fi

    # Verify /v1/ and /api/v1/auth/me fail-closed through Nginx without leaking 404 SPA fallback
    V1_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "${BASE_URL}/v1/models" || echo "000")"
    AUTH_ME_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "${BASE_URL}/api/v1/auth/me" || echo "000")"
    METRICS_CODE="$(curl -sS -o /dev/null -w '%{http_code}' "${BASE_URL}/metrics" || echo "000")"
    if [ "${V1_CODE}" = "401" ] && [ "${AUTH_ME_CODE}" = "401" ] && [ "${METRICS_CODE}" = "404" ]; then
        record_pass "Nginx routing verified (/v1/models=401, /api/v1/auth/me=401, /metrics=404)"
    else
        record_fail "Nginx routing mismatch (v1=${V1_CODE}, auth_me=${AUTH_ME_CODE}, metrics=${METRICS_CODE})"
    fi

    if vk_compose exec -T frontend sh -c '! grep -qiE "fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com" /usr/share/nginx/html/index.html /usr/share/nginx/html/assets/*.js /usr/share/nginx/html/assets/*.css'; then
        record_pass "Frontend assets verified 100% offline (zero external CDN references)"
    else
        record_fail "Frontend bundle references disallowed external CDN domains"
    fi
else
    record_fail "Frontend Nginx container not running"
fi

# ---------------------------------------------------------------------------
# 6. Backend Regression Suite (Steps 1–7, H2, H3) + Egress Proxy + H4.1/H4.2
# ---------------------------------------------------------------------------
if [ "${RUN_PYTEST}" -eq 1 ]; then
    if [ -n "${FASTAPI_CID}" ] && [ -n "${TEST_DATABASE_URL:-}" ]; then
        PYTEST_OUT_FILE="$(mktemp)"
        if vk_compose exec -T \
            -e "TEST_DATABASE_URL=${TEST_DATABASE_URL}" \
            -e "LITELLM_TEST_KEY=${LITELLM_TEST_KEY:-}" \
            -e "POSTGRES_EXPORTER_PASSWORD=${POSTGRES_EXPORTER_PASSWORD:-}" \
            fastapi pytest -q >"${PYTEST_OUT_FILE}" 2>&1; then
            PYTEST_SUMMARY="$(tail -n 1 "${PYTEST_OUT_FILE}" | tr -d '\r')"
            if printf '%s' "${PYTEST_SUMMARY}" | grep -qi "skipped"; then
                record_fail "Backend pytest suite reported unexpected skips: ${PYTEST_SUMMARY}"
            else
                record_pass "Backend full regression suite (Steps 1-7 + H2 + H3): ${PYTEST_SUMMARY}"
            fi
        else
            tail -n 20 "${PYTEST_OUT_FILE}" >&2 || true
            record_fail "Backend pytest regression suite failed"
        fi
        rm -f "${PYTEST_OUT_FILE}"
    else
        record_fail "Cannot run backend pytest (fastapi container or TEST_DATABASE_URL unavailable)"
    fi
else
    record_skip "Backend pytest suite skipped (--skip-pytest)"
fi

# Llm egress proxy unit tests inside container / python3
if python3 -m unittest discover -s "${PROJECT_ROOT}/llm_egress_proxy" -p "test_*.py" >/dev/null 2>&1; then
    record_pass "llm_egress_proxy unit tests passed"
else
    record_fail "llm_egress_proxy unit tests failed"
fi

# ---------------------------------------------------------------------------
# 7. Frontend Vitest + TypeScript + Vite Build
# ---------------------------------------------------------------------------
if [ "${RUN_FRONTEND_BUILD}" -eq 1 ]; then
    if docker build --target builder -f "${PROJECT_ROOT}/frontend/Dockerfile" "${PROJECT_ROOT}/frontend" >/dev/null 2>&1; then
        record_pass "Frontend Vitest unit suite, TypeScript check, and Vite build passed"
    else
        record_fail "Frontend builder stage (Vitest / TypeScript / Vite build) failed"
    fi
else
    record_skip "Frontend builder check skipped (--skip-frontend-build)"
fi

# ---------------------------------------------------------------------------
# 8. Production TLS Template & Optional Live TLS Test
# ---------------------------------------------------------------------------
if python3 -m unittest scripts.tests.test_h4_ops.TestH41InstallProd scripts.tests.test_h4_ops.TestH42Upgrade >/dev/null 2>&1; then
    record_pass "H4.1 install-prod & H4.2 upgrade automation tests passed"
else
    record_fail "H4.1/H4.2 ops automation unit tests failed"
fi

if [ "${WITH_TLS_TEST}" -eq 1 ]; then
    if python3 -m unittest scripts.tests.test_h4_ops.TestH44ProductionTLS >/dev/null 2>&1; then
        record_pass "H4.4 live Nginx TLS container test (HTTPS/301 redirect/headers/404 blocks) passed"
    else
        record_fail "H4.4 live Nginx TLS container test failed"
    fi
else
    if grep -q "proxy_buffering off;" "${PROJECT_ROOT}/deploy/nginx/prod-tls.conf" \
        && grep -q "ssl_protocols TLSv1.2 TLSv1.3;" "${PROJECT_ROOT}/deploy/nginx/prod-tls.conf"; then
        record_skip "Live Nginx TLS container runtime test skipped (--with-tls-test not passed); static template directives verified separately"
    else
        record_fail "Production TLS Nginx template missing required directives"
    fi
fi

# ---------------------------------------------------------------------------
# 9. Backup Verification & Optional Isolated Restore Verification
# ---------------------------------------------------------------------------
TMP_BAK_DIR="$(mktemp -d /tmp/vk_validate_backup_XXXXXX)"
chmod 700 "${TMP_BAK_DIR}"
EXTRA_BAK_ARGS=()
if [ "${MONITORING}" -eq 1 ]; then
    EXTRA_BAK_ARGS+=(--monitoring)
fi
if [ -n "${PROJECT_NAME}" ]; then
    EXTRA_BAK_ARGS+=(--project-name "${PROJECT_NAME}")
fi
if bash "${SCRIPT_DIR}/backup.sh" --profile "${VK_RESOLVED_PROFILE}" "${EXTRA_BAK_ARGS[@]}" --env-file "${ENV_FILE}" --output-dir "${TMP_BAK_DIR}/bak" >/dev/null 2>&1 \
    && bash "${SCRIPT_DIR}/backup.sh" --verify-only "${TMP_BAK_DIR}/bak" >/dev/null 2>&1; then
    record_pass "Backup creation + SHA256SUMS + secret-exclusion verification passed (profile=${VK_RESOLVED_PROFILE})"
else
    record_fail "Backup creation or verification failed"
fi
rm -rf "${TMP_BAK_DIR}"

if [ "${WITH_RESTORE_TEST}" -eq 1 ]; then
    RESTORE_LOG_FILE="$(mktemp)"
    if python3 -m unittest scripts.tests.test_h4_ops.TestH43BackupAndRestore >"${RESTORE_LOG_FILE}" 2>&1; then
        record_pass "H4.3 full disposable PostgreSQL restore test passed"
    else
        tail -n 30 "${RESTORE_LOG_FILE}" >&2 || true
        record_fail "H4.3 disposable PostgreSQL restore test failed"
    fi
    rm -f "${RESTORE_LOG_FILE}"
else
    record_skip "Isolated disposable DB restore test skipped (pass --with-restore-test to run)"
fi

# ---------------------------------------------------------------------------
# 10. Log Hygiene & Hardware-Gated GPU Honesty Gate
# ---------------------------------------------------------------------------
LOGS_SAMPLE="$(vk_compose logs --tail=200 fastapi litellm litellm_sync llm_egress_proxy frontend 2>&1 || true)"
SECRET_LEAK=0
for secret_var in JWT_SECRET_KEY CSRF_SECRET_KEY API_KEY_HMAC_SECRET LITELLM_ADMIN_KEY LITELLM_GATEWAY_KEY LITELLM_TEST_KEY LITELLM_SALT_KEY POSTGRES_PASSWORD REDIS_PASSWORD; do
    sval="${!secret_var:-}"
    if [ -n "${sval}" ] && [ "${#sval}" -ge 8 ] && printf '%s' "${LOGS_SAMPLE}" | grep -Fq -- "${sval}"; then
        record_fail "Plaintext secret '${secret_var}' detected in container logs!"
        SECRET_LEAK=1
    fi
done
if [ "${SECRET_LEAK}" -eq 0 ]; then
    record_pass "Container log hygiene verified (zero secrets detected)"
fi

if [ "${PROFILE}" = "nvidia" ]; then
    if [ "${VK_STEP3B_HARDWARE_APPROVED:-false}" != "true" ] || ! command -v nvidia-smi >/dev/null 2>&1; then
        record_blocked "Track C NVIDIA GPU profile not runnable (VK_STEP3B_HARDWARE_APPROVED!=true or nvidia-smi missing)"
        record_fail "Requested nvidia profile validation blocked by missing approved GPU hardware"
    else
        record_pass "NVIDIA GPU hardware approval present"
    fi
else
    record_blocked "Track C NVIDIA GPU Qwen4 inference (hardware-gated; laptop/mock checks do not establish GPU production readiness)"
fi

printf '\n=== UNIFIED HOSTING VALIDATION SUMMARY (profile=%s) ===\n' "${VK_RESOLVED_PROFILE}"
printf 'PASS: %d | FAIL: %d | SKIP: %d | BLOCKED: %d\n' \
    "${PASS_COUNT}" "${FAIL_COUNT}" "${SKIP_COUNT}" "${BLOCKED_COUNT}"

if [ "${FAIL_COUNT}" -gt 0 ]; then
    exit 1
fi
exit 0
