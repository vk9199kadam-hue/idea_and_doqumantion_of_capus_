# LiteLLM AI Gateway (`litellm/`)

Internal model routing gateway for **VK Organization** (`gateway_net` + `litellm_db_net`).

## Virtual Key Model Allowlists

| Key | Purpose | Allowed `models` | Storage Scope |
| :--- | :--- | :--- | :--- |
| `LITELLM_ADMIN_KEY` | LiteLLM master/admin key | Admin APIs | `.env` (`litellm` container + provisioning only) |
| `LITELLM_GATEWAY_KEY` | FastAPI gateway runtime | `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` | `.env` (`fastapi` container runtime) |
| `LITELLM_TEST_KEY` | Automated integration tests | `vk-test-success`, `vk-test-timeout`, `vk-test-unavailable`, `vk-test-conn-refused`, `vk-test-malformed` | `.env` (passed via `-e` to `pytest` only; never in FastAPI runtime) |

## Provisioning Keys Securely

`scripts/provision-litellm-keys.sh` reads `LITELLM_ADMIN_KEY` from `.env` (which should have `chmod 600 .env` on Linux) without echoing secrets to terminal or CI logs, calls LiteLLM's internal `/key/generate` endpoint over `docker compose exec`, and writes the generated restricted virtual keys into `.env`.

## Step 3 `vLLM` Handoff

To switch `vk-campus-default` from `mock_llm` to `vLLM` on the GPU server, update only `litellm/config/config.yaml`:

```yaml
  - model_name: vk-campus-default
    litellm_params:
      model: openai/Qwen/Qwen4-35B-A3B
      api_base: http://vllm:8000/v1
      api_key: EMPTY
      timeout: 45
      max_retries: 0
```

Zero changes are required in FastAPI's `backend/app/services/llm_gateway.py`.
