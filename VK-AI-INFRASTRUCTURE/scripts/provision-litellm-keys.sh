#!/usr/bin/env bash
set -euo pipefail

# Provision restricted LiteLLM virtual keys over internal gateway_net via docker compose exec.
# Reads LITELLM_ADMIN_KEY from .env without echoing keys to stdout/logs and updates
# LITELLM_GATEWAY_KEY and LITELLM_TEST_KEY in .env.
#
# Modes:
#   ./scripts/provision-litellm-keys.sh            (laptop default: 3 campus + vk-demo-qwen35)
#   ./scripts/provision-litellm-keys.sh --prod     (production allowlist: 3 campus aliases only)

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

: "${LITELLM_ADMIN_KEY:?LITELLM_ADMIN_KEY is required in .env}"

MODE="laptop"
for arg in "$@"; do
    case "$arg" in
        --prod|--nvidia) MODE="prod" ;;
        --laptop) MODE="laptop" ;;
        *)
            echo "ERROR: Unknown option '${arg}'. Use --laptop or --prod." >&2
            exit 1
            ;;
    esac
done

echo "Waiting for litellm container health..."
if [ "${MODE}" = "prod" ]; then
    COMPOSE_ARGS=(-f docker-compose.yml -f docker-compose.nvidia.yml --profile nvidia)
else
    COMPOSE_ARGS=(-f docker-compose.yml -f docker-compose.laptop-demo.yml --profile laptop)
fi
docker compose "${COMPOSE_ARGS[@]}" up -d --wait litellm_db litellm >/dev/null

provision_key() {
    local key_alias="$1"
    local models_json="$2"
    docker compose "${COMPOSE_ARGS[@]}" exec -T \
        -e "ADMIN_KEY=${LITELLM_ADMIN_KEY}" \
        -e "KEY_ALIAS=${key_alias}" \
        -e "MODELS_JSON=${models_json}" \
        litellm python3 -c '
import json, os, urllib.error, urllib.request

headers = {
    "Authorization": "Bearer " + os.environ["ADMIN_KEY"],
    "Content-Type": "application/json",
}
del_req = urllib.request.Request(
    "http://127.0.0.1:4000/key/delete",
    data=json.dumps({"key_aliases": [os.environ["KEY_ALIAS"]]}).encode("utf-8"),
    headers=headers,
    method="POST",
)
try:
    urllib.request.urlopen(del_req, timeout=10).read()
except urllib.error.HTTPError:
    pass

req = urllib.request.Request(
    "http://127.0.0.1:4000/key/generate",
    data=json.dumps({
        "key_alias": os.environ["KEY_ALIAS"],
        "models": json.loads(os.environ["MODELS_JSON"]),
    }).encode("utf-8"),
    headers=headers,
    method="POST",
)
with urllib.request.urlopen(req, timeout=10) as resp:
    data = json.loads(resp.read().decode("utf-8"))
print(data["key"])
'
}

if [ "${MODE}" = "prod" ]; then
    GATEWAY_MODELS='["vk-campus-default","vk-campus-fast","vk-campus-reasoning"]'
else
    GATEWAY_MODELS='["vk-campus-default","vk-campus-fast","vk-campus-reasoning","vk-demo-qwen35"]'
fi

GATEWAY_KEY="$(provision_key "vk-fastapi-gateway" "${GATEWAY_MODELS}")"
TEST_KEY="$(provision_key "vk-pytest-integration" '["vk-test-success","vk-test-timeout","vk-test-unavailable","vk-test-conn-refused","vk-test-malformed"]')"

if [ -z "${GATEWAY_KEY}" ] || [ -z "${TEST_KEY}" ]; then
    echo "ERROR: Failed to provision one or more LiteLLM virtual keys." >&2
    exit 1
fi

# Update .env atomically without printing key values
python3 - <<'PY' "${GATEWAY_KEY}" "${TEST_KEY}"
import sys
from pathlib import Path

gw_key, test_key = sys.argv[1], sys.argv[2]
env_path = Path(".env")
lines = env_path.read_text(encoding="utf-8").splitlines()
out = []
saw_gw = False
saw_test = False
for line in lines:
    if line.startswith("LITELLM_GATEWAY_KEY="):
        out.append(f"LITELLM_GATEWAY_KEY={gw_key}")
        saw_gw = True
    elif line.startswith("LITELLM_TEST_KEY="):
        out.append(f"LITELLM_TEST_KEY={test_key}")
        saw_test = True
    else:
        out.append(line)
if not saw_gw:
    out.append(f"LITELLM_GATEWAY_KEY={gw_key}")
if not saw_test:
    out.append(f"LITELLM_TEST_KEY={test_key}")
env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
PY

echo "Provisioned restricted LiteLLM virtual keys into .env (values redacted)."
