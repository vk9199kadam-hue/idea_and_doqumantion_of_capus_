# V1.0 Architecture & Step 1–2 Boundary

## Network Segmentation

All five V1.0 Step 2 Docker networks are defined in `docker-compose.yml`:

| Network | `internal` | Active Services (Step 2) | Future V1.0 Target Services |
| :--- | :--- | :--- | :--- |
| `edge_net` | `false` | `fastapi` | `nginx`, `dashboard`, `grafana`, `fastapi_metrics_bridge` |
| `control_net` | `true` | `fastapi`, `postgres`, `redis` | `postgres_exporter`, `redis_exporter` |
| `gateway_net` | `true` | `fastapi`, `litellm`, `mock_llm` | `vllm` (replaces `mock_llm` in Step 3), `vllm_metrics_bridge` |
| `litellm_db_net` | `true` | `litellm`, `litellm_db` | *(isolated LiteLLM virtual-key store)* |
| `monitoring_net` | `true` | *(reserved)* | `prometheus`, `grafana`, `dcgm_exporter`, exporters/bridges |

## Credential & Database Isolation

1. **VK Control Plane DB (`vk_ai_db` on `control_net`):**
   * `vk_postgres_admin`: Bootstrap only inside `postgres`.
   * `vk_migrator`: Non-superuser owner of `vk_ai_db` and isolated `vk_ai_test`.
   * `vk_app_user`: Least-privilege DML-only runtime role (`SELECT, INSERT, UPDATE, DELETE` on `vk_ai_db` only).
2. **LiteLLM Gateway DB (`litellm_db` on `litellm_db_net`):**
   * Dedicated `postgres:16-alpine` instance and `litellm_user` role. Zero access to `control_net` or `vk_ai_db`.
3. **Virtual Keys:**
   * `LITELLM_ADMIN_KEY`: Held only by `litellm` and provisioning scripts.
   * `LITELLM_GATEWAY_KEY`: Held by `fastapi` runtime; allowlisted strictly for `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`.
   * `LITELLM_TEST_KEY`: Passed only during `pytest` runs; allowlisted strictly for `vk-test-*` test aliases.

## Health Probes

* **FastAPI:** `GET /health/live`, `GET /health/ready`, `GET /health`.
* **LiteLLM:** `GET /health/liveliness` (unauthenticated liveness) and `GET /health/readiness` (unauthenticated readiness checking `litellm_db`).
