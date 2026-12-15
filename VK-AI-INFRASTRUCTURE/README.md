# VK-AI-INFRASTRUCTURE (Steps 1–6: Foundation, Gateway, Track 3A, Auth/Portal, API Keys & Atomic Quotas)

Private, on-premises containerized AI control-plane, gateway, authentication, API-key, and atomic quota infrastructure for **VK Organization / VK Campus AI**.

> **Current Verified Boundary:**
> * **Step 1 (Foundation):** `postgres`, `redis`, `fastapi`, Alembic migrations (`0001_initial_foundation`), `/health/*` probes.
> * **Step 2 (LiteLLM Gateway):** `litellm`, isolated `litellm_db`, `mock_llm`, async `FastAPI -> LiteLLM` client, restricted virtual keys, dual-DB backup (`scripts/backup.sh`).
> * **Step 3 Track 3A (Laptop Dual-Backend Readiness):** `docker-compose.laptop-demo.yml` (`ollama` + pinned `qwen3.5:2b`), simultaneous `mock_llm` + `Ollama` routing, explicit allowlists, profile mutual exclusion, reasoning-effort pass-through & non-double-counted token usage.
> * **Step 3 Track 3B (College GPU `vLLM` + `Qwen4-35B-A3B`):** **HARDWARE-GATED BLUEPRINT** (`docker-compose.nvidia.yml` and `litellm/config/config.nvidia.yaml` are staged blueprints gated behind `./scripts/start-nvidia.sh` & Step 3B.1 server hardware verification).
> * **Step 4 + Step 4.1 (Centralized Auth, RBAC, Hardening & Portal UI):** `users`, `refresh_sessions`, and append-only `auth_audit_logs` (`0002_auth_rbac_users`), Argon2id passwords, HS256 access JWT + opaque rotating refresh tokens (`SELECT ... FOR UPDATE`), HMAC double-submit CSRF + `Origin`/`Referer` checks, atomic Redis Lua login throttling, trusted-proxy CIDR startup validation, Student/Teacher/Admin RBAC (`/api/v1/auth/*`, `/api/v1/portal/*`, `/api/v1/chat/completions`, `/api/v1/admin/*`), `bootstrap-admin` CLI, and React + TypeScript offline UI served by unprivileged Nginx (`127.0.0.1:3001:8080`) on `edge_net`.
> * **Step 5 (Tier 1 & Tier 2 API Key Management):** `api_keys` table (`0003_api_keys`) with soft-revoke privilege protections (`vk_app_user` granted `SELECT, INSERT, UPDATE` only), CSPRNG keys (`vk-campus-<12_hex_id>.<secret>` / `vk-user-<12_hex_id>.<secret>`), HMAC-SHA256 digest storage with key-version rotation, Admin Tier 1 & User Tier 2 endpoints, exclusive `Bearer <JWT>` vs `X-API-Key` gateway auth, atomic Redis Lua API-key throttling, sanitized audit logging, and `/keys` + `/admin/api-keys` portal UI.
> * **Step 6 (Atomic Quota Engine & Durable Usage Accounting — Phases 6.1–6.10):** Deployment-wide safety ceilings (`STEP6_CEILING_MAX_*`), configurable role/tier starting defaults, `0004_quota_and_usage_ledger` (`quota_policies`, `inference_requests`, immutable `usage_ledger_events`, `quota_outbox_events`), offline UTF-8 input estimator + `max_output_tokens` clamping, atomic Redis Lua RPM/TPM/daily/monthly reservation & settlement, background outbox worker + stale-lease sweeper + epoch-versioned concurrent Redis rebuild, quota-enforced `/api/v1/chat/completions` (`429` / `409` / `503` / `UNKNOWN` retention), `/api/v1/user/usage`, `/api/v1/user/api-keys/{key_id}/usage`, `/api/v1/admin/quotas/*`, `/api/v1/admin/usage/summary`, and React `/usage` + `/admin/quotas` UI.
> * **Steps 7–8 (Postponed / Planned):** Prometheus/Grafana monitoring (`monitoring_net`), institutional RAG (`Qdrant` + embeddings), Official MCP tool services, and `AVer` integration remain **explicitly postponed**.

---

## Architecture Overview (`Nginx -> FastAPI -> LiteLLM -> Replaceable Backend`)

* **Isolated Docker Networks (`docker-compose.yml`):**
  * `edge_net` (`internal: false`): `frontend` (`127.0.0.1:3001:8080`, Nginx UID `101`), `fastapi` (`127.0.0.1:8000:8000`)
  * `control_net` (`internal: true`): `fastapi`, `postgres`, `redis`
  * `gateway_net` (`internal: true`): `fastapi`, `litellm`, `mock_llm`, `ollama` *(laptop-demo)*
  * `inference_net` (`internal: true`): `litellm`, `vllm` *(Track 3B GPU target only; `fastapi` never joins `inference_net`)*
  * `litellm_db_net` (`internal: true`): `litellm`, `litellm_db`
  * *(Reserved)* `monitoring_net` (`internal: true`): future Step 7/8 monitoring
* **Dual-Identity Gateway & Credential Separation:**
  * **Portal & Admin Auth:** Short-lived HS256 JWT (`Authorization: Bearer <JWT>`) + `HttpOnly` rotating refresh cookie + CSRF; management endpoints (`/api/v1/admin/api-keys*`, `/api/v1/user/api-keys*`) accept JWT only and reject `X-API-Key`.
  * **Inference Gateway (`POST /api/v1/chat/completions`):** Accepts **either** `Authorization: Bearer <JWT>` **or** `X-API-Key: <API_KEY>` (never both — sending both returns HTTP `401 conflicting_credentials`). Resolves `GatewayCallerContext` (`jwt`, `api_key_tier1` service identity, or `api_key_tier2` user identity) before enforcing model permissions and forwarding to LiteLLM.
  * **Internal Service Credentials (never exposed to browser or API-key holders):** `DATABASE_URL` (`vk_app_user`), `LITELLM_GATEWAY_KEY`, `MIGRATION_DATABASE_URL` / `TEST_DATABASE_URL` (`vk_migrator`), `LITELLM_TEST_KEY`, `LITELLM_ADMIN_KEY`, `JWT_SECRET_KEY`, `CSRF_SECRET_KEY`, and `API_KEY_HMAC_SECRET`.
  * **Model Allowlists (No Wildcards):** Laptop allows `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning`, plus optional `vk-demo-qwen35`; production `nvidia` strictly allows only the three `vk-campus-*` aliases at both FastAPI (`ALLOWED_GATEWAY_MODELS`) and LiteLLM.

---

## Quickstart & Validation (WSL2 Ubuntu)

```bash
cp .env.example .env
# Populate required CSPRNG secrets in .env (JWT_SECRET_KEY, CSRF_SECRET_KEY, API_KEY_HMAC_SECRET >=32 bytes, DB/LiteLLM passwords)
# Optional: pull pinned local demo model (qwen3.5:2b)
./scripts/pull-demo-model.sh
# Start laptop (+ optional laptop-demo) stack and run migrations (0001 -> 0003_api_keys)
./scripts/start-laptop.sh --with-demo
./scripts/provision-litellm-keys.sh --laptop
./scripts/start-laptop.sh --with-demo
./scripts/bootstrap-admin.sh

# Validation suites (also inspect docs/VK_STEP5_COMPLETION_REPORT.md for latest verified test scope)
./scripts/validate-step1.sh
./scripts/validate-step2.sh
./scripts/validate-step4.sh
./scripts/backup.sh
```

* **Portal URLs (local loopback):** `http://localhost:3001` (Quota & Usage at `/usage`, Personal API keys at `/keys`, Admin Tier 1/Tier 2 keys at `/admin/api-keys`, Admin Quota Governance at `/admin/quotas`; host port `3000` remains untouched for unrelated `vectorless-grafana`).
* **Latest Verified Validation Snapshot (Step 6 / Phase 6.10):**
  * Full Step 1–6 backend regression suite (`pytest -q` with `TEST_DATABASE_URL` + `LITELLM_TEST_KEY`): `139 passed, 0 failed, 0 skipped` (`test_step6_*` alone: `75 passed in 38.24s`).
  * `./scripts/validate-step1.sh`: `131 passed, 8 skipped` (`8` skipped are `tests/integration/test_llm_gateway.py` when run without `LITELLM_TEST_KEY`).
  * `./scripts/validate-step2.sh`: `139 passed, 0 failed, 0 skipped` (zero leaked secrets or prompts in logs).
  * `./scripts/validate-step4.sh`: `Step 4 validation passed completely` (`[1/8]`–`[8/8]`, including Vitest `3` files / `8` tests, `tsc --noEmit && vite build`, CSP/proxy checks, and `139 passed` backend suite).
  * Complete technical details and acceptance review: [docs/VK_STEP6_FINAL_COMPLETION_REPORT.md](docs/VK_STEP6_FINAL_COMPLETION_REPORT.md).

---

## Canonical Documentation Index

* **Architecture & Operations:** [docs/architecture.md](docs/architecture.md), [docs/database-migrations.md](docs/database-migrations.md), [docs/litellm-gateway.md](docs/litellm-gateway.md), [docs/windows-development.md](docs/windows-development.md), [docs/linux-deployment.md](docs/linux-deployment.md), [docs/troubleshooting.md](docs/troubleshooting.md)
* **Milestone Reports & Audits:** [docs/VK_STEP2_FINAL_AUDIT_REPORT.md](docs/VK_STEP2_FINAL_AUDIT_REPORT.md), [docs/VK_STEP3A_LAPTOP_ACCEPTANCE_REPORT.md](docs/VK_STEP3A_LAPTOP_ACCEPTANCE_REPORT.md), [docs/VK_STEP3B_GPU_DEPLOYMENT_REPORT.md](docs/VK_STEP3B_GPU_DEPLOYMENT_REPORT.md), [docs/VK_STEP4_IMPLEMENTATION_REPORT.md](docs/VK_STEP4_IMPLEMENTATION_REPORT.md), [docs/VK_STEP4_SECURITY_AUDIT.md](docs/VK_STEP4_SECURITY_AUDIT.md), [docs/VK_STEP4_VALIDATION_REPORT.md](docs/VK_STEP4_VALIDATION_REPORT.md), [docs/VK_STEP5_COMPLETION_REPORT.md](docs/VK_STEP5_COMPLETION_REPORT.md), [docs/VK_STEP6_IMPLEMENTATION_NOTES.md](docs/VK_STEP6_IMPLEMENTATION_NOTES.md), [docs/VK_STEP6_FINAL_COMPLETION_REPORT.md](docs/VK_STEP6_FINAL_COMPLETION_REPORT.md)
