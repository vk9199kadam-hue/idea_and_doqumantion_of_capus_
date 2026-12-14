#!/usr/bin/env bash
set -euo pipefail

# Bootstraps the initial VK Campus AI administrator using the running FastAPI
# container's least-privilege runtime database credentials (vk_app_user).
# Never hardcodes credentials; reads VK_BOOTSTRAP_ADMIN_* from env or prompts securely.

CONTAINER_NAME="${VK_FASTAPI_CONTAINER:-vk-ai-infrastructure-fastapi-1}"

ADMIN_EMAIL="${VK_BOOTSTRAP_ADMIN_EMAIL:-}"
if [ -z "$ADMIN_EMAIL" ]; then
  read -r -p "Initial admin email: " ADMIN_EMAIL
fi

ADMIN_FULL_NAME="${VK_BOOTSTRAP_ADMIN_FULL_NAME:-VK Campus Administrator}"
ADMIN_DEPARTMENT="${VK_BOOTSTRAP_ADMIN_DEPARTMENT:-IT Infrastructure}"
ADMIN_PASSWORD="${VK_BOOTSTRAP_ADMIN_PASSWORD:-}"

if [ -z "$ADMIN_PASSWORD" ]; then
  read -r -s -p "Initial admin password (min 10 chars, mixed case + digit): " ADMIN_PASSWORD
  echo ""
fi

exec docker exec \
  -e "VK_BOOTSTRAP_ADMIN_EMAIL=${ADMIN_EMAIL}" \
  -e "VK_BOOTSTRAP_ADMIN_FULL_NAME=${ADMIN_FULL_NAME}" \
  -e "VK_BOOTSTRAP_ADMIN_DEPARTMENT=${ADMIN_DEPARTMENT}" \
  -e "VK_BOOTSTRAP_ADMIN_PASSWORD=${ADMIN_PASSWORD}" \
  -e "VK_BOOTSTRAP_MUST_CHANGE_PASSWORD=${VK_BOOTSTRAP_MUST_CHANGE_PASSWORD:-false}" \
  "$CONTAINER_NAME" \
  python -m app.cli bootstrap-admin
