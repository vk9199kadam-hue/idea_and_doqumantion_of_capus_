# LiteLLM AI Gateway Guide (Step 2 + Step 3 Track 3A)

## Pinned Images & Offline Configuration

* **LiteLLM Image:** `ghcr.io/berriai/litellm:main-stable@sha256:81d3e9bd0f7f2009b8da0fcf2c047f8b83b1dabbd040e62db613cb43ea597bed` (`litellm 1.113.4`).
* **Ollama Image (Track 3A `laptop-demo`):** `ollama/ollama:0.40.22@sha256:d7edb5650ebf7affccf385e66c64dd65c73bb4d49b8d56f9d1250f5873ffcc06` with pinned model `qwen3.5:2b` (`ID: 0689d44085e0`, Q8_0, architecture `qwen35`).
* **Offline Flags:** `LITELLM_TELEMETRY=False`, `DO_NOT_TRACK=1`, `LITELLM_LOCAL_MODEL_COST_MAP=True`, running on `internal: true` networks.
* **Health Probes:** `GET /health/liveliness` and `GET /health/readiness` (checks `litellm_db` connectivity).

## Provisioning Restricted Virtual Keys

```bash
# Laptop dual-backend (3 campus aliases + vk-demo-qwen35)
./scripts/provision-litellm-keys.sh --laptop

# Production NVIDIA mode (strictly 3 campus aliases; vk-demo-qwen35 disallowed)
./scripts/provision-litellm-keys.sh --prod
```

The script reads `LITELLM_ADMIN_KEY` from `.env` without echoing secrets and rejects wildcards (`*`).

## Model Routing & Reasoning / Token Accounting

| Alias | Laptop Backend (`config.yaml`) | Production GPU Target (`config.nvidia.yaml`) |
| :--- | :--- | :--- |
| `vk-campus-default` | `mock_llm` | `vllm` (`Qwen4`, default reasoning) |
| `vk-campus-fast` | `mock_llm` | `vllm` (`Qwen4`, `reasoning_effort: "low"`) |
| `vk-campus-reasoning` | `mock_llm` | `vllm` (`Qwen4`, `reasoning_effort: "high"`) |
| `vk-demo-qwen35` | `ollama` (`qwen3.5:2b`) | **DISABLED / REJECTED** |

* **Reasoning Pass-through:** `GatewayChatRequest.reasoning_effort` (`none|minimal|low|medium|high`) is forwarded directly to LiteLLM. For `qwen3.5:2b`, `reasoning_effort="none"` suppresses chain-of-thought for short deterministic replies, whereas omitted/`low`/`high` populates `reasoning_content`.
* **Token Accounting (No Double Counting):** OpenAI/LiteLLM `usage.completion_tokens` already includes `completion_tokens_details.reasoning_tokens`. `GatewayUsage` exposes `prompt_tokens`, `completion_tokens`, `reasoning_tokens`, and `total_tokens` without ever adding `reasoning_tokens` a second time to `completion_tokens` or `total_tokens`.

## Timeouts, Zero-Retry Policy & Error Mapping

* **Timeout Ordering:**
  * Mock & test routes (`vk-campus-*`, `vk-test-timeout`): LiteLLM `timeout: 45s` returns `408` before FastAPI read timeout.
  * Local CPU Ollama demo (`vk-demo-qwen35`): LiteLLM `timeout: 240s` and FastAPI `.env` `LITELLM_READ_TIMEOUT_SECONDS=240.0` accommodate CPU/HDD cold weight loading (~`154s` observed) without timing out mid-load, while keeping `vk-test-timeout` deterministic at `45s`.
* **Zero Retries & No Fallback:** `num_retries: 0`, `fallbacks: []` in `litellm/config/config.yaml` and `config.nvidia.yaml`; `httpx.AsyncHTTPTransport(retries=0)` in `backend/app/services/llm_gateway.py`. Failing `vk-demo-qwen35` never falls back to `mock_llm`.
* **Observed Status Mapping:**
  * Disallowed / unknown alias (`ALLOWED_GATEWAY_MODELS` block at FastAPI, `403 key_model_access_denied`, or `400`) -> **`400 invalid_model`**
  * Timeout (`408` / `httpx.ReadTimeout`) -> **`504 gateway_timeout`**
  * Upstream `503`, connection refused, or Ollama missing model/unavailable (`500 ConnectError` / `OllamaException` / `httpx.ConnectError`) -> **`503 gateway_unavailable`**
  * Malformed upstream response -> **`502 gateway_error`**

## Backup & Restore (Both Databases)

```bash
./scripts/backup.sh
```

Dumps both `vk_ai_db` and `litellm_db` internally via `docker compose exec` into `backups/<timestamp>/` without exposing database ports.
