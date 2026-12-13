# VK-AI-INFRASTRUCTURE (Step 1 + Step 2: Foundation & LiteLLM Gateway)

Private, containerized AI control-plane and gateway foundation for **VK Organization**.

> **Current Scope Boundary (Steps 1–2):** Includes Step 1 (`postgres`, `redis`, `fastapi`, Alembic migrations, `/health/*` probes) and Step 2 (`litellm`, isolated `litellm_db`, `mock_llm`, async `FastAPI → LiteLLM` client, restricted virtual keys, and dual-DB backup). `vLLM`, `Qwen`, `Nginx`, monitoring (`Prometheus`/`Grafana`), user auth/SSO, quotas, RAG, MCP, React Dashboard, `AVer`, and licensing are **explicitly postponed** to later steps.

---

## Architecture Overview (Steps 1–2)

* **5 Isolated Docker Networks:**
  * `edge_net` (`internal: false`): `fastapi`
  * `control_net` (`internal: true`): `fastapi`, `postgres`, `redis`
  * `gateway_net` (`internal: true`): `fastapi`, `litellm`, `mock_llm` (`vllm` in Step 3)
  * `litellm_db_net` (`internal: true`): `litellm`, `litellm_db`
  * `monitoring_net` (`internal: true`): reserved for Step 7
* **Credential Separation:**
  * `DATABASE_URL` (`vk_app_user`) & `LITELLM_GATEWAY_KEY` (`vk-campus-*` only): FastAPI runtime.
  * `MIGRATION_DATABASE_URL` / `TEST_DATABASE_URL` (`vk_migrator`) & `LITELLM_TEST_KEY` (`vk-test-*` only): passed solely during migrations and `pytest` runs.
  * `LITELLM_ADMIN_KEY`: used solely by `litellm` and provisioning scripts.

---

## Quickstart & Validation (WSL2 Ubuntu)

```bash
cp .env.example .env
./scripts/start-laptop.sh
./scripts/provision-litellm-keys.sh
./scripts/start-laptop.sh
./scripts/validate-step1.sh
./scripts/validate-step2.sh
./scripts/backup.sh
```

See [docs/architecture.md](docs/architecture.md), [docs/litellm-gateway.md](docs/litellm-gateway.md), [docs/windows-development.md](docs/windows-development.md), and [docs/database-migrations.md](docs/database-migrations.md).
