# VK Campus AI — Step 6 Final Completion Report & Technical Audit

**Organization:** VK Organization  
**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Scope:** Phases 6.1–6.10 — Atomic Quota Engine, Durable Usage Ledger, Recovery & React Quota Portal  
**Canonical Git Root:** `D:\Desktop\docker_sateup\idea_and_doqumantion_of_capus_` (`main`)  
**Preserved Git HEAD:** `259a6b98ed6b5208adbf2dcb6d40ef0520ba3c60`  
**Database Migration Head:** `0004_quota_and_usage_ledger`  

---

## 1. Executive Summary

Step 6 implements race-free, centralized token quota enforcement, offline pre-inference token estimation, durable PostgreSQL usage accounting, outbox-driven recovery, concurrency-safe Redis reconstruction, user/admin quota APIs, and React Portal quota visibility on top of Steps 1–5 without compromising existing behavior or baselines.

### Overall Acceptance Verdict: **COMPLETE FOR LAPTOP PROFILE / READY FOR NEXT STAGE (CONDITIONAL ON PRODUCTION GPU BENCHMARKING)**

- **Backend Test Suite (Steps 1–6):** **PASSED** — `139 passed, 0 failed, 0 skipped` (full pytest with `TEST_DATABASE_URL` and `LITELLM_TEST_KEY`), including **`75 passed in 38.24s`** across all 8 Step 6 test modules.
- **Frontend Tests, TypeScript & Build:** **PASSED** — Vitest `3 passed (3)` test files / `8 passed (8)` tests (`App.test.tsx`, `ApiKeys.test.tsx`, `Quotas.test.tsx`), `tsc --noEmit` (`0` errors), and offline `vite build`.
- **Steps 1–5 Regression Scripts:** **PASSED** — `./scripts/validate-step1.sh` (`131 passed, 8 skipped` integration tests by design without `LITELLM_TEST_KEY`), `./scripts/validate-step2.sh` (`139 passed, 0 failed, 0 skipped`), and `./scripts/validate-step4.sh` (`Step 4 validation passed completely`).
- **Live Chrome UI Inspection:** **PARTIAL (`PASSED` on read-only authenticated & unauthenticated inspection; `NOT VERIFIED` on mutating flows / empty personal-key modal / live degraded Redis UI)** — verified read-only in live Chrome on `http://localhost:3001` (`0` console errors, `0` failed requests, `0` external CDN assets) with mutating/write actions intentionally withheld under safety constraints.
- **Hardware-Gated & Deferred Scopes:** Step 3 Track 3B (`vLLM` + `Qwen4-35B-A3B`), monitoring stack (`monitoring_net` / Prometheus / Grafana), RAG (`Qdrant`), MCP services, and `AVer` remain **DEFERRED**. Production deployment readiness requires completing the Step 3B.1 server audit and benchmarking actual `Qwen4-35B-A3B` throughput against configurable starting quotas.

---

## 2. Phase 6.1–6.10 Completion Table

| Phase | Purpose | Important Files | Verification Status | Known Limitations |
|---|---|---|---|---|
| **6.1** | Deployment safety ceilings, configurable defaults, strict startup validation | [config.py](../backend/app/core/config.py), [.env.example](../.env.example), [main.py](../backend/app/main.py) | **PASSED** (`test_step6_config.py`) | Numerical limits are configurable starting baselines, not GPU-benchmarked production caps. |
| **6.2** | Quota policies, request lifecycle, immutable ledger & outbox schema (`0004`) | [quotas.py](../backend/app/models/quotas.py), [0004_quota_and_usage_ledger.py](../backend/alembic/versions/0004_quota_and_usage_ledger.py) | **PASSED** (`test_step6_quota_db.py`) | Immutability trigger blocks `vk_app_user` `UPDATE`/`DELETE`/`TRUNCATE` on `usage_ledger_events`. |
| **6.3** | Offline token estimator, policy resolver & atomic Redis Lua reserve/settle | [token_estimator.py](../backend/app/services/token_estimator.py), [quota_policy.py](../backend/app/services/quota_policy.py), [quota_engine.py](../backend/app/services/quota_engine.py) | **PASSED** (`test_step6_token_estimator.py`, `test_step6_quota_engine.py`) | `tokenizers` assets not yet bundled in Docker image; uses worst-case UTF-8 byte fallback; rejects multimodal/tool payloads. |
| **6.4** | Durable request transitions, outbox worker, stale-lease sweeper & epoch rebuild | [quota_recovery.py](../backend/app/services/quota_recovery.py), [main.py](../backend/app/main.py) | **PASSED** (`test_step6_quota_recovery.py`) | `UNKNOWN` requests require operational verification/settlement; never auto-refunded. |
| **6.5** | Gateway missing-usage rejection & quota-enforced `/api/v1/chat/completions` | [llm_gateway.py](../backend/app/services/llm_gateway.py), [chat.py](../backend/app/api/chat.py) | **PASSED** (`test_step6_chat_quotas.py`) | Non-streaming JSON gateway path implemented; streaming SSE usage accounting not enabled in `GatewayChatRequest`. |
| **6.6** | User usage, key usage, portal overview status, admin policies & analytics APIs | [schemas/quotas.py](../backend/app/schemas/quotas.py), [usage.py](../backend/app/api/usage.py), [admin_quotas.py](../backend/app/api/admin_quotas.py), [portal.py](../backend/app/api/portal.py) | **PASSED** (`test_step6_usage_and_admin_apis.py`) | User ledger totals aggregate UTC `usage_ledger_events` for the current month/day. |
| **6.7** | Concurrency races, PG outage recovery, epoch safety & log redaction audit | [test_step6_security_concurrency_audit.py](../backend/tests/test_step6_security_concurrency_audit.py) | **PASSED** (`test_step6_security_concurrency_audit.py`) | Validated on local WSL2 Docker engine with mocked/deterministic inference timing. |
| **6.8** | Offline React Quota & Usage UI, key shared-budget modal & Admin Governance | [UsagePage.tsx](../frontend/src/pages/UsagePage.tsx), [AdminQuotasPage.tsx](../frontend/src/pages/AdminQuotasPage.tsx), [DashboardPage.tsx](../frontend/src/pages/DashboardPage.tsx), [UserApiKeysPage.tsx](../frontend/src/pages/UserApiKeysPage.tsx), [quotasApi.ts](../frontend/src/lib/quotasApi.ts), [Quotas.test.tsx](../frontend/src/test/Quotas.test.tsx) | **PASSED** (Vitest + `tsc` + Vite build) | Standalone `429` countdown banner in `PlaygroundPage.tsx` omitted in favor of `/usage`, `/keys` modal, Dashboard headroom & standard API error display; 2 form fields on `/admin/quotas` emit DevTools `id`/`name` informational notice. |
| **6.9** | Full Steps 1–6 backend, frontend & validation regression | `validate-step1.sh`, `validate-step2.sh`, `validate-step4.sh`, `pytest`, `npm test` | **PASSED** | `validate-step3.sh` omitted live Ollama stop/cold-load check to preserve container state (`test_track3a_contracts.py` passed `4/4`). |
| **6.10** | Final technical documentation, live read-only Chrome audit & release review | [VK_STEP6_FINAL_COMPLETION_REPORT.md](VK_STEP6_FINAL_COMPLETION_REPORT.md), [VK_STEP6_IMPLEMENTATION_NOTES.md](VK_STEP6_IMPLEMENTATION_NOTES.md), [README.md](../README.md) | **PASSED** | Live browser write flows, live Tier 2 key usage modal (no personal keys pre-seeded), and live degraded Redis banner `NOT VERIFIED` in browser. |

---

## 3. Step 6 System Architecture

### Complete Request Lifecycle

```text
Client (Browser Portal / Tier 1 Service / Tier 2 Script)
  │
  ▼  (http://127.0.0.1:3001 on edge_net)
Nginx Reverse Proxy (frontend/nginx.conf, UID 101)
  │  • Serves bundled React + TypeScript SPA + local fonts (CSP: default-src 'self')
  │  • Proxies /api/* -> http://fastapi:8000 (proxy_read_timeout 300s)
  ▼
FastAPI Control Plane (127.0.0.1:8000, edge_net + control_net + gateway_net)
  │  1. Authentication & Authorization:
  │     • Exclusive Bearer <JWT> OR X-API-Key: <API_KEY> (401 conflicting_credentials if both)
  │     • Enforces active/unlocked user, must_change_password (JWT), model allowlist RBAC
  │  2. Quota Engine (Single Authoritative Enforcement Layer):
  │     • Resolves ordered scopes via resolve_caller_quota_scopes()
  │     • Offline input token estimation + effective_max_output_tokens clamp (token_estimator.py)
  │     • Inserts durable CREATED row in PostgreSQL inference_requests (409 on duplicate request_id)
  │     • Executes atomic Redis Lua multi-scope reserve (_RESERVE_QUOTA_LUA)
  │     • Rejects 429 (without calling LiteLLM) or 503 quota_backend_unavailable (fail-closed)
  │     • Advances inference_requests: RESERVED -> INFERENCE_RUNNING
  ▼  (Authorization: Bearer $LITELLM_GATEWAY_KEY over internal gateway_net)
LiteLLM Gateway (litellm:4000, gateway_net + litellm_db_net [+ inference_net])
  │  • Exclusive internal model router (num_retries: 0, fallbacks: [])
  │  • Isolated gateway PostgreSQL (litellm_db); holds NO campus user/tier quota state
  ▼
Replaceable Inference Backend
  ├── mock_llm:8001 (gateway_net, --profile laptop: vk-campus-default/fast/reasoning)
  ├── ollama:11434 (gateway_net, optional --profile laptop-demo: vk-demo-qwen35 -> qwen3.5:2b)
  └── vllm (inference_net only, future hardware-gated --profile nvidia -> Qwen4-35B-A3B)
```

### Component Responsibilities & Scope Separation
- **FastAPI Control Plane:** Owns authentication, RBAC, offline estimation, policy resolution, Redis reservations, PostgreSQL request state/ledger/outbox commits, recovery workers, and user/admin quota APIs.
- **LiteLLM Gateway:** Internal-only proxy (`gateway_net`) routing normalized requests with clamped `max_tokens` to `mock_llm` or `ollama` (and future `vLLM`). Never receives user JWTs or Tier 1/Tier 2 secrets.
- **PostgreSQL (`vk_ai_db` on `control_net`):** Authoritative source of truth for `quota_policies`, `inference_requests`, immutable `usage_ledger_events`, and `quota_outbox_events`.
- **Redis (`control_net`):** Sub-millisecond sliding-window RPM/TPM and daily/monthly reservation engine using atomic single-threaded Lua execution, leases, and versioned epochs.
- **Caller Scope Isolation:**
  - `api_key_tier1`: `[key:{api_key_id}]` (`caller_kind="service"`, `service_name` non-null, `user_id=NULL`).
  - `api_key_tier2`: `[key:{api_key_id}, user:{owner_user_id}]` — **both** scopes checked and billed atomically in one Lua script so creating multiple personal keys cannot bypass owner limits.
  - `jwt` (Portal Playground): `[user:{user_id}]` — shares the exact `user:{user_id}` budget with that user's Tier 2 keys.
- **Backend Interaction (`mock_llm` & `ollama`):** Both return OpenAI-style `usage` (`prompt_tokens`, `completion_tokens`, optional `reasoning_tokens`). `llm_gateway.py` rejects `200 OK` responses missing valid non-negative integer `prompt_tokens` or `completion_tokens` with `GatewayError(502, ambiguous_upstream_outcome=True)`, causing `chat.py` to retain the reservation as `UNKNOWN` rather than silently settling `0` tokens.

---

## 4. Quota Policies & Enforcement Contract

### Verified Configurable Starting Defaults & Deployment Ceilings ([config.py](../backend/app/core/config.py))

All values below were verified directly against `Settings` in [config.py](../backend/app/core/config.py#L207-L255):

| Policy Scope | RPM | TPM | Daily Tokens | Monthly Tokens | Max Output | Notes |
|---|---:|---:|---:|---:|---:|---|
| **Tier 1 (`quota_tier1_default_*`)** | 600 | 300,000 | 2,000,000 | 30,000,000 | 4,096 | Institutional server apps (`service_name`) |
| **Tier 2 (`quota_tier2_default_*`)** | 10 | 15,000 | 50,000 | 500,000 | 1,024 | Also constrained by owner `user:{id}` scope |
| **Student (`quota_role_student_*`)** | 20 | 20,000 | 50,000 | 500,000 | 1,024 | Shared across JWT Playground + Tier 2 keys |
| **Teacher (`quota_role_teacher_*`)** | 60 | 60,000 | 200,000 | 2,000,000 | 2,048 | Shared across JWT Playground + Tier 2 keys |
| **Admin (`quota_role_admin_*`)** | 120 | 120,000 | 500,000 | 5,000,000 | 4,096 | Shared across JWT Playground + Tier 2 keys |
| **Deployment Ceiling (`STEP6_CEILING_MAX_*`)** | **1,000** | **1,000,000** | **10,000,000** | **100,000,000** | **8,192** | Hard upper bound validated at startup & API mutations |

> **Capacity Disclaimer:** These figures are **configurable starting baselines** (`env`/`.env.example`/`quota_policies`), not guaranteed production GPU capacity. Final campus limits must be tuned after benchmarking `Qwen4-35B-A3B` concurrency during Step 3 Track 3B.

### Enforcement Rules
- **RPM (`quota:rpm:{scope}`):** 60-second sliding `ZSET` keyed by `request_id`; fails with `429 rate_limit_exceeded` (`dimension="rpm"`). Preserved on upstream failures (requests still count toward rate limits).
- **TPM (`quota:tpm:{scope}` + `quota:tpm_tokens:{scope}` + `quota:tpm_sum:{scope}`):** 60-second sliding window reserving `estimated_input_tokens + effective_max_output_tokens`, then adjusting by `actual_total_tokens - reserved_total_tokens` (clamped `>= 0`).
- **Daily & Monthly Budgets + UTC Rollover:** Keyed strictly in UTC via `utc_quota_period()` (`YYYY-MM-DD` with `48h` TTL; `YYYY-MM` with `35d` TTL). UTC day resets at `00:00:00Z` next day; UTC month resets at `00:00:00Z` on the 1st of the next month.
- **Max Output Clamping:** `effective_max_output_tokens = min(requested_max_or_default, min_scope_max_output_tokens, STEP6_CEILING_MAX_OUTPUT_TOKENS)` forwarded as `payload["max_tokens"]` to LiteLLM.
- **Reservation, Settlement & Refund Behavior:**
  - **Pre-inference / clean upstream failure (`FAILED` — e.g. `ConnectError`, `503 gateway_unavailable`, upstream `400 invalid_model`, stale `RESERVED` lease):** Records `0`-token `UsageLedgerEvent(outcome='failed')` and refunds `reserved_total_tokens` across TPM/daily/monthly (preserving RPM).
  - **Completed (`COMPLETED`):** Bills `total_tokens = actual_input_tokens + actual_output_tokens` (`reasoning_tokens` stored separately, never added twice); if `actual_total > reserved_total`, the full overage delta is added cleanly to Redis and PostgreSQL.
  - **Ambiguous Post-Transmission (`UNKNOWN` — e.g. `504 gateway_timeout`, mid-request `NetworkError`, missing/invalid `usage` on `200 OK`, expired `INFERENCE_RUNNING` worker lease):** Emits `quota_unknown_request_detected` audit log and **retains the full reservation in Redis** without automatic refund.

### Quota Rejection Contract (HTTP `429`) & Telemetry Headers
```json
{
  "error": {
    "type": "rate_limit_exceeded",
    "message": "Request rate limit (RPM) exceeded for scope '...'.",
    "scope": "user:<uuid>",
    "dimension": "rpm",
    "limit": 20,
    "used": 20,
    "remaining": 0,
    "reset_at": "2026-12-15T12:01:00+00:00",
    "retry_after_seconds": 42,
    "request_id": "..."
  }
}
```
- `error.type`: `"rate_limit_exceeded"` (`rpm` / `tpm`) or `"token_limit_exceeded"` (`daily_tokens` / `monthly_tokens` / `max_output_tokens`).
- **Headers (on `429` and `200` chat responses via `build_quota_headers_from_snapshots()`):** `X-Request-ID`, `X-RateLimit-Scope`, `X-RateLimit-Limit-RPM`, `X-RateLimit-Remaining-RPM`, `X-RateLimit-Limit-TPM`, `X-RateLimit-Remaining-TPM`, `X-Quota-Daily-Limit`, `X-Quota-Daily-Remaining`, `X-Quota-Monthly-Limit`, `X-Quota-Monthly-Remaining`, plus `Retry-After` on `429`/`503`.

---

## 5. Database & Redis Implementation (`0004_quota_and_usage_ledger`)

### PostgreSQL Tables & Least-Privilege Grants (`vk_app_user`)

| Table | `vk_app_user` Grants | Triggers & Key Constraints |
|---|---|---|
| `quota_policies` | `SELECT, INSERT, UPDATE, DELETE` | `uq_quota_policies_scope_key`; `ck_quota_policies_scope_target` enforces role/tier/user/api_key invariants; `monthly >= daily`; bounded `<= 1,000,000` RPM / `100,000,000,000` monthly / `32,768` output. |
| `inference_requests` | `SELECT, INSERT, UPDATE` (`DELETE`/`TRUNCATE` revoked) | `uq_inference_requests_request_id`; `enforce_inference_request_transition()` PL/pgSQL trigger enforces valid transitions: `CREATED -> {RESERVED, REJECTED_QUOTA, FAILED}`, `RESERVED -> {INFERENCE_RUNNING, FAILED, UNKNOWN}`, `INFERENCE_RUNNING -> {COMPLETED, FAILED, UNKNOWN}`, `UNKNOWN -> {COMPLETED, FAILED}`; `COMPLETED`/`FAILED`/`REJECTED_QUOTA` are terminal. |
| `usage_ledger_events` | `SELECT, INSERT` (`UPDATE`/`DELETE`/`TRUNCATE` revoked) | `uq_usage_ledger_events_request_id`, `uq_usage_ledger_events_inference_request_id`; `prevent_usage_ledger_mutation()` trigger blocks `UPDATE`/`DELETE`/`TRUNCATE` for all DB roles; `ck_usage_ledger_events_total_no_double_count` enforces `total_tokens = input_tokens + output_tokens`. |
| `quota_outbox_events` | `SELECT, INSERT, UPDATE` (`DELETE`/`TRUNCATE` revoked) | `uq_quota_outbox_events_event_id`, `uq_quota_outbox_events_req_type` `(request_id, event_type)`; partial/composite retry index `ix_quota_outbox_events_status_retry`. |

### Transactional Outbox, Stale Sweeper & Epoch-Versioned Redis Rebuild
- **Transactional Settlement:** On completion or zero-token failure, `inference_requests` update, `usage_ledger_events` insert, and `quota_outbox_events` (`status='pending'`) insert commit in **one PostgreSQL transaction**, then `apply_outbox_event_to_redis()` applies the delta best-effort inline.
- **Outbox Worker (`QuotaBackgroundWorkers`):** Polls `pending` events using `FOR UPDATE SKIP LOCKED`; failures compute exponential backoff `min(retry_max, retry_base * 2^(attempt - 1))` and transition to `dead_letter` after `quota_outbox_max_attempts` (`10`).
- **Stale Lease Sweeper:** Rows past `lease_expires_at` (`quota_reservation_lease_seconds=300`):
  - `CREATED` / `RESERVED` -> confirmed pre-inference expiry (`FAILED` + `0`-token ledger + refund outbox with `allow_expired_recovery=True`).
  - `INFERENCE_RUNNING` -> ambiguous worker crash (`UNKNOWN` + `quota_unknown_request_detected` audit log + reservation retained).
- **Redis Key Schema (prefix `ns` = `"quota"`):**
  - `quota:epoch` (monotonic integer, starts `1`), `quota:reconcile:lock`, `quota:rebuild:active`, `quota:rebuild:id`, `quota:rebuild:seq`, `quota:rebuild:journal:{epoch}`
  - `quota:res:{request_id}` (hash holding `status`, `epoch`, `orig_epoch`, reserved breakdown, `quota_day`, `quota_month`, `lease_expires_ms`, `scopes`, `settled_outcome`, `actual_total`)
  - `quota:rpm:{scope}`, `quota:tpm:{scope}`, `quota:tpm_tokens:{scope}`, `quota:tpm_sum:{scope}`, `quota:daily:{scope}:{YYYY-MM-DD}`, `quota:monthly:{scope}:{YYYY-MM}`
- **Concurrency-Safe Rebuild (`rebuild_redis_quotas_from_postgres()`):**
  1. Acquires `quota:reconcile:lock` (`SET NX PX`) with owner token.
  2. Executes `_BEGIN_REBUILD_LUA`, incrementing `quota:rebuild:seq` -> `target_epoch` and enabling `{ns}:rebuild:active = "1"` so concurrent `_RESERVE_QUOTA_LUA` and `_SETTLE_QUOTA_LUA` calls append live deltas into `quota:rebuild:journal:{target_epoch}`.
  3. Reads a consistent PostgreSQL snapshot of `usage_ledger_events` (current UTC day/month) + active/UNKNOWN `inference_requests` into `{ns}:shadow:{target_epoch}:*`.
  4. Runs single-threaded `_FINALIZE_REBUILD_LUA` to replay journal entries not yet counted in `snap_settled`, stamp live `RESERVED` keys with `orig_epoch` + `target_epoch`, atomically swap live keys, switch `quota:epoch = target_epoch`, and mark snapshot-counted pending outbox rows `published` (`reconciled_by_snapshot`). Any old worker settling with a pre-rebuild epoch (without matching `orig_epoch`) is rejected with `EPOCH_MISMATCH`.

---

## 6. Implemented FastAPI Routes Summary

| Method & Path | Auth Required | RBAC / Permissions | Behavior & Responses |
|---|---|---|---|
| `POST /api/v1/chat/completions` | `Bearer <JWT>` **or** `X-API-Key` | Authenticated active user or Tier 1/Tier 2 key; model RBAC | Pre-reserve auth/model checks -> offline estimate -> PG `CREATED` (`409 duplicate_request_id`) -> atomic Redis reserve (`429 rate_limit_exceeded` / `token_limit_exceeded` or `503 quota_backend_unavailable`) -> `INFERENCE_RUNNING` -> LiteLLM (`max_tokens` clamped) -> PG/Redis settle (`200` with quota headers; `503`/`400` zero-token refund; `504`/`502`/missing-usage `UNKNOWN`). |
| `GET /api/v1/portal/overview` | `Bearer <JWT>` | `student`, `teacher`, `admin` | Returns existing Step 4/5 fields plus live `quota_engine_status` (`"active"` / `"degraded"`) and `quota_summary`. |
| `GET /api/v1/user/usage` | `Bearer <JWT>` only (`401` on `X-API-Key`) | `student`, `teacher`, `admin` | `Cache-Control: no-store`. Returns `UserUsageSummaryResponse`: `quota_engine_status`, live `user_scope` (RPM/TPM/daily/monthly used & remaining, `max_output_tokens`, resets), and durable today/month ledger sums. |
| `GET /api/v1/user/api-keys/{key_id}/usage` | `Bearer <JWT>` only | Owner of Tier 2 key (`404` for non-owners or Tier 1 keys) | `Cache-Control: no-store`. Returns `key_scope`, `owner_user_scope`, `shared_user_budget_note`, and key ledger sums. Zero `key_hash` or raw secrets. |
| `GET /api/v1/admin/quotas/policies` | `Bearer <JWT>` only | `admin` (`403` otherwise) | Paginated DB policies (`scope_type`, `scope_key`, `is_enabled`, `page`, `page_size`) + `configurable_defaults` + `safety_ceilings`. |
| `PUT /api/v1/admin/quotas/policies/role/{role_name}` | `Bearer <JWT>` only | `admin` | Upserts `role_default` (`student`/`teacher`/`admin`), enforces `STEP6_CEILING_MAX_*` (`422 quota_ceiling_exceeded`), audits `quota_policy_created`/`updated`. |
| `PUT /api/v1/admin/quotas/users/{user_id}` | `Bearer <JWT>` only | `admin` | Verifies user (`404 user_not_found`), enforces ceilings, upserts `user_override`, audits `quota_user_override_updated`. |
| `DELETE /api/v1/admin/quotas/users/{user_id}` | `Bearer <JWT>` only | `admin` | Removes `user_override` (`404 quota_policy_not_found` if absent), audits `quota_policy_deleted`. |
| `PUT /api/v1/admin/quotas/api-keys/{key_id}` | `Bearer <JWT>` only | `admin` | Verifies key (`404 api_key_not_found`), enforces ceilings, upserts `api_key_override`, audits `quota_api_key_override_updated`. |
| `DELETE /api/v1/admin/quotas/api-keys/{key_id}` | `Bearer <JWT>` only | `admin` | Removes `api_key_override` (`404` if absent), audits `quota_policy_deleted`. |
| `GET /api/v1/admin/usage/summary` | `Bearer <JWT>` only | `admin` | Filtered (`quota_month`, `quota_day`, `auth_method`, `caller_kind`, `service_name`, `user_id`, `api_key_id`, `model`) and grouped (`caller`, `model`, `service`, `user`) ledger summary + grand `totals`. |
| `POST /api/v1/admin/quotas/reconcile` | `Bearer <JWT>` only | `admin` | Audits `quota_reconciliation_requested`, executes `rebuild_redis_quotas_from_postgres()`, handles busy lock (`409 reconciliation_in_progress`) and Redis down (`503 quota_backend_unavailable`). |

---

## 7. Frontend React + TypeScript Portal Summary (Phase 6.8)

- **Navigation & Access Control ([PortalShell.tsx](../frontend/src/components/PortalShell.tsx), [App.tsx](../frontend/src/App.tsx)):**
  - Added `/usage` (`Quota & Usage`) for all signed-in roles and `/admin/quotas` (`Quota Governance`) inside `<RequireRole role="admin">` so non-admins are redirected away and admin links stay hidden.
- **User Quota Visibility ([DashboardPage.tsx](../frontend/src/pages/DashboardPage.tsx), [UsagePage.tsx](../frontend/src/pages/UsagePage.tsx), [UserApiKeysPage.tsx](../frontend/src/pages/UserApiKeysPage.tsx)):**
  - Overview renders live RPM/TPM/Daily/Max Output headroom or an explicit `Quota Engine Status: Degraded` notice.
  - `/usage` displays RPM, TPM, daily, and monthly bars, reset timestamps, `max_output_tokens`, `policy_source`, and PostgreSQL ledger input/output/reasoning breakdown. When `quota_engine_status !== "active"`, live counters display `"Live counter unavailable"` instead of presenting missing values as `0`.
  - `/keys` adds a `Usage` button & modal (`GET /api/v1/user/api-keys/{key_id}/usage`) rendering key limits alongside the shared owner-user budget without displaying `key_hash` or raw keys.
- **Admin Quota Governance ([AdminQuotasPage.tsx](../frontend/src/pages/AdminQuotasPage.tsx)):**
  - Displays backend-loaded deployment ceilings & configurable defaults (zero hardcoded quota caps), configures role defaults + user/API-key overrides, deletes overrides, queries campus usage summaries, and gates Redis-from-PostgreSQL rebuild behind an explicit confirmation step (`Confirm Rebuild`).
- **Offline Assets & Auth:** Uses existing in-memory JWT + `HttpOnly` refresh + HMAC CSRF (`apiClient.ts`) with locally bundled fonts/assets and zero external CDNs.

---

## 8. Operations & Troubleshooting Guide

- **Start / Stop Laptop Stack:**
  - Start base (`mock_llm`): `./scripts/start-laptop.sh` (or `--with-demo` to include Ollama `qwen3.5:2b`).
  - Safe stop (preserves all volumes & DBs): `./scripts/stop-laptop.sh`.
- **Health & Migration Status:**
  - Container status: `docker compose --profile laptop ps`
  - FastAPI readiness: `GET http://127.0.0.1:8000/health/ready` (`postgres`, `redis`, `litellm`)
  - Alembic head (migration env only): `docker compose --profile laptop exec -T -e MIGRATION_DATABASE_URL=... fastapi alembic current`
- **Handling Redis Unavailability:**
  - Inference requests fail closed (`HTTP 503 quota_backend_unavailable`) while `QUOTA_FAIL_CLOSED=true`.
  - Completed inference requests whose PG ledger committed cleanly persist pending rows in `quota_outbox_events`; `QuotaBackgroundWorkers` automatically applies them with exponential backoff once Redis returns, and `POST /api/v1/admin/quotas/reconcile` (or Admin Portal `/admin/quotas` -> Reconcile Redis) triggers a full concurrency-safe epoch rebuild from PostgreSQL.
- **Handling PostgreSQL Interruptions & Stale Leases:**
  - `QuotaBackgroundWorkers` periodically calls `sweep_stale_inference_requests()`: expired `CREATED`/`RESERVED` rows are cleanly refunded (`FAILED` + `0`-token ledger), whereas expired `INFERENCE_RUNNING` rows are isolated as `UNKNOWN` and logged (`quota_unknown_request_detected`).
- **Diagnosing `429` vs `503`:**
  - `429`: Inspect `error.type` (`rate_limit_exceeded` vs `token_limit_exceeded`), `error.scope` (`user:...` vs `key:...`), `error.dimension`, `Retry-After`, and `X-Quota-*` headers.
  - `503 quota_backend_unavailable`: Inspect `redis` container health (`docker compose --profile laptop ps`) and `fastapi` logs.
- **Prohibited / Destructive Operations (Never Run Without Explicit Separate Authorization):**
  - `docker compose down -v`, `docker volume rm`, `docker system prune`, `alembic downgrade`, `DROP TABLE`, or `redis-cli FLUSHDB` / `FLUSHALL` on live persistent volumes.

---

## 9. Complete Verification Evidence

*(All checks listed below were executed after all Phase 6.1–6.10 codebase and documentation changes.)*

| Check / Command | Status | Observed Counts & Notes |
|---|---|---|
| **Full Backend Pytest (`pytest -v` with `TEST_DATABASE_URL` + `LITELLM_TEST_KEY`)** | **PASSED** | **`139 passed, 0 failed, 0 skipped`** across all Steps 1–6 modules (covering all 8 `test_step6_*.py` files: `test_step6_config.py`, `test_step6_quota_db.py`, `test_step6_token_estimator.py`, `test_step6_quota_engine.py`, `test_step6_quota_recovery.py`, `test_step6_chat_quotas.py`, `test_step6_usage_and_admin_apis.py`, `test_step6_security_concurrency_audit.py` + all Steps 1–5 & Track 3A tests). |
| **Phase 6 Only Pytest (`pytest -v tests/test_step6_*.py`)** | **PASSED** | **`75 passed in 38.24s`** (0 failed, 0 skipped) across all 8 Step 6 modules. |
| **Frontend Vitest (`npm test`)** | **PASSED** | **`3 passed (3)` files / `8 passed (8)` tests** (`App.test.tsx`: 3, `Quotas.test.tsx`: 3, `ApiKeys.test.tsx`: 2). |
| **Frontend TypeScript & Build (`npm run build`)** | **PASSED** | `tsc --noEmit` (`0` errors) + `vite build` clean local bundle (`dist/index.html` + hashed local assets). |
| **`./scripts/validate-step1.sh`** | **PASSED** | `131 passed, 8 skipped` (`8` skipped are `tests/integration/test_llm_gateway.py` by design because Step 1 runs without `LITELLM_TEST_KEY`; those 8 pass in Step 2 & full pytest). |
| **`./scripts/validate-step2.sh`** | **PASSED** | `139 passed, 0 failed, 0 skipped`; log hygiene confirmed zero leaked keys or prompts. |
| **`./scripts/validate-step4.sh`** | **PASSED** | `[1/8]`–`[8/8]` passed completely, including Nginx CSP/`no-store`/CDN checks, frontend Vitest/build, nested Step 1 & Step 2, and Docker log secret/canary scan. |
| **`./scripts/validate-step3.sh`** | **NOT RUN STANDALONE (CONTAINS CONTAINER STOP/COLD-LOAD)** | Avoided stopping/restarting `ollama` to preserve live container state and avoid known laptop HDD cold-load timeouts; `ollama` container is `Up (healthy)` and `test_track3a_contracts.py` passed `4/4` inside the full suite. |
| **Live Browser Inspection (`http://localhost:3001`, Read-Only)** | **PARTIAL (`PASSED` read-only / `NOT VERIFIED` writes)** | Inspected `/login`, `/usage`/`/admin/quotas` unauthenticated redirects, authenticated Admin `/`, `/usage`, `/keys`, `/admin/quotas` (`Policies & Overrides`, `Campus Usage`, `Reconcile Redis` confirmation prompt), desktop (`1280x800`) + mobile (`390x844`) layouts, CSP/`no-store` headers, offline assets (`0` external CDNs), `0` console errors, `0` failed requests. Live Tier 2 `Usage` modal (`api_keys=0`), write mutations, degraded Redis banner, and non-admin route denial in live Chrome are **NOT VERIFIED** due to strict read-only inspection constraints (covered in automated Vitest & backend suites). |

---

## 10. Infrastructure, Volume, Network & Git State

- **8 Healthy Containers:** `vk-ai-infrastructure-fastapi-1`, `vk-ai-infrastructure-frontend-1`, `vk-ai-infrastructure-litellm-1`, `vk-ai-infrastructure-litellm_db-1`, `vk-ai-infrastructure-mock_llm-1`, `vk-ai-infrastructure-ollama-1`, `vk-ai-infrastructure-postgres-1`, `vk-ai-infrastructure-redis-1`.
- **4 Persistent Volumes Preserved:** `vk-ai-infrastructure_vk_pg_data`, `vk-ai-infrastructure_vk_redis_data`, `vk-ai-infrastructure_vk_litellm_pg_data`, `vk-ai-infrastructure_vk_ollama_data`.
- **Docker Networks:** `vk-ai-infrastructure_edge_net` (`internal: false`), `vk-ai-infrastructure_control_net` (`internal: true`), `vk-ai-infrastructure_gateway_net` (`internal: true`), `vk-ai-infrastructure_litellm_db_net` (`internal: true`).
- **PostgreSQL & Alembic:** `alembic current` == `0004_quota_and_usage_ledger (head)`; zero schema drift.
- **Git Verification:** Canonical root `D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_`, branch `main`, preserved `HEAD` `259a6b98ed6b5208adbf2dcb6d40ef0520ba3c60` (no commits, pushes, resets, or history rewrites executed); obsolete `D:\Desktop\docker_sateup\VK-AI-INFRASTRUCTURE\` untouched.

---

## 11. Known Limitations, Risks & Deferred Work

1. **Offline Tokenizer Assets Not Packaged Yet:** `tokenizers` / model tokenizer JSON files are not bundled in `backend/requirements.txt` or runtime image; `estimate_chat_tokens_offline()` uses `conservative_utf8_byte_fallback`, which guarantees worst-case non-underestimation for UTF-8 prompts cleanly at the cost of higher pre-inference headroom reservations on verbose prompts until `Qwen4-35B-A3B` tokenizer assets are packaged in Track 3B. Multimodal and `tool_calls`/`function_call` chat payloads are explicitly rejected (`400 unsupported_message_format`).
2. **Non-Streaming Gateway Settlement Only:** Current `GatewayChatRequest` supports synchronous non-streaming `/v1/chat/completions` (`stream` not exposed). Future streaming support must preserve `stream_options: {"include_usage": true}` reconciliation.
3. **Live Hardware Production Dependency (Track 3B):** Step 6 defaults and concurrency behavior are validated against `mock_llm` on a Windows 11 + WSL2 laptop; live GPU capacity, `vLLM` continuous batching, and exact `Qwen4-35B-A3B` quotas remain **DEFERRED** to the college Ubuntu GPU server audit (`VK_STEP3B_HARDWARE_APPROVED=true`).
4. **Live Browser Interactive Coverage Gaps:** Write mutations (policy saves, key creation -> Tier 2 Usage modal, confirmation of Redis rebuild) and live Redis outage banner were verified in automated Vitest/FastAPI suites rather than triggered destructively in the live Chrome session.
5. **Minor Accessibility Form Diagnostic:** Live Chrome DevTools noted 2 filter `<select>` / `<input>` form elements on `/admin/quotas` (`scopeFilter` / inputs) without explicit `id`/`name` attributes (`0` errors, informational DevTools hint only).
6. **Deferred Platform Steps:** Monitoring stack (`monitoring_net`, Prometheus, Grafana, exporters), RAG (`Qdrant` + embeddings), MCP tool services, and `AVer` remain outside Step 6 and are **DEFERRED** to their dedicated future phases.

---

## 12. Final Acceptance Decision

All ten Phase 6.1–6.10 deliverables pass automated verification against the live laptop stack with zero critical/high/medium security or accounting defects identified, zero secret/prompt leakage, and full Steps 1–5 regression compatibility.

**Step 6 Status: ACCEPTED & COMPLETE (Pending explicit user authorization to commit/checkpoint or proceed to the next stage).**
