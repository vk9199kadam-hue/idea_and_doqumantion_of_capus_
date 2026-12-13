#!/usr/bin/env bash
set -euo pipefail

# Explicitly pull and verify the pinned Track 3A laptop demo model (qwen3.5:2b).
# Never run silently during normal inference.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${PROJECT_ROOT}"

MODEL_TAG="qwen3.5:2b"
COMPOSE_CMD=(docker compose -f docker-compose.yml -f docker-compose.laptop-demo.yml --profile laptop-demo)

echo "[1/3] Ensuring Ollama container is up and healthy..."
"${COMPOSE_CMD[@]}" up -d --wait ollama

echo "[2/3] Pulling pinned demo model ${MODEL_TAG}..."
"${COMPOSE_CMD[@]}" exec -T ollama ollama pull "${MODEL_TAG}"

echo "[3/3] Inspecting pulled model metadata..."
"${COMPOSE_CMD[@]}" exec -T ollama ollama list
"${COMPOSE_CMD[@]}" exec -T ollama ollama show "${MODEL_TAG}"
