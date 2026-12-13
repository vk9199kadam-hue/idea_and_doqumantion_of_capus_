# V1.0 Architecture & Step 1–3 Boundary

## Control-Plane Pattern

`FastAPI Control Plane -> LiteLLM Gateway -> Replaceable Inference Backend`

* **FastAPI** owns API validation, allowlists, future user identity/auth (Step 4), tier policies (Step 5), and quota enforcement (Step 6). FastAPI **never** joins `inference_net` or `litellm_db_net` and **never** calls `mock_llm`, `ollama`, or `vllm` directly for inference.
* **LiteLLM** owns model routing, backend credential handling, zero-retry (`num_retries: 0`) & no-fallback (`fallbacks: []`) enforcement, and virtual-key allowlists.

## Network Segmentation

All Docker networks are explicitly declared in `docker-compose.yml`:

| Network | `internal` | Track 3A Active Services (Laptop) | Track 3B GPU Target (`nvidia` profile) |
| :--- | :--- | :--- | :--- |
| `edge_net` | `false` | `fastapi` | `fastapi` *(plus future `nginx` / dashboard)* |
| `control_net` | `true` | `fastapi`, `postgres`, `redis` | `fastapi`, `postgres`, `redis` |
| `gateway_net` | `true` | `fastapi`, `litellm`, `mock_llm`, `ollama` *(with `--profile laptop-demo`)* | `fastapi`, `litellm` |
| `inference_net` | `true` | *(idle on laptop)* | `litellm`, `vllm` |
| `litellm_db_net` | `true` | `litellm`, `litellm_db` | `litellm`, `litellm_db` |
| `monitoring_net` | `true` | *(reserved for future monitoring step)* | *(reserved)* |

## Credential, Model & Database Isolation

1. **VK Control Plane DB (`vk_ai_db` on `control_net`):**
   * `vk_postgres_admin`: Bootstrap only inside `postgres`.
   * `vk_migrator`: Non-superuser owner of `vk_ai_db` and isolated `vk_ai_test`.
   * `vk_app_user`: Least-privilege DML-only runtime role (`SELECT, INSERT, UPDATE, DELETE` on `vk_ai_db` only).
2. **LiteLLM Gateway DB (`litellm_db` on `litellm_db_net`):**
   * Dedicated `postgres:16-alpine` instance and `litellm_user` role. Zero access to `control_net` or `vk_ai_db`.
3. **Virtual Keys & Allowlists (No Wildcards):**
   * `LITELLM_ADMIN_KEY`: Held only by `litellm` and provisioning scripts.
   * `LITELLM_GATEWAY_KEY`: Held by `fastapi` runtime. Laptop dev permits `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`, `vk-demo-qwen35`. Production (`--prod` / `nvidia`) strictly permits only the 3 `vk-campus-*` aliases at both FastAPI (`ALLOWED_GATEWAY_MODELS`) and LiteLLM.
   * `LITELLM_TEST_KEY`: Passed only during `pytest` runs; allowlisted strictly for `vk-test-*` test aliases.

## Health Probes

* **FastAPI:** `GET /health/live`, `GET /health/ready`, `GET /health`.
* **LiteLLM:** `GET /health/liveliness` and `GET /health/readiness` (checks `litellm_db`).
* **Ollama (`laptop-demo`):** Container health (`ollama list`) is independent of exact model readiness (`GET /api/tags` + `POST /api/show` for `qwen3.5:2b`), and `vk-demo-qwen35` generation readiness runs via `FastAPI -> LiteLLM -> Ollama` without silent pulls or mock fallback.
