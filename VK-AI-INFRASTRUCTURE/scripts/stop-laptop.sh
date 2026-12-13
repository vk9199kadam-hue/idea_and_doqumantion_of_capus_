#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

echo "Stopping VK-AI-INFRASTRUCTURE (laptop profile) while preserving named volumes..."
docker compose --profile laptop down
echo "Stopped cleanly. Volumes vk_pg_data and vk_redis_data are preserved."
