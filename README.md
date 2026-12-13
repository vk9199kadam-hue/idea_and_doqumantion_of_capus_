# VK-AI-INFRASTRUCTURE (Step 1: Infrastructure Foundation)

Private, containerized AI control-plane foundation for **VK Organization**.

> **Step 1 Scope Boundary:** This repository currently establishes the **infrastructure foundation only** (`postgres`, `redis`, `fastapi`, 4 segmented Docker networks, async DB/Redis connectivity, health probes, and versioned Alembic migrations). `vLLM`, `Qwen`, `LiteLLM`, `Nginx`, monitoring (`Prometheus`/`Grafana`), authentication/SSO, quotas, RAG, MCP, React Dashboard, `AVer`, and licensing are **explicitly postponed** to later steps.

---

## Architecture Overview (Step 1)

* **4 Isolated Docker Networks:**
  * `edge_net` (`internal: false`): `fastapi` (later `nginx`, `dashboard`, `grafana`, `fastapi_metrics_bridge`)
  * `control_net` (`internal: true`): `fastapi`, `postgres`, `redis` (zero host ports on DB/Redis)
  * `gateway_net` (`internal: true`): reserved for Step 2+ (`litellm`, `vllm`)
  * `monitoring_net` (`internal: true`): reserved for Step 7 (`prometheus`, `grafana`, exporters)
* **Credential Separation:**
  * `DATABASE_URL` (`VK_DB_APP_USER`): restricted non-superuser DML-only role used exclusively by the running FastAPI service.
  * `MIGRATION_DATABASE_URL` & `TEST_DATABASE_URL` (`VK_DB_MIGRATION_USER`): separate schema-owner credentials passed only during Alembic migrations and `pytest` runs.
* **Async Stack:** FastAPI + async SQLAlchemy 2.x (`psycopg` v3 async) + `redis.asyncio`.

---

## Quickstart (Windows 11 + Docker Desktop WSL2)

```powershell
# 1. Create local environment file from template and set passwords
Copy-Item .env.example .env

# 2. Validate Compose configuration
docker compose --profile laptop config

# 3. Build and start Step 1 containers
docker compose --profile laptop up -d --build --wait

# 4. Run initial Alembic migration (using separate migration credentials)
$envMap = @{}
Get-Content .env | Where-Object { $_ -match '^[^#].*=' } | ForEach-Object {
    $k, $v = $_ -split '=', 2
    $envMap[$k.Trim()] = $v.Trim()
}
docker compose --profile laptop exec -e "MIGRATION_DATABASE_URL=$($envMap['MIGRATION_DATABASE_URL'])" fastapi alembic upgrade head

# 5. Check health endpoints
Invoke-RestMethod http://127.0.0.1:8000/health/live
Invoke-RestMethod http://127.0.0.1:8000/health/ready
Invoke-RestMethod http://127.0.0.1:8000/health

# 6. Run automated tests (uses disposable vk_ai_test database)
docker compose --profile laptop exec -e "TEST_DATABASE_URL=$($envMap['TEST_DATABASE_URL'])" fastapi pytest -v
```

See [docs/windows-development.md](docs/windows-development.md) and [docs/database-migrations.md](docs/database-migrations.md) for full runbooks.
