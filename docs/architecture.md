# V1.0 Architecture & Step 1 Boundary

## Network Segmentation

All four V1.0 Docker networks are defined from Day 1 in `docker-compose.yml`:

| Network | `internal` | Step 1 Services | Future V1.0 Target Services |
| :--- | :--- | :--- | :--- |
| `edge_net` | `false` | `fastapi` | `nginx`, `dashboard`, `grafana`, `fastapi_metrics_bridge` |
| `control_net` | `true` | `fastapi`, `postgres`, `redis` | `postgres_exporter`, `redis_exporter` |
| `gateway_net` | `true` | *(reserved)* | `fastapi`, `litellm`, `vllm`, `vllm_metrics_bridge` |
| `monitoring_net` | `true` | *(reserved)* | `prometheus`, `grafana`, `dcgm_exporter`, exporters/bridges |

## Credential & Privilege Isolation

1. **PostgreSQL Bootstrap (`POSTGRES_USER`):** Runs only inside the `postgres` container for first-boot initialization (`database/init/01-init-app-user.sh`).
2. **Migration & Test Role (`VK_DB_MIGRATION_USER`):** Non-superuser owner of `vk_ai_db` and disposable `vk_ai_test` schemas. Passed explicitly via `MIGRATION_DATABASE_URL` / `TEST_DATABASE_URL` only when running Alembic or pytest—never stored in the running `fastapi` container environment.
3. **Runtime App Role (`VK_DB_APP_USER`):** Least-privilege non-superuser role with `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on application tables only (zero DDL privileges).

## Health Probes

* `GET /health/live`: Process liveness (`200 OK`).
* `GET /health/ready`: Concurrent `SELECT 1` (PostgreSQL) and `PING` (Redis) within `HEALTH_CHECK_TIMEOUT_SECONDS` (default `2.0`s). Returns `200 OK` when both succeed, or `503 Service Unavailable` otherwise.
* `GET /health`: Non-failing diagnostic summary (`healthy` / `degraded`). No credentials or DSNs are ever included in responses or logs.
