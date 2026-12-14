# VK-AI-INFRASTRUCTURE (Step 1 + Step 2 + Step 3 Track 3A + Step 4 Portal & RBAC)

Private, containerized AI control-plane, gateway, and centralized portal infrastructure for **VK Organization / VK Campus AI**.

> **Current Verified Boundary:**
> * **Step 1 (Foundation):** `postgres`, `redis`, `fastapi`, Alembic migrations, `/health/*` probes.
> * **Step 2 (LiteLLM Gateway):** `litellm`, isolated `litellm_db`, `mock_llm`, async `FastAPI -> LiteLLM` client, restricted virtual keys, dual-DB backup.
> * **Step 3 Track 3A (Laptop Dual-Backend Readiness):** `docker-compose.laptop-demo.yml` (`ollama` + pinned `qwen3.5:2b`), simultaneous `mock_llm` + `Ollama` routing, explicit allowlists, profile mutual exclusion, reasoning-effort pass-through & non-double-counted token usage.
> * **Step 3 Track 3B (College GPU `vLLM` + `Qwen4-35B-A3B`):** **BLOCKED — HARDWARE NOT VERIFIED** (`docker-compose.nvidia.yml` and `litellm/config/config.nvidia.yaml` are staged blueprints gated behind `./scripts/start-nvidia.sh` & Step 3B.1 server hardware verification).
> * **Step 4 (Centralized Auth, RBAC & Portal UI):** `users`, `refresh_sessions`, and append-only `auth_audit_logs` (`0002_auth_rbac_users`), Argon2id passwords, HS256 access JWT + opaque rotating refresh tokens (`SELECT ... FOR UPDATE`), HMAC double-submit CSRF + `Origin`/`Referer` checks, Student/Teacher/Admin RBAC (`/api/v1/auth/*`, `/api/v1/portal/*`, `/api/v1/chat/completions`, `/api/v1/admin/*`), `bootstrap-admin` CLI, React + TypeScript offline UI served by unprivileged Nginx (`127.0.0.1:3001:8080`) on `edge_net`.
> * **Steps 5–8:** Tier 1/Tier 2 API-key quotas, Outbox/Recovery, Monitoring (`Prometheus`/`Grafana`), RAG, MCP, and `AVer` remain **explicitly postponed** to future steps.

---

## Architecture Overview (`FastAPI -> LiteLLM -> Replaceable Backend`)

* **5 Isolated Docker Networks:**
  * `edge_net` (`internal: false`): `frontend` (`127.0.0.1:3001:8080`, Nginx UID 101), `fastapi` (`127.0.0.1:8000:8000`)
  * `control_net` (`internal: true`): `fastapi`, `postgres`, `redis`
  * `gateway_net` (`internal: true`): `fastapi`, `litellm`, `mock_llm`, `ollama` *(laptop-demo)*
  * `inference_net` (`internal: true`): `litellm`, `vllm` *(Track 3B GPU target only; `fastapi` never joins `inference_net`)*
  * `litellm_db_net` (`internal: true`): `litellm`, `litellm_db`
  * *(Reserved)* `monitoring_net` (`internal: true`): Step 7/8 monitoring
* **Credential & Model Allowlist Separation:**
  * `DATABASE_URL` (`vk_app_user`) & `LITELLM_GATEWAY_KEY`: FastAPI runtime (laptop allows 3 campus aliases + `vk-demo-qwen35`; production `nvidia` strictly allows only `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` at both FastAPI and LiteLLM).
  * `MIGRATION_DATABASE_URL` / `TEST_DATABASE_URL` (`vk_migrator`) & `LITELLM_TEST_KEY` (`vk-test-*` only): passed solely during migrations and `pytest` runs.
  * `LITELLM_ADMIN_KEY`: used solely by `litellm` and provisioning scripts.

---

## Quickstart & Validation (WSL2 Ubuntu)

```bash
cp .env.example .env
# Optional: pull pinned local demo model (qwen3.5:2b)
./scripts/pull-demo-model.sh
# Start laptop + laptop-demo stack
./scripts/start-laptop.sh --with-demo
./scripts/provision-litellm-keys.sh --laptop
./scripts/start-laptop.sh --with-demo
./scripts/validate-step1.sh
./scripts/validate-step2.sh
./scripts/validate-step3.sh
./scripts/bootstrap-admin.sh
./scripts/validate-step4.sh
./scripts/backup.sh
```

Portal URL (local loopback): `http://localhost:3001` (host port `3000` remains untouched for unrelated `vectorless-grafana`).

See [docs/architecture.md](docs/architecture.md), [docs/litellm-gateway.md](docs/litellm-gateway.md), [docs/windows-development.md](docs/windows-development.md), [docs/linux-deployment.md](docs/linux-deployment.md), [docs/troubleshooting.md](docs/troubleshooting.md), [docs/VK_STEP3A_LAPTOP_ACCEPTANCE_REPORT.md](docs/VK_STEP3A_LAPTOP_ACCEPTANCE_REPORT.md), [docs/VK_STEP3B_GPU_DEPLOYMENT_REPORT.md](docs/VK_STEP3B_GPU_DEPLOYMENT_REPORT.md), [docs/VK_STEP4_IMPLEMENTATION_REPORT.md](docs/VK_STEP4_IMPLEMENTATION_REPORT.md), [docs/VK_STEP4_SECURITY_AUDIT.md](docs/VK_STEP4_SECURITY_AUDIT.md), and [docs/VK_STEP4_VALIDATION_REPORT.md](docs/VK_STEP4_VALIDATION_REPORT.md).
