#!/usr/bin/env bash
# Trigger a single idempotent synchronization pass via the isolated litellm_sync operator.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

cd "${PROJECT_DIR}"

if docker compose ps --services --status running 2>/dev/null | grep -qx "litellm_sync"; then
  exec docker compose exec -T litellm_sync python -m app.sync_models --once
fi

exec docker compose run --rm --no-deps litellm_sync python -m app.sync_models --once
