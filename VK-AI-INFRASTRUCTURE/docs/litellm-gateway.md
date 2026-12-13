# LiteLLM AI Gateway Guide (Step 2)

## Pinned Image & Offline Configuration

* **Image:** `ghcr.io/berriai/litellm:main-stable@sha256:81d3e9bd0f7f2009b8da0fcf2c047f8b83b1dabbd040e62db613cb43ea597bed` (`litellm 1.113.4`).
* **Offline Flags:** `LITELLM_TELEMETRY=False`, `DO_NOT_TRACK=1`, `LITELLM_LOCAL_MODEL_COST_MAP=True`, running on `internal: true` networks (`gateway_net` + `litellm_db_net`).
* **Health Probes:** `GET /health/liveliness` and `GET /health/readiness` (checks `litellm_db` connectivity).

## Provisioning Restricted Virtual Keys

```bash
./scripts/provision-litellm-keys.sh
```

The script reads `LITELLM_ADMIN_KEY` from `.env` without echoing secrets to stdout and creates:
* `LITELLM_GATEWAY_KEY` → allowlisted for `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`
* `LITELLM_TEST_KEY` → allowlisted for `vk-test-success`, `vk-test-timeout`, `vk-test-unavailable`, `vk-test-conn-refused`, `vk-test-malformed`

## Timeouts, Zero-Retry Policy & Error Mapping

* **Timeout Ordering:** LiteLLM upstream inference timeout (`45s`) is shorter than FastAPI's HTTP read timeout (`60s`), allowing LiteLLM to return a controlled `408` before FastAPI's client times out (`connect=5s`, `read=60s`, `write=10s`, `pool=5s`).
* **Zero Retries:** `num_retries: 0` / `max_retries: 0` in `litellm/config/config.yaml` and `httpx.AsyncHTTPTransport(retries=0)` in `backend/app/services/llm_gateway.py`.
* **Observed LiteLLM `1.113.4` Status Codes → FastAPI Contract:**
  * Virtual-key disallowed or unknown model (`403 key_model_access_denied`) / master-key unknown (`400`) → **`400 invalid_model`**
  * Timeout (`408` / `httpx.ReadTimeout`) → **`504 gateway_timeout`**
  * Upstream `503` or connection refused (`500 Connection error` / `httpx.ConnectError`) → **`503 gateway_unavailable`**
  * Malformed upstream response or unexpected gateway error (`500`/`502`/`401`) → **`502 gateway_error`**

## Backup & Restore (Both Databases)

```bash
./scripts/backup.sh
```

Dumps both `vk_ai_db` and `litellm_db` internally via `docker compose exec` into `backups/<timestamp>/` without exposing database ports.

## Step 3 `vLLM` Transition

Replace only `mock_llm` targets in `litellm/config/config.yaml` with `api_base: http://vllm:8000/v1` and `model: openai/Qwen/Qwen4-35B-A3B`. No changes are needed in FastAPI's `llm_gateway.py`.
