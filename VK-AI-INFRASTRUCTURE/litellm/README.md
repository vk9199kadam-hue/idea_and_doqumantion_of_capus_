# LiteLLM AI Gateway (`litellm/`)

Internal model routing gateway for **VK Organization / VK Campus AI** (`gateway_net` + `litellm_db_net` + `inference_net` in GPU mode).

## Virtual Key Model Allowlists (No Wildcards)

| Key | Purpose | Allowed `models` | Storage Scope |
| :--- | :--- | :--- | :--- |
| `LITELLM_ADMIN_KEY` | LiteLLM master/admin key | Admin APIs | `.env` (`litellm` container + provisioning scripts only) |
| `LITELLM_GATEWAY_KEY` | FastAPI gateway runtime (`--laptop`) | `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`, `vk-demo-qwen35` | `.env` (`fastapi` container runtime) |
| `LITELLM_GATEWAY_KEY` | FastAPI gateway runtime (`--prod` / `nvidia`) | `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` | `.env` (`fastapi` container runtime) |
| `LITELLM_TEST_KEY` | Automated integration tests | `vk-test-success`, `vk-test-timeout`, `vk-test-unavailable`, `vk-test-conn-refused`, `vk-test-malformed` | `.env` (passed via `-e` to `pytest` only; never in persistent FastAPI runtime) |

## Provisioning Keys Securely

`scripts/provision-litellm-keys.sh` reads `LITELLM_ADMIN_KEY` from `.env` (which must have `chmod 600 .env` on Linux) without echoing secrets to terminal or logs, deletes any stale alias cleanly, calls LiteLLM's internal `/key/generate` endpoint over `docker compose exec`, and updates `.env`.

```bash
./scripts/provision-litellm-keys.sh --laptop   # 3 campus aliases + vk-demo-qwen35
./scripts/provision-litellm-keys.sh --prod     # Production allowlist (3 campus aliases only)
```

## Configurations & Track 3B GPU Handoff

* **Laptop Dual-Backend (`litellm/config/config.yaml`):** Routes `vk-campus-*` to `mock_llm:8001/v1` and `vk-demo-qwen35` to `ollama_chat/qwen3.5:2b` at `http://ollama:11434` (`timeout: 240`, `max_retries: 0`, `fallbacks: []`).
* **College GPU Production (`litellm/config/config.nvidia.yaml`, hardware-gated):** Routes only `vk-campus-default`, `vk-campus-fast` (`reasoning_effort: "low"`), and `vk-campus-reasoning` (`reasoning_effort: "high"`) to `http://vllm:8000/v1` using `os.environ/VLLM_API_KEY` on `inference_net`, with `vk-demo-qwen35` and `vk-test-*` disabled. Activate only via `./scripts/start-nvidia.sh` after Step 3B.1 hardware verification passes.

Zero routing changes are needed in FastAPI's `backend/app/services/llm_gateway.py` when switching between laptop and GPU profiles.
