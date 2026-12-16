#!/usr/bin/env bash
set -euo pipefail

# VK Campus AI (VK-AI-INFRASTRUCTURE) — H4.1 Production Installation & Preflight Script
#
# Performs Ubuntu 22.04/24.04 preflight, Docker/Compose v2 checks, CPU/RAM/disk/port checks,
# CSPRNG >=32-byte secret generation (preserving existing strong secrets unless explicitly confirmed),
# strict 0600 .env permission enforcement, TLS certificate/key verification, and Compose validation.
#
# Does NOT silently install system packages, does NOT download Qwen4 weights, and does NOT
# require local GPU availability when preparing staging/external profiles or --prepare-only.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

PROFILE="${VK_DEPLOY_PROFILE:-nvidia}"
MONITORING=0
ENV_FILE=".env"
TEMPLATE_FILE=".env.production.example"
TLS_CERT_PATH="${VK_TLS_CERT_PATH:-}"
TLS_KEY_PATH="${VK_TLS_KEY_PATH:-}"
GENERATE_SECRETS=0
OVERWRITE_SECRETS=0
CONFIRM_OVERWRITE_SECRETS=0
PREPARE_ONLY=0
SKIP_TLS_CHECK=0
SKIP_PORT_CHECK=0
DRY_RUN=0

MIN_CPU_CORES="${VK_MIN_CPU_CORES:-4}"
MIN_RAM_MB="${VK_MIN_RAM_MB:-8192}"
MIN_DISK_MB="${VK_MIN_DISK_MB:-20480}"
REQUIRED_PORTS="${VK_REQUIRED_PORTS:-80,443}"

usage() {
    cat <<'EOF'
Usage: ./scripts/install-prod.sh [options]

Options:
  --profile <name>              Deployment profile: nvidia (default), external, laptop, laptop-demo
  --monitoring                  Include docker-compose.monitoring.yml (--profile monitoring)
  --env-file <path>             Target env file path (default: .env)
  --template <path>             Env template when creating new env file (default: .env.production.example)
  --tls-cert <path>             Path to TLS fullchain certificate (PEM)
  --tls-key <path>              Path to TLS private key (PEM, mode 0600 or 0400)
  --generate-secrets            Generate missing/placeholder >=32-byte CSPRNG secrets into env file
  --overwrite-secrets           Allow replacing existing strong secrets (requires --confirm-overwrite-secrets)
  --confirm-overwrite-secrets   Explicit confirmation required with --overwrite-secrets
  --prepare-only                Prepare secrets, env, TLS, and Compose checks without requiring GPU hardware
  --skip-tls-check              Skip TLS file validation (strictly for non-TLS staging/laptop dry runs)
  --skip-port-check             Skip host port availability check
  --dry-run                     Validate preflight & config without modifying .env
  -h, --help                    Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --profile)
            [ "$#" -ge 2 ] || vk_die "--profile requires a value"
            PROFILE="$2"
            shift 2
            ;;
        --laptop)
            PROFILE="laptop"
            shift
            ;;
        --external)
            PROFILE="external"
            shift
            ;;
        --nvidia)
            PROFILE="nvidia"
            shift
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
        --template)
            [ "$#" -ge 2 ] || vk_die "--template requires a value"
            TEMPLATE_FILE="$2"
            shift 2
            ;;
        --tls-cert)
            [ "$#" -ge 2 ] || vk_die "--tls-cert requires a value"
            TLS_CERT_PATH="$2"
            shift 2
            ;;
        --tls-key)
            [ "$#" -ge 2 ] || vk_die "--tls-key requires a value"
            TLS_KEY_PATH="$2"
            shift 2
            ;;
        --generate-secrets)
            GENERATE_SECRETS=1
            shift
            ;;
        --overwrite-secrets)
            OVERWRITE_SECRETS=1
            shift
            ;;
        --confirm-overwrite-secrets)
            CONFIRM_OVERWRITE_SECRETS=1
            shift
            ;;
        --prepare-only)
            PREPARE_ONLY=1
            shift
            ;;
        --skip-tls-check)
            SKIP_TLS_CHECK=1
            shift
            ;;
        --skip-port-check)
            SKIP_PORT_CHECK=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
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

vk_log_info "Starting VK Campus AI H4.1 production installation preflight (profile=${PROFILE})..."

# ---------------------------------------------------------------------------
# 1. System Utilities Check (never silently install packages)
# ---------------------------------------------------------------------------
check_required_utilities() {
    local missing=()
    local cmd
    for cmd in bash docker python3 openssl sha256sum curl df nproc; do
        if ! command -v "${cmd}" >/dev/null 2>&1; then
            missing+=("${cmd}")
        fi
    done
    if [ "${#missing[@]}" -gt 0 ]; then
        vk_die "Missing required system utilities: ${missing[*]}. Install them explicitly using OS packages before continuing."
    fi
    vk_log_info "System utilities verified: bash, docker, python3, openssl, sha256sum, curl, df, nproc."
}

# ---------------------------------------------------------------------------
# 2. Ubuntu 22.04 / 24.04 OS Check
# ---------------------------------------------------------------------------
check_ubuntu_version() {
    local os_release="${VK_OS_RELEASE_FILE:-/etc/os-release}"
    if [ ! -f "${os_release}" ]; then
        vk_die "OS release metadata not found at ${os_release}. Supported OS: Ubuntu 22.04 or 24.04."
    fi
    local os_id="" version_id=""
    os_id="$(awk -F= '$1=="ID"{gsub(/"/,"",$2); print tolower($2)}' "${os_release}" | head -n1)"
    version_id="$(awk -F= '$1=="VERSION_ID"{gsub(/"/,"",$2); print $2}' "${os_release}" | head -n1)"
    if [ "${os_id}" != "ubuntu" ]; then
        vk_die "Unsupported Linux distribution '${os_id:-unknown}'. Only Ubuntu 22.04 and 24.04 are supported."
    fi
    case "${version_id}" in
        22.04|24.04)
            vk_log_info "Supported OS verified: Ubuntu ${version_id}."
            ;;
        *)
            vk_die "Unsupported Ubuntu version '${version_id:-unknown}'. Supported versions: 22.04, 24.04."
            ;;
    esac
}

# ---------------------------------------------------------------------------
# 3. Docker Engine & Docker Compose v2 Check
# ---------------------------------------------------------------------------
check_docker_and_compose() {
    if ! docker info >/dev/null 2>&1; then
        vk_die "Docker Engine is not reachable or daemon is not running. Verify Docker Engine service and user permissions."
    fi
    local compose_ver
    compose_ver="$(docker compose version --short 2>/dev/null || true)"
    if [ -z "${compose_ver}" ]; then
        vk_die "Docker Compose v2 plugin is unavailable ('docker compose version' failed)."
    fi
    local clean_ver major
    clean_ver="${compose_ver#v}"
    major="${clean_ver%%.*}"
    if [[ ! "${major}" =~ ^[0-9]+$ ]] || [ "${major}" -lt 2 ]; then
        vk_die "Docker Compose v2+ required, found '${compose_ver}'."
    fi
    vk_log_info "Docker Engine and Docker Compose v2 verified (${compose_ver})."
}

# ---------------------------------------------------------------------------
# 4. CPU, RAM, Disk Space & Host Port Preflight
# ---------------------------------------------------------------------------
check_host_resources() {
    local cpu_cores ram_kb ram_mb disk_mb meminfo_file
    cpu_cores="$(nproc)"
    if [ "${cpu_cores}" -lt "${MIN_CPU_CORES}" ]; then
        vk_die "Insufficient CPU cores: found ${cpu_cores}, minimum required is ${MIN_CPU_CORES}."
    fi

    meminfo_file="${VK_MEMINFO_FILE:-/proc/meminfo}"
    if [ ! -r "${meminfo_file}" ]; then
        vk_die "Cannot inspect host memory at ${meminfo_file}."
    fi
    ram_kb="$(awk '/^MemTotal:/ {print $2; exit}' "${meminfo_file}")"
    if [ -z "${ram_kb}" ]; then
        vk_die "Unable to parse MemTotal from ${meminfo_file}."
    fi
    ram_mb=$((ram_kb / 1024))
    if [ "${ram_mb}" -lt "${MIN_RAM_MB}" ]; then
        vk_die "Insufficient host RAM: found ${ram_mb} MiB, minimum required is ${MIN_RAM_MB} MiB."
    fi

    disk_mb="$(df -Pm "${PROJECT_ROOT}" | awk 'NR==2 {print $4}')"
    if [ -z "${disk_mb}" ] || [ "${disk_mb}" -lt "${MIN_DISK_MB}" ]; then
        vk_die "Insufficient free disk space at ${PROJECT_ROOT}: found ${disk_mb:-0} MiB, minimum required is ${MIN_DISK_MB} MiB."
    fi

    vk_log_info "Host resources verified: ${cpu_cores} CPUs, ${ram_mb} MiB RAM, ${disk_mb} MiB free disk."
}

check_required_ports() {
    if [ "${SKIP_PORT_CHECK}" -eq 1 ]; then
        vk_log_warn "Host port check skipped by --skip-port-check."
        return 0
    fi
    if [ -z "${REQUIRED_PORTS}" ]; then
        return 0
    fi
    python3 - "${REQUIRED_PORTS}" <<'PY'
import socket, sys

ports = [p.strip() for p in sys.argv[1].split(",") if p.strip()]
conflicts = []
for p_str in ports:
    port = int(p_str)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("0.0.0.0", port))
    except OSError as exc:
        # PermissionError (EACCES) on <1024 ports when run unprivileged != port-in-use unless already bound
        if exc.errno == 98:  # EADDRINUSE
            conflicts.append(f"{port} (already in use)")
        elif exc.errno == 13:
            # Non-root cannot test privileged port bind; fall back to connect probe
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.settimeout(0.5)
            try:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    conflicts.append(f"{port} (listening on 127.0.0.1)")
            finally:
                probe.close()
        else:
            conflicts.append(f"{port} ({exc})")
    finally:
        s.close()

if conflicts:
    sys.stderr.write("Required ports unavailable: " + ", ".join(conflicts) + "\n")
    sys.exit(1)
PY
    vk_log_info "Required host ports checked (${REQUIRED_PORTS})."
}

# ---------------------------------------------------------------------------
# 5. CSPRNG Secret Generation & .env Protection (0600, non-overwrite, gitignore)
# ---------------------------------------------------------------------------
prepare_env_and_secrets() {
    if [ "${OVERWRITE_SECRETS}" -eq 1 ] && [ "${CONFIRM_OVERWRITE_SECRETS}" -ne 1 ]; then
        vk_die "--overwrite-secrets requires explicit --confirm-overwrite-secrets confirmation."
    fi

    if [ ! -f "${ENV_FILE}" ]; then
        if [ ! -f "${TEMPLATE_FILE}" ]; then
            if [ -f ".env.example" ]; then
                TEMPLATE_FILE=".env.example"
            else
                vk_die "Neither ${ENV_FILE} nor template ${TEMPLATE_FILE} exists."
            fi
        fi
        if [ "${DRY_RUN}" -eq 1 ]; then
            vk_log_info "[dry-run] Would initialize ${ENV_FILE} from ${TEMPLATE_FILE}."
        else
            umask 077
            cp "${TEMPLATE_FILE}" "${ENV_FILE}"
            chmod 600 "${ENV_FILE}"
            vk_log_info "Initialized ${ENV_FILE} from ${TEMPLATE_FILE} with mode 0600."
        fi
    fi

    if [ "${GENERATE_SECRETS}" -eq 1 ]; then
        if [ "${DRY_RUN}" -eq 1 ]; then
            vk_log_info "[dry-run] Would check/generate >=32-byte CSPRNG secrets into ${ENV_FILE}."
        else
            python3 - "${ENV_FILE}" "${OVERWRITE_SECRETS}" "${PROFILE}" <<'PY'
import os
import secrets
import sys
from pathlib import Path

env_path = Path(sys.argv[1])
overwrite = sys.argv[2] == "1"
profile = sys.argv[3]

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

def is_weak(val: str) -> bool:
    v = val.strip()
    if not v:
        return True
    low = v.lower()
    if low in exact_placeholders or any(m in low for m in markers):
        return True
    if len(set(v)) < 6:
        return True
    return len(v.encode("utf-8")) < 32

def gen_secret(prefix: str = "") -> str:
    # 48 bytes OS CSPRNG (~384 bits entropy, URL/DSN safe characters)
    return prefix + secrets.token_urlsafe(48)

raw_lines = env_path.read_text(encoding="utf-8").splitlines()
kv = {}
for line in raw_lines:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    k = k.strip()
    v = v.strip()
    if len(v) >= 2 and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'")):
        v = v[1:-1]
    kv[k] = v

secret_specs = [
    ("POSTGRES_PASSWORD", ""),
    ("VK_DB_MIGRATION_PASSWORD", ""),
    ("VK_DB_APP_PASSWORD", ""),
    ("REDIS_PASSWORD", ""),
    ("LITELLM_DB_PASSWORD", ""),
    ("LITELLM_ADMIN_KEY", "sk-vk-admin-"),
    ("LITELLM_SALT_KEY", "sk-vk-salt-"),
    ("JWT_SECRET_KEY", ""),
    ("CSRF_SECRET_KEY", ""),
    ("API_KEY_HMAC_SECRET", ""),
    ("POSTGRES_EXPORTER_PASSWORD", ""),
    ("GRAFANA_ADMIN_PASSWORD", ""),
]
if profile == "nvidia":
    secret_specs.append(("VLLM_API_KEY", ""))

updates = {}
generated_count = 0
preserved_count = 0
for key, prefix in secret_specs:
    current = kv.get(key, "")
    if not is_weak(current) and not overwrite:
        updates[key] = current
        preserved_count += 1
    else:
        updates[key] = gen_secret(prefix)
        generated_count += 1

# Keep derived database/Redis DSNs synchronized with generated/preserved DB passwords
pg_db = kv.get("POSTGRES_DB", "vk_ai_db")
pg_test_db = kv.get("POSTGRES_TEST_DB", "vk_ai_test")
mig_user = kv.get("VK_DB_MIGRATION_USER", "vk_migrator")
app_user = kv.get("VK_DB_APP_USER", "vk_app_user")
ll_user = kv.get("LITELLM_DB_USER", "litellm_user")
ll_db = kv.get("LITELLM_DB_NAME", "litellm_db")

updates["DATABASE_URL"] = f"postgresql+psycopg://{app_user}:{updates['VK_DB_APP_PASSWORD']}@postgres:5432/{pg_db}"
updates["MIGRATION_DATABASE_URL"] = f"postgresql+psycopg://{mig_user}:{updates['VK_DB_MIGRATION_PASSWORD']}@postgres:5432/{pg_db}"
updates["TEST_DATABASE_URL"] = f"postgresql+psycopg://{mig_user}:{updates['VK_DB_MIGRATION_PASSWORD']}@postgres:5432/{pg_test_db}"
updates["REDIS_URL"] = f"redis://:{updates['REDIS_PASSWORD']}@redis:6379/0"
updates["LITELLM_DATABASE_URL"] = f"postgresql://{ll_user}:{updates['LITELLM_DB_PASSWORD']}@litellm_db:5432/{ll_db}"

seen = set()
out_lines = []
for line in raw_lines:
    stripped = line.strip()
    if stripped and not stripped.startswith("#") and "=" in line:
        k = line.split("=", 1)[0].strip()
        if k in updates:
            out_lines.append(f"{k}={updates[k]}")
            seen.add(k)
            continue
    out_lines.append(line)

for k, v in updates.items():
    if k not in seen:
        out_lines.append(f"{k}={v}")

tmp_path = env_path.with_name(env_path.name + ".tmp")
fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.write(fd, ("\n".join(out_lines) + "\n").encode("utf-8"))
finally:
    os.close(fd)
os.replace(tmp_path, env_path)
os.chmod(env_path, 0o600)
print(f"SECRETS_STATUS generated={generated_count} preserved={preserved_count}")
PY
        fi
    fi

    if [ -f "${ENV_FILE}" ] && [ "${DRY_RUN}" -eq 0 ]; then
        chmod 600 "${ENV_FILE}"
        local mode owner expected_uid
        mode="$(stat -c '%a' "${ENV_FILE}")"
        owner="$(stat -c '%u' "${ENV_FILE}")"
        expected_uid="$(id -u)"
        if [ "${mode}" != "600" ] && [ "${mode}" != "400" ]; then
            vk_die "${ENV_FILE} permissions must be 0600 or 0400 (got ${mode})."
        fi
        if [ "${owner}" != "${expected_uid}" ] && [ "${owner}" != "0" ]; then
            vk_die "${ENV_FILE} owner UID (${owner}) does not match current user (${expected_uid}) or root."
        fi
        if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
            local repo_top env_abs
            repo_top="$(git rev-parse --show-toplevel)"
            env_abs="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${ENV_FILE}")"
            case "${env_abs}" in
                "${repo_top}"/*)
                    if ! git check-ignore -q "${env_abs}" 2>/dev/null; then
                        vk_die "${ENV_FILE} is NOT ignored by Git (.gitignore). Refuse to leave secrets trackable!"
                    fi
                    ;;
            esac
        fi
        vk_log_info "Verified ${ENV_FILE} permissions (${mode}), ownership (uid=${owner}), and Git ignore status."
    fi
}

# ---------------------------------------------------------------------------
# 6. Environment & Secret Strength Validation
# ---------------------------------------------------------------------------
validate_env_configuration() {
    if [ ! -f "${ENV_FILE}" ]; then
        vk_die "Cannot validate configuration: ${ENV_FILE} does not exist."
    fi
    vk_load_env_file "${ENV_FILE}"

    local required_vars=(
        POSTGRES_DB
        POSTGRES_USER
        POSTGRES_PASSWORD
        VK_DB_MIGRATION_USER
        VK_DB_MIGRATION_PASSWORD
        VK_DB_APP_USER
        VK_DB_APP_PASSWORD
        DATABASE_URL
        MIGRATION_DATABASE_URL
        REDIS_PASSWORD
        REDIS_URL
        LITELLM_DB_NAME
        LITELLM_DB_USER
        LITELLM_DB_PASSWORD
        LITELLM_DATABASE_URL
        LITELLM_ADMIN_KEY
        LITELLM_SALT_KEY
        JWT_SECRET_KEY
        CSRF_SECRET_KEY
        API_KEY_HMAC_SECRET
        ALLOWED_GATEWAY_MODELS
    )
    local var
    for var in "${required_vars[@]}"; do
        if [ -z "${!var:-}" ]; then
            vk_die "Required environment variable '${var}' is empty or missing in ${ENV_FILE}."
        fi
    done

    local secret_vars=(
        POSTGRES_PASSWORD
        VK_DB_MIGRATION_PASSWORD
        VK_DB_APP_PASSWORD
        REDIS_PASSWORD
        LITELLM_DB_PASSWORD
        LITELLM_ADMIN_KEY
        LITELLM_SALT_KEY
        JWT_SECRET_KEY
        CSRF_SECRET_KEY
        API_KEY_HMAC_SECRET
    )
    for var in "${secret_vars[@]}"; do
        if ! vk_check_secret_strength "${!var}" 32; then
            vk_die "Secret '${var}' is weak, shorter than 32 bytes, or contains placeholder markers."
        fi
    done

    if [ "${MONITORING}" -eq 1 ]; then
        local mon_var
        for mon_var in POSTGRES_EXPORTER_PASSWORD GRAFANA_ADMIN_PASSWORD; do
            if [ -z "${!mon_var:-}" ] || ! vk_check_secret_strength "${!mon_var}" 16; then
                vk_die "Monitoring secret '${mon_var}' is missing or weaker than 16 bytes."
            fi
        done
    fi

    # Production-specific hardening checks
    local app_env_lower
    app_env_lower="$(printf '%s' "${APP_ENV:-development}" | tr '[:upper:]' '[:lower:]')"
    if [ "${app_env_lower}" = "production" ] || [ "${app_env_lower}" = "prod" ]; then
        if [ "${AUTH_COOKIE_SECURE:-false}" != "true" ]; then
            vk_die "AUTH_COOKIE_SECURE must be true when APP_ENV=${APP_ENV}."
        fi
        if [ "${ENABLE_DEV_GATEWAY_ROUTE:-false}" = "true" ]; then
            vk_die "ENABLE_DEV_GATEWAY_ROUTE must be false in production."
        fi
        case ",${ALLOWED_GATEWAY_MODELS:-}," in
            *,vk-demo-qwen35,*)
                vk_die "ALLOWED_GATEWAY_MODELS must NOT include laptop demo alias vk-demo-qwen35 in production."
                ;;
        esac
        if [[ "${FRONTEND_ORIGINS:-}" != https://* ]]; then
            vk_die "FRONTEND_ORIGINS must use https:// in production (got '${FRONTEND_ORIGINS:-}')."
        fi
    fi

    if [ "${PROFILE}" = "nvidia" ]; then
        if [ -z "${VLLM_API_KEY:-}" ] || ! vk_check_secret_strength "${VLLM_API_KEY}" 32; then
            vk_die "VLLM_API_KEY (>=32 bytes) is required for nvidia profile."
        fi
        if [ "${PREPARE_ONLY}" -ne 1 ]; then
            if [ "${VK_STEP3B_HARDWARE_APPROVED:-false}" != "true" ]; then
                vk_die "TRACK 3B BLOCKED: VK_STEP3B_HARDWARE_APPROVED is not 'true'. Use --prepare-only for pre-GPU preparation or --profile external/laptop."
            fi
            if ! command -v nvidia-smi >/dev/null 2>&1 || ! command -v nvidia-ctk >/dev/null 2>&1; then
                vk_die "NVIDIA driver (nvidia-smi) or NVIDIA Container Toolkit (nvidia-ctk) missing on host."
            fi
        else
            vk_log_warn "nvidia profile running in --prepare-only mode (GPU hardware & Qwen4 weights not required yet)."
        fi
    fi

    vk_log_info "Environment and >=32-byte secret strength checks passed (no secrets printed)."
}

# ---------------------------------------------------------------------------
# 7. TLS Certificate & Private Key Verification
# ---------------------------------------------------------------------------
validate_tls_configuration() {
    if [ "${SKIP_TLS_CHECK}" -eq 1 ]; then
        vk_log_warn "TLS certificate verification skipped by --skip-tls-check."
        return 0
    fi

    local cert_path="${TLS_CERT_PATH:-${VK_TLS_CERT_PATH:-}}"
    local key_path="${TLS_KEY_PATH:-${VK_TLS_KEY_PATH:-}}"
    if [ -z "${cert_path}" ] || [ -z "${key_path}" ]; then
        vk_die "TLS paths missing. Provide --tls-cert and --tls-key or set VK_TLS_CERT_PATH and VK_TLS_KEY_PATH in ${ENV_FILE}."
    fi
    if [ ! -f "${cert_path}" ] || [ ! -s "${cert_path}" ]; then
        vk_die "TLS certificate not found or empty: ${cert_path}"
    fi
    if [ ! -f "${key_path}" ] || [ ! -s "${key_path}" ]; then
        vk_die "TLS private key not found or empty: ${key_path}"
    fi

    local key_mode
    key_mode="$(stat -c '%a' "${key_path}")"
    if [ "${key_mode}" != "600" ] && [ "${key_mode}" != "400" ]; then
        vk_die "TLS private key '${key_path}' has unsafe permissions (${key_mode}); expected 0600 or 0400."
    fi

    if ! openssl x509 -in "${cert_path}" -noout >/dev/null 2>&1; then
        vk_die "TLS certificate '${cert_path}' is not a valid PEM X.509 certificate."
    fi
    if ! openssl x509 -in "${cert_path}" -checkend 86400 -noout >/dev/null 2>&1; then
        vk_die "TLS certificate '${cert_path}' is expired or expires within 24 hours."
    fi

    local cert_pub key_pub
    cert_pub="$(openssl x509 -in "${cert_path}" -pubkey -noout 2>/dev/null | openssl sha256 2>/dev/null || true)"
    key_pub="$(openssl pkey -in "${key_path}" -pubout 2>/dev/null | openssl sha256 2>/dev/null || true)"
    if [ -z "${cert_pub}" ] || [ -z "${key_pub}" ] || [ "${cert_pub}" != "${key_pub}" ]; then
        vk_die "TLS certificate public key does not match private key (${key_path})."
    fi

    vk_log_info "TLS certificate and private key verified (${cert_path}, key mode ${key_mode})."
}

# ---------------------------------------------------------------------------
# 8. Docker Compose & Nginx Config Validation
# ---------------------------------------------------------------------------
validate_compose_configuration() {
    vk_build_compose_args "${PROFILE}" "${MONITORING}" "${COMPOSE_PROJECT_NAME:-}"
    vk_compose --env-file "${ENV_FILE}" config >/dev/null
    vk_log_info "Docker Compose configuration validated cleanly (profile=${VK_RESOLVED_PROFILE}, monitoring=${VK_MONITORING_ENABLED})."
}

check_required_utilities
check_ubuntu_version
check_docker_and_compose
check_host_resources
check_required_ports
prepare_env_and_secrets
validate_env_configuration
validate_tls_configuration
validate_compose_configuration

vk_log_info "H4.1 production installation preparation completed cleanly (zero model weights downloaded)."
