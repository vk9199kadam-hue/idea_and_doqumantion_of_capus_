# VK Campus AI — Phase H2: Dynamic Model Registry & Secure LiteLLM Synchronization Report

**Repository:** `D:\Desktop\docker_sateup\idea_and_doqumantion_of_capus_`  
**Project Directory:** `VK-AI-INFRASTRUCTURE`  
**Branch:** `main`  
**Preserved Base HEAD:** `e31799ead625ef6fe625b0700c2bcb0ac60ed868`  
**Current Alembic Head:** `0006_model_registry` (upgraded cleanly from `0005_monitoring_role_grants`)  
**Phase Scope Implemented:** **Phase H2 only** (Dynamic Model Registry, Isolated LiteLLM Synchronization, SSRF & Egress Hardening, Admin Portal UI, and Regression Validation).

---

## 1. Executive Summary

Phase H2 introduces a PostgreSQL-backed dynamic model registry (`model_registry` + immutable append-only `model_registry_audit_logs`), an isolated synchronization operator (`litellm_sync` running `app.sync_models`), connection-time SSRF pinning (`ssrf_guard.py`) plus a hardened outbound HTTP/CONNECT proxy (`llm_egress_proxy`), Admin Management APIs (`/api/v1/admin/models*`), runtime gateway allowlist integration preserving Step 6 in-flight settlement, and an Administrator UI (`/admin/models`).

All Phase H2 security invariants were upheld:
- **FastAPI Credential Boundary:** `fastapi` runtime environment excludes `LITELLM_ADMIN_KEY`, `LITELLM_MASTER_KEY`, and `LITELLM_SALT_KEY` (verified live in container environment).
- **Isolated Sync Operator Boundary:** `litellm_sync` holds `LITELLM_ADMIN_KEY` for `/v1/model/info`, `/model/new`, `/model/delete`, and `/key/update`, and excludes `REDIS_URL`, `REDIS_PASSWORD`, `JWT_SECRET_KEY`, `CSRF_SECRET_KEY`, `API_KEY_HMAC_SECRET`, `LITELLM_GATEWAY_KEY`, `LITELLM_SALT_KEY`, and `MIGRATION_DATABASE_URL` (`SyncOperatorSettings` in `backend/app/sync_models.py`).
- **Dual-Layer SSRF & Egress Defense:** Both FastAPI (`PinnedSsrfNetworkBackend` / `PinnedSsrfAsyncHTTPTransport`) and LiteLLM outbound traffic (`litellm` constrained exclusively to internal Docker networks `gateway_net` + `litellm_db_net` with `HTTP_PROXY`/`HTTPS_PROXY=http://llm_egress_proxy:8098` -> `llm_egress_net`) enforce default-deny CIDR allowlists, port allowlists, single-lookup DNS resolution with direct-IP connection pinning, HTTP redirect rejection (`3xx` blocked), and explicit rejection of loopback (`127.0.0.1`, `[::1]`, IPv4-mapped IPv6), link-local/cloud metadata (`169.254.0.0/16`, `fe80::/10`), multicast, and unapproved destinations.
- **Step 1–7 Compatibility Preserved:** Zero retries (`max_retries: 0` / `num_retries: 0`), `fallbacks: []`, Step 6 quota settlement guarantees (including completing in-flight reservations after mid-flight model deactivation), Step 7 read-only monitoring isolation (`vk_monitoring_user` denied `SELECT` on `model_registry` and `model_registry_audit_logs`), and offline frontend bundles remain intact.

---

## 2. Architecture & Modified/Added Components

### 2.1 Database Schema & Migration (`0006_model_registry`)
- **Created:** [0006_model_registry.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/alembic/versions/0006_model_registry.py), [model_registry.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/models/model_registry.py)
- **Updated:** [__init__.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/models/__init__.py)
- **Tables & Guarantees:**
  - `model_registry`: stores model alias (unique), display name, provider type (`mock_llm`, `ollama`, `docker_vllm`, `external_vllm`), upstream model ID, sanitized `api_base`, environment variable reference `secret_ref` (never raw API keys), token/capability metadata (`context_length`, `max_output_tokens`, `supports_streaming`, `supports_reasoning`, `supports_tools`, `student_allowed`), scope (`campus`, `demo`, `internal`), lifecycle/sync/health tracking (`is_active`, `is_default`, `config_version`, `sync_status`, `synced_config_version`, `litellm_model_id`, `health_status`).
  - Partial unique index `uq_model_registry_active_default_per_scope` enforces at most one active default model per scope.
  - `model_registry_audit_logs`: protected by PostgreSQL PL/pgSQL immutability trigger rejecting `UPDATE` and `DELETE` operations.
  - Least-privilege grants: `vk_app_user` granted `SELECT, INSERT, UPDATE` on `model_registry` and `SELECT, INSERT` on `model_registry_audit_logs`; `PUBLIC` and `vk_monitoring_user` explicitly revoked (`REVOKE ALL`).

### 2.2 SSRF Guard & Outbound Egress Proxy
- **Created:** [ssrf_guard.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/services/ssrf_guard.py), [server.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/llm_egress_proxy/server.py), [Dockerfile](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/llm_egress_proxy/Dockerfile), [test_egress_proxy.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/llm_egress_proxy/test_egress_proxy.py)
- **Updated:** [config.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/core/config.py), [.env.example](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/.env.example)
- **Controls Implemented:**
  - `validate_external_vllm_url` fail-closed default-deny when `EXTERNAL_VLLM_ALLOWED_CIDRS` is empty; rejects userinfo/query/fragment components and disallows plain `http://` unless `EXTERNAL_VLLM_ALLOW_HTTP=true`.
  - `PinnedSsrfNetworkBackend` + `PinnedSsrfAsyncHTTPTransport` resolves DNS at socket connection time, validates all returned IPs against `allowed_networks`, connects TCP directly to the pinned IP, preserves TLS SNI and `Host`, disables HTTP redirects (`follow_redirects=False`), and caps bounded health probes at `<= 3.0s`.
  - `llm_egress_proxy` (`0.0.0.0:8098`, non-root `vkegress`, `read_only: true`, `cap_drop: [ALL]`) attaches to `gateway_net` and `llm_egress_net`, exposing `/_egress_health` for Compose healthchecks and rejecting disallowed HTTP/CONNECT destinations and upstream `3xx` redirects with HTTP `403`.

### 2.3 Isolated LiteLLM Sync Operator & Docker Compose Wiring
- **Created:** [litellm_sync.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/services/litellm_sync.py), [sync_models.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/sync_models.py), [sync-litellm-models.sh](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/scripts/sync-litellm-models.sh)
- **Updated:** [docker-compose.yml](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/docker-compose.yml), [config.yaml](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/litellm/config/config.yaml), [config.nvidia.yaml](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/litellm/config/config.nvidia.yaml), [validate-step4.sh](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/scripts/validate-step4.sh)
- **Behavior:**
  - `STORE_MODEL_IN_DB="True"` and `LITELLM_SALT_KEY` configured on `litellm`, plus `store_model_in_db: true` in both YAML configs alongside preserved `num_retries: 0` and `fallbacks: []`.
  - `reconcile_model_registry_with_litellm` resolves upstream `secret_ref` credentials strictly in memory from process env, registers/updates deployments (`max_retries: 0`), updates `vk-fastapi-gateway` key allowlists via `/key/update`, detects live LiteLLM drift (`ModelSyncStatus.DRIFTED`), scrubs credential substrings (`scrub_sync_error`), and deprovisions deactivated aliases via `/model/delete`.

### 2.4 FastAPI Admin APIs, Gateway Integration & Frontend Admin UI
- **Created:** [admin_models.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/admin_models.py), [model_registry.py (service)](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/services/model_registry.py), [model_registry.py (schemas)](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/schemas/model_registry.py), [modelsApi.ts](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/src/lib/modelsApi.ts), [AdminModelsPage.tsx](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/src/pages/AdminModelsPage.tsx)
- **Updated:** [main.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/main.py), [gateway_auth.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/auth/gateway_auth.py), [chat.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/chat.py), [llm_gateway.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/services/llm_gateway.py), [portal.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/portal.py), [admin.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/admin.py), [admin_api_keys.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/admin_api_keys.py), [user_api_keys.py](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/user_api_keys.py), [api.ts](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/src/types/api.ts), [App.tsx](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/src/App.tsx), [PortalShell.tsx](file:///D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/src/components/PortalShell.tsx)
- **Runtime & UI Details:**
  - Admin endpoints enforce Bearer JWT-only admin authorization (`_require_admin_portal_jwt`, rejecting `X-API-Key`) and `Cache-Control: no-store`.
  - `resolve_callable_models_context` + `filter_caller_models` + `runtime_allowed_models_scope` allow active+synced dynamic models across JWT playground, Tier 1, and Tier 2 API keys while keeping backward compatibility with static `ALLOWED_GATEWAY_MODELS` defaults and blocking unsynced/deactivated aliases for new calls.
  - `/admin/models` provides registration (with `secret_ref`-only guidance), inline edit, activate/deactivate, set default, bounded health check, drift visibility, and per-model/global audit log inspection.

---

## 3. Observed Verification Results

| Check | Outcome | Exact Result / Scope Observed |
|---|---|---|
| Alembic Migration (`vk_migrator`) | **PASS** | `alembic upgrade head` applied `0005_monitoring_role_grants -> 0006_model_registry`; `current` & `heads` = `0006_model_registry (head)` |
| Focused H2 + Migration Pytest (`vk_ai_test`) | **PASS** | **22 passed, 0 failed, 0 skipped** (`test_step_h2_model_registry.py`, `test_step_h2_litellm_sync.py`, `test_step_h2_ssrf_egress.py`, `test_migrations.py`) |
| Full Backend Regression Suite (`vk_ai_test`, with `LITELLM_TEST_KEY` & `POSTGRES_EXPORTER_PASSWORD`) | **PASS** | **280 passed, 0 failed, 0 skipped** (all Steps 1–7, H2, DB monitoring role isolation, and live Step 2 LiteLLM gateway integration tests) |
| Standalone Egress Proxy Unit Tests (`llm_egress_proxy/test_egress_proxy.py`) | **PASS** | **2/2 passed** (`0.064s`) |
| Frontend TypeScript, Vitest & Vite Build | **PASS** | `npx tsc --noEmit` passed; Vitest **5 test files / 12 tests passed** (including `AdminModels.test.tsx`); `vite build` succeeded |
| Live Container Isolation & Egress Bypass Probes | **PASS** | All 16 Compose services running/healthy with zero internal host ports; `fastapi` excludes `LITELLM_ADMIN_KEY`/`LITELLM_MASTER_KEY`/`LITELLM_SALT_KEY`; `litellm_sync` excludes Redis/JWT/CSRF/HMAC/Gateway/Salt/Migrator secrets; inside `litellm`, direct sockets to `8.8.8.8:443` and `169.254.169.254:80` raise `OSError`, and proxy requests via `llm_egress_proxy:8098` return HTTP `403` |
| Live Sync Operator Cycle (`python -m app.sync_models --once`) | **PASS** | Exit code `0` (`checked=0 synced=0 disabled=0 unchanged=0 drifted=0 failed=0 key_updated=False`) |
| Step 1 & Step 2 Validation Scripts | **PASS** | `scripts/validate-step1.sh` (`268 passed, 12 skipped` without exporter/test-key env, rc `0`) and `scripts/validate-step2.sh` (`276 passed, 4 skipped` without exporter env, rc `0`) passed cleanly |
| Step 4 Bash Script Under Windows Git Bash (`scripts/validate-step4.sh`) | **Partial** | Checks `[1/8]`–`[4/8]` passed (`alembic` chain + head `0006_model_registry`, UID `101`, port isolation, offline bundle & headers); check `[5/8]` hit MSYS2/Windows `curl: (23)` on `curl -sSD - -o /dev/null ... | tr | grep -qi` due to early pipe close under `set -euo pipefail`. Direct Python probe against `http://127.0.0.1:3001/api/v1/auth/me` confirmed HTTP `401` and `Cache-Control: no-store`. |

---

## 4. Explicit Limitations & Out-of-Scope Boundaries

- **External Real GPU / Qwen4 Inference Remains Out of Scope:** No external vLLM instance is live on the laptop profile; external vLLM TLS SNI and egress behavior were verified via `PinnedSsrfNetworkBackend` mock/resolver tests, `llm_egress_proxy` unit tests, and live `litellm` container bypass probes.
- **Scope Boundaries Respected:** H3 (SSE streaming and `/v1/*` OpenAI-compatible routes), H4 (production lifecycle installers/backup/restore scripts), Track B1 (RAG/MCP), GPU model downloads, and Git commits/pushes were not started.
