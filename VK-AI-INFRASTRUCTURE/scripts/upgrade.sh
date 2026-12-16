#!/usr/bin/env bash
set -euo pipefail

# VK Campus AI (VK-AI-INFRASTRUCTURE) — H4.2 Safe Upgrade Script
#
# Sequence:
#   1. Verify environment & Docker Compose configuration
#   2. Verify target image references use pinned immutable @sha256 digests & approved registries
#   3. Create pre-upgrade backup and verify SHA-256 checksums before mutating state
#   4. Ensure data services healthy, record pre-upgrade Alembic revision, run alembic upgrade head
#   5. Roll services in controlled dependency order
#   6. Wait for FastAPI /health/ready
#   7. Execute post-upgrade smoke checks (live/ready/nginx/alembic/v1 auth gate)
#   8. Stop safely on failure without deleting persistent volumes or auto-downgrading migrations

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
# shellcheck source=scripts/lib/common.sh
source "${SCRIPT_DIR}/lib/common.sh"

CALLER_PWD="$(pwd)"
PROFILE="${VK_DEPLOY_PROFILE:-laptop}"
MONITORING=0
ENV_FILE=".env"
PROJECT_NAME="${COMPOSE_PROJECT_NAME:-}"
EXTRA_COMPOSE=""
PULL_IMAGES=0
BUILD_LOCAL=0
DRY_RUN=0
READY_TIMEOUT="${VK_READY_TIMEOUT_SECONDS:-90}"
BACKUP_BASE_DIR="${PROJECT_ROOT}/backups"
PRE_UPGRADE_BACKUP_DIR=""
TMP_COMPOSE_YAML=""
UPGRADE_COMPLETED=0

usage() {
    cat <<'EOF'
Usage: ./scripts/upgrade.sh [options]

Options:
  --profile <name>           Deployment profile: laptop (default), laptop-demo, nvidia, external
  --monitoring               Include monitoring stack (--profile monitoring)
  --env-file <path>          Env file to validate/use (default: .env)
  --project-name <name>      Docker Compose project name override
  --compose-override <path>  Optional Compose override YAML file (e.g. deploy/nginx/docker-compose.prod-tls.yml)
  --backup-dir <path>        Parent directory for pre-upgrade backups (default: backups/)
  --pull                     Pull pinned @sha256 third-party images before upgrading
  --build                    Rebuild local service images before updating containers
  --ready-timeout <sec>      Max seconds to wait for /health/ready (default: 90)
  --dry-run                  Run config, image-pinning, and preflight checks without mutating state
  -h, --help                 Show this help message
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
        --compose-override)
            [ "$#" -ge 2 ] || vk_die "--compose-override requires a non-empty path"
            [ -n "$2" ] || vk_die "--compose-override path cannot be empty"
            RAW_OVERRIDE="$2"
            case "${RAW_OVERRIDE}" in
                /*) RESOLVED_OVERRIDE="${RAW_OVERRIDE}" ;;
                *)
                    if [ -e "${CALLER_PWD}/${RAW_OVERRIDE}" ]; then
                        RESOLVED_OVERRIDE="${CALLER_PWD}/${RAW_OVERRIDE}"
                    else
                        RESOLVED_OVERRIDE="${PROJECT_ROOT}/${RAW_OVERRIDE}"
                    fi
                    ;;
            esac
            [ -f "${RESOLVED_OVERRIDE}" ] || vk_die "Compose override file not found or not a regular file: ${RAW_OVERRIDE}"
            [ -r "${RESOLVED_OVERRIDE}" ] || vk_die "Compose override file is not readable: ${RAW_OVERRIDE}"
            EXTRA_COMPOSE="$(python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "${RESOLVED_OVERRIDE}")"
            shift 2
            ;;
        --backup-dir)
            [ "$#" -ge 2 ] || vk_die "--backup-dir requires a value"
            BACKUP_BASE_DIR="$2"
            shift 2
            ;;
        --pull)
            PULL_IMAGES=1
            shift
            ;;
        --build)
            BUILD_LOCAL=1
            shift
            ;;
        --ready-timeout)
            [ "$#" -ge 2 ] || vk_die "--ready-timeout requires a value"
            READY_TIMEOUT="$2"
            shift 2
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

cleanup_and_report_failure() {
    local exit_code="$?"
    if [ -n "${TMP_COMPOSE_YAML:-}" ] && [ -f "${TMP_COMPOSE_YAML}" ]; then
        rm -f "${TMP_COMPOSE_YAML}"
    fi
    if [ "${exit_code}" -ne 0 ] && [ "${UPGRADE_COMPLETED}" -eq 0 ]; then
        vk_log_error "Upgrade failed (exit=${exit_code}). Persistent volumes preserved; NO automatic downgrade or rollback executed."
        if [ -n "${PRE_UPGRADE_BACKUP_DIR}" ] && [ -d "${PRE_UPGRADE_BACKUP_DIR}" ]; then
            vk_log_error "Verified pre-upgrade backup preserved at: ${PRE_UPGRADE_BACKUP_DIR}"
        fi
        if [ "${#VK_COMPOSE_ARGS[@]}" -gt 0 ]; then
            vk_log_error "Safe container status snapshot:"
            vk_compose ps --format "table {{.Service}}\t{{.State}}\t{{.Status}}" >&2 || true
        fi
    fi
}
trap cleanup_and_report_failure EXIT

# ---------------------------------------------------------------------------
# 1. Verify Current Deployment & Configuration
# ---------------------------------------------------------------------------
vk_log_info "[1/8] Verifying environment and Docker Compose configuration (profile=${PROFILE})..."
vk_load_env_file "${ENV_FILE}"

: "${POSTGRES_DB:?POSTGRES_DB is required}"
: "${POSTGRES_USER:?POSTGRES_USER is required}"
: "${MIGRATION_DATABASE_URL:?MIGRATION_DATABASE_URL is required}"
: "${LITELLM_DB_NAME:?LITELLM_DB_NAME is required}"
: "${LITELLM_DB_USER:?LITELLM_DB_USER is required}"
: "${JWT_SECRET_KEY:?JWT_SECRET_KEY is required}"
: "${CSRF_SECRET_KEY:?CSRF_SECRET_KEY is required}"

if [ "$(printf '%s' "${APP_ENV:-development}" | tr '[:upper:]' '[:lower:]')" = "production" ] && [ "${AUTH_COOKIE_SECURE:-false}" != "true" ]; then
    vk_die "AUTH_COOKIE_SECURE must be true when APP_ENV=production."
fi

vk_build_compose_args "${PROFILE}" "${MONITORING}" "${PROJECT_NAME}" "${EXTRA_COMPOSE}"
RESOLVED_COMPOSE_YAML="$(vk_compose --env-file "${ENV_FILE}" config)"

# ---------------------------------------------------------------------------
# 2. Verify Image Pinning & Registry Integrity (Zero Silent Tag Upgrades)
# ---------------------------------------------------------------------------
vk_log_info "[2/8] Verifying pinned @sha256 image digests and approved image sources..."
TMP_COMPOSE_YAML="$(mktemp)"
chmod 600 "${TMP_COMPOSE_YAML}"
printf '%s\n' "${RESOLVED_COMPOSE_YAML}" > "${TMP_COMPOSE_YAML}"

PINNED_IMAGES_OUTPUT="$(
python3 - "${PROJECT_ROOT}" "${TMP_COMPOSE_YAML}" "${VK_ALLOWED_IMAGE_REGISTRIES:-docker.io,ghcr.io/berriai,quay.io/prometheuscommunity,prom,grafana,oliver006,nvcr.io/nvidia/k8s,vllm,ollama,node,nginxinc,python,postgres,redis}" <<'PY'
import re
import sys
from pathlib import Path

project_root = Path(sys.argv[1])
compose_yaml = Path(sys.argv[2]).read_text(encoding="utf-8")
allowed_prefixes = [p.strip() for p in sys.argv[3].split(",") if p.strip()]

sha_re = re.compile(r"@sha256:[0-9a-f]{64}$")

def check_image_ref(source_label: str, ref: str, is_local_compose_tag: bool = False) -> None:
    if ref.endswith(":latest") or ":latest@" in ref:
        raise ValueError(f"{source_label} uses forbidden mutable ':latest' tag: {ref}")
    if is_local_compose_tag:
        return
    if not sha_re.search(ref):
        raise ValueError(f"{source_label} must pin an immutable @sha256 digest (got: '{ref}')")

    # Verify approved image source prefix (official single-segment images or approved repo prefixes)
    name_no_digest = ref.split("@", 1)[0]
    repo_part = name_no_digest.split(":", 1)[0]
    if "/" not in repo_part:
        if repo_part not in allowed_prefixes:
            raise ValueError(f"{source_label} uses unapproved official image '{repo_part}'")
    else:
        if not any(repo_part == pref or repo_part.startswith(pref + "/") for pref in allowed_prefixes):
            raise ValueError(f"{source_label} uses unapproved image repository '{repo_part}'")

# Parse top-level services from `docker compose config` YAML safely without external deps
services = {}
lines = compose_yaml.splitlines()
in_services = False
current_svc = None
svc_indent = None
in_build = False
build_indent = None

for line in lines:
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    indent = len(line) - len(line.lstrip(" "))
    stripped = line.strip()
    if indent == 0:
        in_services = (stripped == "services:")
        current_svc = None
        in_build = False
        continue
    if not in_services:
        continue
    if svc_indent is None or indent <= svc_indent:
        if stripped.endswith(":") and not stripped.startswith("-"):
            svc_indent = indent
            current_svc = stripped[:-1]
            services[current_svc] = {"image": None, "build_dockerfile": None, "build_context": None}
            in_build = False
        continue
    if current_svc is None:
        continue

    if stripped == "build:" and indent > svc_indent:
        in_build = True
        build_indent = indent
        continue
    if in_build and indent <= build_indent:
        in_build = False

    if in_build:
        if stripped.startswith("context:"):
            services[current_svc]["build_context"] = stripped.split(":", 1)[1].strip().strip("'\"")
        elif stripped.startswith("dockerfile:"):
            services[current_svc]["build_dockerfile"] = stripped.split(":", 1)[1].strip().strip("'\"")
    elif indent == svc_indent + 2 or indent == svc_indent + 4:
        if stripped.startswith("image:"):
            services[current_svc]["image"] = stripped.split(":", 1)[1].strip().strip("'\"")

if not services:
    raise ValueError("No services parsed from docker compose config.")

verified_external = []
for svc, info in sorted(services.items()):
    img = info["image"]
    if info["build_dockerfile"] or info["build_context"]:
        ctx = info["build_context"] or "."
        df_name = info["build_dockerfile"] or "Dockerfile"
        df_path = Path(ctx)
        if not df_path.is_absolute():
            df_path = project_root / df_path
        df_file = df_path / df_name if df_path.is_dir() else df_path
        if not df_file.is_file():
            # `docker compose config` resolves build context to absolute path
            alt = Path(ctx) / df_name
            if alt.is_file():
                df_file = alt
            else:
                raise ValueError(f"Service '{svc}' Dockerfile not found: {df_file}")
        from_lines = [
            ln.strip() for ln in df_file.read_text(encoding="utf-8").splitlines()
            if ln.strip().upper().startswith("FROM ")
        ]
        if not from_lines:
            raise ValueError(f"Service '{svc}' Dockerfile has no FROM statements: {df_file}")
        for fl in from_lines:
            parts = fl.split()
            base_ref = parts[1]
            if base_ref.lower() == "scratch":
                continue
            check_image_ref(f"service '{svc}' Dockerfile FROM", base_ref, is_local_compose_tag=False)
        if img:
            check_image_ref(f"service '{svc}' local image", img, is_local_compose_tag=True)
    else:
        if not img:
            raise ValueError(f"Service '{svc}' has neither build nor image defined.")
        check_image_ref(f"service '{svc}'", img, is_local_compose_tag=False)
        verified_external.append(img)

for ref in sorted(set(verified_external)):
    print(ref)
PY
)"
rm -f "${TMP_COMPOSE_YAML}"

# Check local presence or pull pinned digest references cleanly
while IFS= read -r img_ref; do
    [ -z "${img_ref}" ] && continue
    if [ "${PULL_IMAGES}" -eq 1 ]; then
        if [ "${DRY_RUN}" -eq 1 ]; then
            vk_log_info "[dry-run] Would pull pinned image: ${img_ref}"
        else
            vk_log_info "Pulling pinned image: ${img_ref}"
            docker pull "${img_ref}" >/dev/null
        fi
    else
        if ! docker image inspect "${img_ref}" >/dev/null 2>&1; then
            vk_die "Pinned image '${img_ref}' is not present locally. Re-run with --pull or pre-load offline image tarball."
        fi
    fi
done <<< "${PINNED_IMAGES_OUTPUT}"
vk_log_info "Image integrity and pinning verified for profile=${VK_RESOLVED_PROFILE}."

if [ "${DRY_RUN}" -eq 1 ]; then
    vk_log_info "[dry-run] Upgrade preflight passed. Stopping before backup/migration/container mutations."
    exit 0
fi

# ---------------------------------------------------------------------------
# 3 & 4. Pre-Upgrade Backup + Checksum Verification
# ---------------------------------------------------------------------------
vk_log_info "[3/8] Creating pre-upgrade backup..."
BACKUP_SCRIPT="${VK_BACKUP_SCRIPT:-${SCRIPT_DIR}/backup.sh}"
if [ ! -f "${BACKUP_SCRIPT}" ]; then
    vk_die "Backup script not found at ${BACKUP_SCRIPT}. Refusing unsafe unbacked upgrade."
fi

BACKUP_TS="$(date -u +%Y%m%d_%H%M%S)"
PRE_UPGRADE_BACKUP_DIR="${BACKUP_BASE_DIR}/pre_upgrade_${BACKUP_TS}"
BACKUP_ARGS=(--profile "${VK_RESOLVED_PROFILE}" --env-file "${ENV_FILE}" --output-dir "${PRE_UPGRADE_BACKUP_DIR}")
if [ "${MONITORING}" -eq 1 ]; then
    BACKUP_ARGS+=(--monitoring)
fi
if [ -n "${PROJECT_NAME}" ]; then
    BACKUP_ARGS+=(--project-name "${PROJECT_NAME}")
fi
if [ -n "${EXTRA_COMPOSE}" ]; then
    BACKUP_ARGS+=(--compose-override "${EXTRA_COMPOSE}")
fi

bash "${BACKUP_SCRIPT}" "${BACKUP_ARGS[@]}"

vk_log_info "[4/8] Verifying pre-upgrade backup integrity before applying migrations..."
if [ ! -f "${PRE_UPGRADE_BACKUP_DIR}/vk_ai_db.sql" ] || [ ! -f "${PRE_UPGRADE_BACKUP_DIR}/litellm_db.sql" ] || [ ! -f "${PRE_UPGRADE_BACKUP_DIR}/metadata.json" ]; then
    vk_die "Pre-upgrade backup incomplete in ${PRE_UPGRADE_BACKUP_DIR}. Aborting upgrade."
fi
vk_verify_checksums "${PRE_UPGRADE_BACKUP_DIR}" || vk_die "Pre-upgrade backup checksum verification failed. Aborting upgrade."
vk_log_info "Pre-upgrade backup verified: ${PRE_UPGRADE_BACKUP_DIR}"

# ---------------------------------------------------------------------------
# 5. Controlled Data-Tier Startup & Alembic Migrations
# ---------------------------------------------------------------------------
vk_log_info "[5/8] Ensuring data tier is healthy and running Alembic migrations..."
UP_FLAGS=(-d --wait)
if [ "${BUILD_LOCAL}" -eq 1 ]; then
    UP_FLAGS+=(--build)
fi

vk_compose --env-file "${ENV_FILE}" up "${UP_FLAGS[@]}" postgres redis litellm_db

# Ensure fastapi container is available cleanly to run alembic upgrade head
vk_compose --env-file "${ENV_FILE}" up "${UP_FLAGS[@]}" fastapi

PRE_ALEMBIC_REV="$(
    vk_compose --env-file "${ENV_FILE}" exec -T \
        -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
        fastapi alembic current 2>&1 || true
)"
vk_log_info "Pre-upgrade Alembic state: $(printf '%s' "${PRE_ALEMBIC_REV}" | tr '\n' ' ')"

if ! vk_compose --env-file "${ENV_FILE}" exec -T \
    -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
    fastapi alembic upgrade head; then
    vk_die "Alembic migration failed! Database NOT modified beyond failed transaction; do NOT auto-downgrade. Pre-upgrade backup: ${PRE_UPGRADE_BACKUP_DIR}"
fi

POST_ALEMBIC_REV="$(
    vk_compose --env-file "${ENV_FILE}" exec -T \
        -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
        fastapi alembic current 2>&1
)"

# ---------------------------------------------------------------------------
# 6. Controlled Service Rollout
# ---------------------------------------------------------------------------
vk_log_info "[6/8] Updating services in controlled order..."
GATEWAY_SERVICES=(llm_egress_proxy)
case "${VK_RESOLVED_PROFILE}" in
    laptop|external) GATEWAY_SERVICES+=(mock_llm) ;;
    laptop-demo) GATEWAY_SERVICES+=(mock_llm ollama) ;;
    nvidia) GATEWAY_SERVICES+=(vllm) ;;
esac
GATEWAY_SERVICES+=(litellm litellm_sync)

vk_compose --env-file "${ENV_FILE}" up "${UP_FLAGS[@]}" "${GATEWAY_SERVICES[@]}"
vk_compose --env-file "${ENV_FILE}" up "${UP_FLAGS[@]}" fastapi frontend

if [ "${MONITORING}" -eq 1 ]; then
    MON_SERVICES=(metrics_bridge postgres_exporter redis_exporter alertmanager prometheus grafana)
    if [ "${VK_RESOLVED_PROFILE}" = "nvidia" ]; then
        MON_SERVICES+=(dcgm_exporter)
    fi
    vk_compose --env-file "${ENV_FILE}" up "${UP_FLAGS[@]}" "${MON_SERVICES[@]}"
fi

# ---------------------------------------------------------------------------
# 7. Wait for /health/ready
# ---------------------------------------------------------------------------
vk_log_info "[7/8] Waiting up to ${READY_TIMEOUT}s for FastAPI /health/ready..."
DEADLINE=$(( $(date +%s) + READY_TIMEOUT ))
READY_OK=0
while [ "$(date +%s)" -le "${DEADLINE}" ]; do
    if vk_compose --env-file "${ENV_FILE}" exec -T fastapi python -c \
        "import json, sys, urllib.request
resp = urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=3)
body = json.loads(resp.read().decode())
sys.exit(0 if resp.status == 200 and body.get('status') in ('ok', 'ready', 'healthy') else 1)" >/dev/null 2>&1; then
        READY_OK=1
        break
    fi
    sleep 2
done

if [ "${READY_OK}" -ne 1 ]; then
    vk_die "Timed out waiting for FastAPI /health/ready after ${READY_TIMEOUT}s."
fi

# ---------------------------------------------------------------------------
# 8. Post-Upgrade Smoke Tests
# ---------------------------------------------------------------------------
vk_log_info "[8/8] Running post-upgrade smoke checks..."
vk_compose --env-file "${ENV_FILE}" exec -T fastapi python -c "
import urllib.error, urllib.request, sys

for path in ('/health/live', '/health/ready'):
    r = urllib.request.urlopen(f'http://127.0.0.1:8000{path}', timeout=5)
    assert r.status == 200, f'{path} status {r.status}'

try:
    urllib.request.urlopen('http://127.0.0.1:8000/v1/models', timeout=5)
    raise AssertionError('Expected 401 on unauthenticated /v1/models')
except urllib.error.HTTPError as exc:
    assert exc.code == 401, f'Unexpected status for unauthenticated /v1/models: {exc.code}'
print('FastAPI live/ready and /v1/models fail-closed auth smoke checks passed.')
"

verify_frontend_nginx_health() {
    local nginx_conf
    if ! nginx_conf="$(vk_compose --env-file "${ENV_FILE}" exec -T frontend cat /etc/nginx/conf.d/default.conf 2>/dev/null)"; then
        vk_die "Failed to inspect active Nginx configuration inside frontend container."
    fi

    local targets_output
    targets_output="$(
        python3 - "${nginx_conf}" <<'PY'
import re
import sys

conf = sys.argv[1]
lines = conf.splitlines()

# Extract top-level server blocks using brace depth tracking
servers = []
i = 0
n = len(lines)
while i < n:
    stripped = lines[i].split("#", 1)[0].strip()
    if re.match(r"^server\s*\{", stripped):
        depth = stripped.count("{") - stripped.count("}")
        block = [lines[i]]
        i += 1
        while i < n and depth > 0:
            clean = lines[i].split("#", 1)[0]
            depth += clean.count("{") - clean.count("}")
            block.append(lines[i])
            i += 1
        servers.append("\n".join(block))
        continue
    i += 1

targets = []
for blk in servers:
    listens = re.findall(r"^\s*listen\s+([^;]+);", blk, flags=re.MULTILINE)
    if not listens:
        continue
    # Check whether this server block explicitly serves /nginx-health with return 200
    loc_match = re.search(
        r"location\s+(?:=\s*)?/nginx-health\s*\{([^}]*)\}",
        blk,
        flags=re.DOTALL,
    )
    if not loc_match:
        continue
    if not re.search(r"\breturn\s+200\b", loc_match.group(1)):
        continue

    for listen_expr in listens:
        tokens = listen_expr.strip().split()
        addr_part = tokens[0]
        is_ssl = "ssl" in tokens[1:]
        if ":" in addr_part:
            host_part, port_str = addr_part.rsplit(":", 1)
        else:
            host_part, port_str = "127.0.0.1", addr_part
        if not port_str.isdigit():
            continue
        targets.append(f"{'https' if is_ssl else 'http'}|{host_part}|{port_str}")

if not targets:
    sys.stderr.write("No active HTTP/HTTPS 200 /nginx-health server block found in frontend Nginx config.\n")
    sys.exit(1)

for t in targets:
    print(t)
PY
    )"

    local verified_count=0
    local scheme bind_host port
    while IFS='|' read -r scheme bind_host port; do
        [ -z "${scheme}" ] && continue
        if [ "${scheme}" = "http" ]; then
            local wget_out
            if ! wget_out="$(vk_compose --env-file "${ENV_FILE}" exec -T frontend sh -c \
                "tmpf=\$(mktemp /tmp/vk_ngx_XXXX); hdr=\$(wget -S -T 5 -O \"\${tmpf}\" \"http://127.0.0.1:${port}/nginx-health\" 2>&1); rc=\$?; body=\$(cat \"\${tmpf}\" 2>/dev/null || true); rm -f \"\${tmpf}\"; printf '%s\n---VK_BODY---\n%s\n' \"\${hdr}\" \"\${body}\"; exit \${rc}")"; then
                vk_die "Frontend HTTP /nginx-health probe failed on container port ${port}: ${wget_out}"
            fi
            python3 - "${port}" "${wget_out}" <<'PY'
import re, sys

port = sys.argv[1]
raw = sys.argv[2]
hdr_part, sep, body_part = raw.partition("\n---VK_BODY---\n")
if not sep:
    raise SystemExit(f"Frontend HTTP port {port} returned unparseable probe output.")
statuses = [int(m.group(1)) for m in re.finditer(r"^\s*HTTP/\d+(?:\.\d+)?\s+(\d{3})\b", hdr_part, flags=re.MULTILINE)]
if not statuses:
    raise SystemExit(f"Frontend HTTP port {port} returned no valid HTTP status line.")
if statuses[0] != 200 or any(code in (301, 302, 303, 307, 308) for code in statuses):
    raise SystemExit(f"Frontend HTTP port {port} returned invalid/redirect status(es): {statuses} (redirect is NOT accepted as readiness)")
if body_part.strip() != "ok":
    raise SystemExit(f"Frontend HTTP port {port} returned unexpected /nginx-health body: {body_part.strip()!r}")
PY
            verified_count=$((verified_count + 1))
        elif [ "${scheme}" = "https" ]; then
            local host_binding host_port probe_host tls_server_name ca_file
            host_binding="$(vk_compose --env-file "${ENV_FILE}" port frontend "${port}" 2>/dev/null | head -n1 | tr -d '\r' || true)"
            if [ -z "${host_binding}" ] || [[ "${host_binding}" != *:* ]]; then
                vk_die "Cannot resolve published host port for frontend HTTPS container port ${port}."
            fi
            probe_host="${host_binding%:*}"
            host_port="${host_binding##*:}"
            if [ "${probe_host}" = "0.0.0.0" ] || [ "${probe_host}" = "::" ] || [ "${probe_host}" = "[::]" ] || [ -z "${probe_host}" ]; then
                probe_host="127.0.0.1"
            fi
            tls_server_name="${VK_TLS_SERVER_NAME:-}"
            ca_file="${VK_TLS_CA_CERT_PATH:-${VK_TLS_CERT_PATH:-}}"
            python3 - "${probe_host}" "${host_port}" "${tls_server_name}" "${FRONTEND_ORIGINS:-}" "${ca_file}" <<'PY'
import http.client
import socket
import ssl
import sys
from urllib.parse import urlparse

connect_host = sys.argv[1]
connect_port = int(sys.argv[2])
explicit_sni = sys.argv[3].strip()
frontend_origins = sys.argv[4].strip()
ca_file = sys.argv[5].strip()

server_name = explicit_sni
if not server_name and frontend_origins:
    for origin in frontend_origins.split(","):
        parsed = urlparse(origin.strip())
        if parsed.scheme == "https" and parsed.hostname:
            server_name = parsed.hostname
            break
if not server_name:
    server_name = connect_host

ctx = ssl.create_default_context(cafile=ca_file if ca_file else None)
ctx.verify_mode = ssl.CERT_REQUIRED
ctx.check_hostname = True


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, target_ip: str, target_port: int, host_header: str, ssl_ctx: ssl.SSLContext, timeout: float = 5.0):
        super().__init__(host_header, port=target_port, context=ssl_ctx, timeout=timeout)
        self._target_ip = target_ip
        self._target_port = target_port
        self._host_header = host_header

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._target_ip, self._target_port), self.timeout)
        raw_sock.settimeout(self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._host_header)


conn = PinnedHTTPSConnection(connect_host, connect_port, server_name, ctx, timeout=5.0)
try:
    conn.request("GET", "/nginx-health", headers={"Host": server_name, "Connection": "close"})
    resp = conn.getresponse()
    body = resp.read().decode("utf-8", errors="replace").strip()
finally:
    conn.close()

if resp.status != 200:
    raise SystemExit(f"HTTPS /nginx-health probe expected 200, got {resp.status} ({resp.reason})")
if body != "ok":
    raise SystemExit(f"HTTPS /nginx-health probe returned unexpected body: {body!r}")
PY
            verified_count=$((verified_count + 1))
        fi
    done <<< "${targets_output}"

    if [ "${verified_count}" -eq 0 ]; then
        vk_die "Frontend Nginx readiness failed: no /nginx-health endpoint verified."
    fi
    vk_log_info "Frontend Nginx /nginx-health verified (${verified_count} active listener(s))."
}

verify_frontend_nginx_health

ALEMBIC_HEADS="$(
    vk_compose --env-file "${ENV_FILE}" exec -T \
        -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
        fastapi alembic heads 2>&1
)"
if ! printf '%s\n' "${POST_ALEMBIC_REV}" | grep -q "(head)"; then
    vk_die "Post-upgrade Alembic current does not match head: ${POST_ALEMBIC_REV} (heads: ${ALEMBIC_HEADS})"
fi

vk_log_info "Upgrade completed cleanly."
UPGRADE_COMPLETED=1
vk_log_info "  Profile:          ${VK_RESOLVED_PROFILE} (monitoring=${MONITORING})"
vk_log_info "  Backup verified:  ${PRE_UPGRADE_BACKUP_DIR}"
vk_log_info "  Alembic revision: $(printf '%s' "${POST_ALEMBIC_REV}" | tr '\n' ' ')"
