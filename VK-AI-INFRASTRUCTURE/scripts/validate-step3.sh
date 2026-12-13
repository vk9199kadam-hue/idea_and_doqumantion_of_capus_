#!/usr/bin/env bash
set -euo pipefail

# Complete Step 3 (Track 3A Laptop Dual-Backend) Validation:
#  1. Compose configs (laptop, laptop+laptop-demo, nvidia) & mutual-exclusion guards
#  2. Network segmentation (control_net, gateway_net, litellm_db_net, inference_net) & zero host ports
#  3. Production config validation (config.nvidia.yaml & docker-compose.nvidia.yml)
#  4. Persistent FastAPI env isolation (no LITELLM_ADMIN_KEY / LITELLM_TEST_KEY) + prod key demo block
#  5. Ollama service health, exact qwen3.5:2b readiness, missing-model non-pull check
#  6. Step 1 & Step 2 full regression suites
#  7. Track 3A live dual-backend pytest (simultaneous mock + Ollama, reasoning tokens, zero fallback)
#  8. Live stopped-Ollama 503 unavailability & zero-mock-fallback test
#  9. Zero leaked keys or prompts in container logs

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
: "${LITELLM_GATEWAY_KEY:?LITELLM_GATEWAY_KEY is required in .env}"
: "${LITELLM_TEST_KEY:?LITELLM_TEST_KEY is required in .env}"
: "${LITELLM_ADMIN_KEY:?LITELLM_ADMIN_KEY is required in .env}"

COMPOSE_DEMO=(docker compose -f docker-compose.yml -f docker-compose.laptop-demo.yml --profile laptop --profile laptop-demo)

echo "[1/9] Verifying Compose configs and profile mutual-exclusion rejection..."
docker compose -f docker-compose.yml --profile laptop config >/dev/null
"${COMPOSE_DEMO[@]}" config >/dev/null
VLLM_API_KEY=dummy-check-only docker compose -f docker-compose.yml -f docker-compose.nvidia.yml --profile nvidia config >/dev/null

expect_fail() {
    local desc="$1"
    shift
    if "$@" >/dev/null 2>&1; then
        echo "ERROR: Expected rejection for '${desc}', but command succeeded!" >&2
        exit 1
    fi
}

expect_fail "start-laptop.sh --nvidia" ./scripts/start-laptop.sh --nvidia
expect_fail "COMPOSE_PROFILES=laptop,nvidia start-laptop.sh" env COMPOSE_PROFILES="laptop,nvidia" ./scripts/start-laptop.sh
expect_fail "COMPOSE_PROFILES=laptop,laptop-demo,nvidia start-laptop.sh" env COMPOSE_PROFILES="laptop,laptop-demo,nvidia" ./scripts/start-laptop.sh
expect_fail "start-nvidia.sh --laptop" ./scripts/start-nvidia.sh --laptop
expect_fail "start-nvidia.sh --with-demo" ./scripts/start-nvidia.sh --with-demo
expect_fail "COMPOSE_PROFILES=laptop-demo,nvidia start-nvidia.sh" env COMPOSE_PROFILES="laptop-demo,nvidia" ./scripts/start-nvidia.sh
expect_fail "start-nvidia.sh without hardware approval" ./scripts/start-nvidia.sh
echo "All 7 conflicting profile/gate invocations properly rejected."

echo "[2/9] Verifying network isolation & zero unintended host ports..."
for net in control_net gateway_net litellm_db_net; do
    internal_flag="$(docker network inspect "vk-ai-infrastructure_${net}" --format '{{.Internal}}')"
    if [ "${internal_flag}" != "true" ]; then
        echo "ERROR: Network ${net} must have Internal=true (got ${internal_flag})." >&2
        exit 1
    fi
done

check_no_host_port() {
    local svc="$1"
    local cport="$2"
    local cid
    cid="$("${COMPOSE_DEMO[@]}" ps -q "${svc}")"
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
    cp="$("${COMPOSE_DEMO[@]}" port "${svc}" "${cport}" 2>/dev/null || true)"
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
check_no_host_port ollama 11434

FASTAPI_CID="$("${COMPOSE_DEMO[@]}" ps -q fastapi)"
FASTAPI_NETS="$(docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "${FASTAPI_CID}")"
for forbidden_net in vk-ai-infrastructure_litellm_db_net vk-ai-infrastructure_inference_net; do
    if printf "%s" "${FASTAPI_NETS}" | grep -Fq "${forbidden_net}"; then
        echo "ERROR: FastAPI must never join ${forbidden_net} (got: ${FASTAPI_NETS})" >&2
        exit 1
    fi
done

OLLAMA_CID="$("${COMPOSE_DEMO[@]}" ps -q ollama)"
OLLAMA_NETS="$(docker inspect --format '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}' "${OLLAMA_CID}")"
if [ "${OLLAMA_NETS}" != "vk-ai-infrastructure_gateway_net " ] && [ "${OLLAMA_NETS}" != "vk-ai-infrastructure_gateway_net" ]; then
    echo "ERROR: Ollama must ONLY join gateway_net (got: ${OLLAMA_NETS})" >&2
    exit 1
fi
echo "Network and port isolation verified for all Step 1 + Step 2 + Track 3A containers."

echo "[3/9] Verifying NVIDIA production configuration security policies..."
RESOLVED_NVIDIA="$(VLLM_API_KEY=dummy-check-only docker compose -f docker-compose.yml -f docker-compose.nvidia.yml --profile nvidia config)"
"${COMPOSE_DEMO[@]}" exec -T \
    -e "NVIDIA_CFG=$(cat litellm/config/config.nvidia.yaml)" \
    -e "NVIDIA_RESOLVED=${RESOLVED_NVIDIA}" \
    litellm python3 - <<'PY'
import os, yaml

with open("/app/config.yaml", "r", encoding="utf-8") as f:
    dev_cfg = yaml.safe_load(f)
assert dev_cfg["litellm_settings"]["num_retries"] == 0
assert dev_cfg["litellm_settings"]["fallbacks"] == []

prod_cfg = yaml.safe_load(os.environ["NVIDIA_CFG"])
names = [m["model_name"] for m in prod_cfg["model_list"]]
assert names == ["vk-campus-default", "vk-campus-fast", "vk-campus-reasoning"], names
assert "vk-demo-qwen35" not in names
assert not any(n.startswith("vk-test-") for n in names)
efforts = {m["model_name"]: m["litellm_params"].get("reasoning_effort") for m in prod_cfg["model_list"]}
assert efforts["vk-campus-fast"] == "low"
assert efforts["vk-campus-reasoning"] == "high"
assert prod_cfg["litellm_settings"]["num_retries"] == 0
assert prod_cfg["litellm_settings"]["fallbacks"] == []

nv = yaml.safe_load(os.environ["NVIDIA_RESOLVED"])
assert nv["networks"]["inference_net"]["internal"] is True
assert nv["networks"]["gateway_net"]["internal"] is True
assert nv["networks"]["litellm_db_net"]["internal"] is True
assert nv["networks"]["control_net"]["internal"] is True
assert "vk-demo-qwen35" not in nv["services"]["fastapi"]["environment"]["ALLOWED_GATEWAY_MODELS"]
assert set(nv["services"]["vllm"]["networks"].keys()) == {"inference_net"}
assert "ports" not in nv["services"]["vllm"]
assert "inference_net" in nv["services"]["litellm"]["networks"]
print("Production nvidia config checks passed cleanly.")
PY

echo "[4/9] Verifying FastAPI runtime env isolation & prod virtual-key rejection of vk-demo-qwen35..."
if "${COMPOSE_DEMO[@]}" exec -T fastapi env | grep -Eq '^(LITELLM_ADMIN_KEY|LITELLM_TEST_KEY)='; then
    echo "ERROR: Persistent FastAPI runtime must never hold LITELLM_ADMIN_KEY or LITELLM_TEST_KEY!" >&2
    exit 1
fi

"${COMPOSE_DEMO[@]}" exec -T \
    -e "ADMIN_KEY=${LITELLM_ADMIN_KEY}" \
    litellm python3 - <<'PY'
import json, os, urllib.error, urllib.request

admin_hdr = {
    "Authorization": f"Bearer {os.environ['ADMIN_KEY']}",
    "Content-Type": "application/json",
}
gen_req = urllib.request.Request(
    "http://127.0.0.1:4000/key/generate",
    data=json.dumps({
        "key_alias": "vk-step3a-prod-probe-tmp",
        "models": ["vk-campus-default", "vk-campus-fast", "vk-campus-reasoning"],
    }).encode("utf-8"),
    headers=admin_hdr,
    method="POST",
)
with urllib.request.urlopen(gen_req, timeout=10) as r:
    prod_key = json.loads(r.read().decode())["key"]

try:
    ok_req = urllib.request.Request(
        "http://127.0.0.1:4000/v1/chat/completions",
        data=json.dumps({
            "model": "vk-campus-default",
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8"),
        headers={"Authorization": f"Bearer {prod_key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(ok_req, timeout=10) as r:
        assert r.status == 200

    deny_req = urllib.request.Request(
        "http://127.0.0.1:4000/v1/chat/completions",
        data=json.dumps({
            "model": "vk-demo-qwen35",
            "messages": [{"role": "user", "content": "hi"}],
        }).encode("utf-8"),
        headers={"Authorization": f"Bearer {prod_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(deny_req, timeout=10)
        raise AssertionError("Expected HTTP 403 when prod key calls vk-demo-qwen35!")
    except urllib.error.HTTPError as e:
        assert e.code == 403, f"Expected 403, got {e.code}"
finally:
    del_req = urllib.request.Request(
        "http://127.0.0.1:4000/key/delete",
        data=json.dumps({"keys": [prod_key]}).encode("utf-8"),
        headers=admin_hdr,
        method="POST",
    )
    urllib.request.urlopen(del_req, timeout=10).read()
print("Prod virtual-key demo-alias rejection (HTTP 403) passed cleanly.")
PY

echo "[5/9] Verifying Ollama service health & pinned qwen3.5:2b readiness..."
"${COMPOSE_DEMO[@]}" exec -T ollama ollama list | grep -q "qwen3.5:2b"
"${COMPOSE_DEMO[@]}" exec -T ollama ollama show qwen3.5:2b >/dev/null
echo "Ollama model qwen3.5:2b verified inside vk_ollama_data."

echo "[6/9] Running Step 1 & Step 2 full regression suites..."
./scripts/validate-step1.sh
./scripts/validate-step2.sh

echo "[7/9] Running Track 3A live dual-backend & reasoning/token tests..."
"${COMPOSE_DEMO[@]}" exec -T \
    -e "TEST_DATABASE_URL=${TEST_DATABASE_URL}" \
    -e "LITELLM_TEST_KEY=${LITELLM_TEST_KEY}" \
    -e "OLLAMA_BASE_URL=http://ollama:11434" \
    -e "OLLAMA_DEMO_MODEL=qwen3.5:2b" \
    fastapi python -m pytest -v tests_track3a_live -m "not stopped_ollama"

echo "[8/9] Verifying stopped-Ollama returns 503 with zero fallback to mock_llm..."
"${COMPOSE_DEMO[@]}" stop ollama >/dev/null
cleanup_ollama() {
    "${COMPOSE_DEMO[@]}" up -d --wait ollama >/dev/null
}
trap cleanup_ollama EXIT
"${COMPOSE_DEMO[@]}" exec -T \
    -e "TEST_DATABASE_URL=${TEST_DATABASE_URL}" \
    -e "LITELLM_TEST_KEY=${LITELLM_TEST_KEY}" \
    -e "MOCK_LLM_BASE_URL=http://mock_llm:8001" \
    fastapi python -m pytest -v tests_track3a_live -m "stopped_ollama"
cleanup_ollama
trap - EXIT
echo "Stopped-Ollama 503 + zero-fallback verified and Ollama restored healthy."

echo "[9/9] Checking container logs for leaked keys or prompts..."
LOGS="$("${COMPOSE_DEMO[@]}" logs --no-color)"
for secret in "${LITELLM_ADMIN_KEY}" "${LITELLM_GATEWAY_KEY}" "${LITELLM_TEST_KEY}" "SECRET_PROMPT_DO_NOT_LOG_12345" "SECRET_PROMPT_DO_NOT_LOG_TRACK3A"; do
    if printf "%s" "${LOGS}" | grep -Fq "${secret}"; then
        echo "ERROR: Sensitive secret/prompt leaked into container logs!" >&2
        exit 1
    fi
done
echo "Log hygiene verified: zero keys or prompts leaked."
echo "Step 3 Track 3A validation PASSED completely."
