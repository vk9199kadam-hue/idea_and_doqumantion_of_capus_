#!/usr/bin/env bash
# Shared operational helpers for VK Campus AI (VK-AI-INFRASTRUCTURE).
# Provides strict logging, safe .env loading, profile/compose resolution,
# secret-strength checks, and SHA-256 verification without printing secrets.

if [ -n "${_VK_COMMON_SH_LOADED:-}" ]; then
    return 0
fi
_VK_COMMON_SH_LOADED=1

vk_ts_utc() {
    date -u +"%Y-%m-%dT%H:%M:%SZ"
}

vk_log_info() {
    printf '[%s] [INFO] %s\n' "$(vk_ts_utc)" "$*"
}

vk_log_warn() {
    printf '[%s] [WARN] %s\n' "$(vk_ts_utc)" "$*" >&2
}

vk_log_error() {
    printf '[%s] [ERROR] %s\n' "$(vk_ts_utc)" "$*" >&2
}

vk_die() {
    vk_log_error "$*"
    exit 1
}

# Safely load KEY=VALUE pairs from an env file without executing shell syntax.
vk_load_env_file() {
    local env_file="${1:-.env}"
    if [ ! -f "${env_file}" ]; then
        vk_die "Environment file not found: ${env_file}"
    fi
    local line key val
    while IFS= read -r line || [ -n "${line}" ]; do
        line="${line%$'\r'}"
        case "${line}" in
            ''|\#*) continue ;;
        esac
        if [[ "${line}" != *=* ]]; then
            continue
        fi
        key="${line%%=*}"
        key="${key//[[:space:]]/}"
        if [[ ! "${key}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            vk_die "Invalid environment variable name '${key}' in ${env_file}"
        fi
        val="${line#*=}"
        if [[ "${val}" == \"*\" && "${val}" == *\" && ${#val} -ge 2 ]]; then
            val="${val:1:${#val}-2}"
        elif [[ "${val}" == \'*\' && "${val}" == *\' && ${#val} -ge 2 ]]; then
            val="${val:1:${#val}-2}"
        fi
        export "${key}=${val}"
    done < "${env_file}"
}

# Check whether a secret is empty, shorter than min_bytes, low variety, or placeholder.
# Returns 0 if valid/strong, 1 if missing/weak/placeholder. Never logs the value.
vk_check_secret_strength() {
    local secret_val="$1"
    local min_bytes="${2:-32}"
    python3 - "${secret_val}" "${min_bytes}" <<'PY'
import sys

val = sys.argv[1].strip()
min_bytes = int(sys.argv[2])

exact_placeholders = {
    "secret", "changeme", "placeholder", "default", "dev",
    "development", "none", "null", "empty",
}
markers = (
    "change_me", "change-me", "changeme", "placeholder",
    "replace_with", "replace-with", "never_use", "dev_secret",
    "dev-secret", "your_secret", "your-secret", "dummy",
    "insecure", "example",
)

if not val:
    sys.exit(1)
lowered = val.lower()
if lowered in exact_placeholders or any(m in lowered for m in markers):
    sys.exit(1)
if len(set(val)) < 6:
    sys.exit(1)
if len(val.encode("utf-8")) < min_bytes:
    sys.exit(1)
sys.exit(0)
PY
}

# Resolve Docker Compose file/profile flags into global arrays & metadata:
#   VK_COMPOSE_ARGS (array)
#   VK_RESOLVED_PROFILE (laptop|laptop-demo|nvidia|external)
#   VK_MONITORING_ENABLED (0|1)
#   VK_PROJECT_NAME (optional override)
#
# Inputs:
#   $1 = profile (laptop|laptop-demo|nvidia|external)
#   $2 = monitoring_flag (0|1)
#   $3 = project_name (optional)
#   $4 = extra_tls_compose (optional path)
vk_build_compose_args() {
    local requested_profile="${1:-laptop}"
    local monitoring_enabled="${2:-0}"
    local project_name="${3:-${COMPOSE_PROJECT_NAME:-}}"
    local extra_compose="${4:-}"

    # Check mutual exclusion against COMPOSE_PROFILES if set
    if [ -n "${COMPOSE_PROFILES:-}" ]; then
        local has_laptop=0
        local has_nvidia=0
        local prof
        IFS=',' read -r -a _env_profs <<< "${COMPOSE_PROFILES}"
        for prof in "${_env_profs[@]}"; do
            prof="${prof//[[:space:]]/}"
            case "${prof}" in
                ""|monitoring) ;;
                laptop|laptop-demo) has_laptop=1 ;;
                nvidia) has_nvidia=1 ;;
                external) ;;
                *) vk_die "Unsupported profile '${prof}' in COMPOSE_PROFILES." ;;
            esac
        done
        if [ "${has_laptop}" -eq 1 ] && [ "${has_nvidia}" -eq 1 ]; then
            vk_die "COMPOSE_PROFILES='${COMPOSE_PROFILES}' combines incompatible laptop and nvidia profiles."
        fi
        if [ "${requested_profile}" = "nvidia" ] && [ "${has_laptop}" -eq 1 ]; then
            vk_die "Incompatible COMPOSE_PROFILES='${COMPOSE_PROFILES}' for nvidia profile."
        fi
        if [[ "${requested_profile}" == "laptop" || "${requested_profile}" == "laptop-demo" ]] && [ "${has_nvidia}" -eq 1 ]; then
            vk_die "Incompatible COMPOSE_PROFILES='${COMPOSE_PROFILES}' for ${requested_profile} profile."
        fi
    fi

    VK_COMPOSE_ARGS=()
    if [ -n "${project_name}" ]; then
        VK_COMPOSE_ARGS+=(-p "${project_name}")
    fi

    case "${requested_profile}" in
        laptop)
            VK_COMPOSE_ARGS+=(-f docker-compose.yml --profile laptop)
            VK_RESOLVED_PROFILE="laptop"
            ;;
        laptop-demo)
            VK_COMPOSE_ARGS+=(-f docker-compose.yml -f docker-compose.laptop-demo.yml --profile laptop --profile laptop-demo)
            VK_RESOLVED_PROFILE="laptop-demo"
            ;;
        nvidia)
            VK_COMPOSE_ARGS+=(-f docker-compose.yml -f docker-compose.nvidia.yml --profile nvidia)
            VK_RESOLVED_PROFILE="nvidia"
            ;;
        external)
            # External vLLM uses the base gateway & DB stack without requiring local GPU/vLLM containers
            VK_COMPOSE_ARGS+=(-f docker-compose.yml --profile laptop)
            VK_RESOLVED_PROFILE="external"
            ;;
        *)
            vk_die "Unsupported deployment profile '${requested_profile}'. Valid: laptop, laptop-demo, nvidia, external."
            ;;
    esac

    if [ "${monitoring_enabled}" -eq 1 ]; then
        VK_COMPOSE_ARGS+=(-f docker-compose.monitoring.yml --profile monitoring)
    fi

    if [ -n "${extra_compose}" ]; then
        VK_COMPOSE_ARGS+=(-f "${extra_compose}")
    fi

    VK_MONITORING_ENABLED="${monitoring_enabled}"
    VK_PROJECT_NAME="${project_name:-$(basename "$(pwd)" | tr '[:upper:]' '[:lower:]')}"
}

# Run a command via docker compose using the resolved VK_COMPOSE_ARGS array.
vk_compose() {
    docker compose "${VK_COMPOSE_ARGS[@]}" "$@"
}

# Verify SHA256SUMS manifest inside a directory.
vk_verify_checksums() {
    local target_dir="$1"
    if [ ! -f "${target_dir}/SHA256SUMS" ]; then
        vk_log_error "Checksum manifest missing: ${target_dir}/SHA256SUMS"
        return 1
    fi
    (cd "${target_dir}" && sha256sum -c SHA256SUMS >/dev/null)
}
