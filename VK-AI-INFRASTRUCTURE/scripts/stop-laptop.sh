#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

echo "Stopping VK-AI-INFRASTRUCTURE (laptop and laptop-demo profiles) while preserving named volumes..."
docker compose -f docker-compose.yml -f docker-compose.laptop-demo.yml \
    --profile laptop --profile laptop-demo down
echo "Stopped cleanly. Persistent volumes are preserved."
