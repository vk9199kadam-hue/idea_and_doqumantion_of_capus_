# VK Campus AI — Step 5 Completion Report & Final Technical Documentation

**Organization:** VK Organization  
**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Scope:** Phase 5.10 — Final Technical Documentation & Project Completion Report (Steps 1–5)  
**Canonical Repository Root:** `D:\Desktop\docker_sateup\idea_and_doqumantion_of_capus_` (`main`)  
**Preserved Git HEAD:** `259a6b98ed6b5208adbf2dcb6d40ef0520ba3c60`  
**Database Migration Head:** `0003_api_keys`  

> **Scope Boundary Notice:** Step 5 completes centralized Tier 1 (campus service) and Tier 2 (personal developer) API-key lifecycle management, HMAC-SHA256 storage, dual-identity gateway authentication, atomic Redis brute-force throttling, sanitized append-only auditing, and React portal UI. Token/RPM/TPM/budget quota enforcement (Step 6), RAG, MCP, Prometheus/Grafana monitoring stack deployment, and hardware-gated NVIDIA `vLLM` + `Qwen4-35B-A3B` execution (Step 3 Track 3B) remain postponed/outside Step 5.

---

## 1. Executive Summary & Project Concept

**VK Campus AI** is a private, on-premises institutional AI infrastructure control plane designed for **VK Organization**. Rather than distributing shared vendor or gateway credentials to students, faculty applications, or campus services, all browser portal sessions and programmatic API callers authenticate into a hardened **FastAPI Control Plane**, which enforces identity, role permissions, model allowlists, brute-force protection, and audit logging before forwarding approved inference requests across isolated Docker networks to an internal **LiteLLM Gateway** and replaceable backend engines.

### Verified Completion Status Across Steps 1–5

| Milestone | Scope | Verification Status |
|---|---|---|
| **Step 1 — Infrastructure Foundation** | PostgreSQL (`vk_ai_db` + `vk_ai_test`), Redis, FastAPI control plane, Alembic `0001_initial_foundation`, least-privilege `vk_app_user`, `/health/*` probes | **Completed & Verified** (`validate-step1.sh`: `56 passed, 8 skipped` integration tests by design) |
| **Step 2 — LiteLLM Gateway** | Isolated `litellm_db`, `litellm`, deterministic `mock_llm`, restricted virtual keys, zero-retry/no-fallback routing, dual-DB `scripts/backup.sh` | **Completed & Verified** (`validate-step2.sh`: `64 passed, 0 failed, 0 skipped`) |
| **Step 3 Track 3A — Laptop Dual-Backend** | `--profile laptop-demo` (`ollama` + `qwen3.5:2b`), simultaneous `mock_llm` + `Ollama` routing contracts, profile mutual-exclusion checks | **Implemented & Contract-Verified** (`test_track3a_contracts.py` `4/4`, `ollama show qwen3.5:2b` 2.7 GB verified; live cold-load inference subject to laptop RAM/HDD speed) |
| **Step 3 Track 3B — College GPU (`vLLM` + `Qwen4-35B-A3B`)** | `docker-compose.nvidia.yml` & `litellm/config/config.nvidia.yaml` gated by `VK_STEP3B_HARDWARE_APPROVED=true` | **Hardware-Gated Blueprint** (Pending physical Ubuntu GPU server Step 3B.1 audit) |
| **Step 4 + 4.1 — Auth, RBAC, Security Hardening & Portal UI** | `0002_auth_rbac_users` (`users`, `refresh_sessions`, append-only `auth_audit_logs`), Argon2id, HS256 JWT + `SELECT ... FOR UPDATE` refresh rotation, HMAC double-submit CSRF, atomic Lua login throttling, trusted-proxy CIDR validation, production cookie enforcement, `bootstrap-admin` CLI, React/Nginx UI (`127.0.0.1:3001:8080`) | **Completed & Verified** (`validate-step4.sh`: `Passed [1/8]–[8/8]`) |
| **Step 5 — Tier 1 & Tier 2 API Key Management (Phases 5.2–5.10)** | `0003_api_keys`, `api_keys` ORM & soft-revoke DB grants, CSPRNG + HMAC-SHA256 + `hmac.compare_digest()`, key-version rotation support, `/api/v1/admin/api-keys*`, `/api/v1/user/api-keys*`, dual-identity `GatewayCallerContext`, fail-closed Redis Lua IP throttling (`auth:rl:apikey:ip:*`), credential-scrubbed audit events, React `/keys` & `/admin/api-keys` UI | **Implemented & Verified** (All 64 backend tests + 5 Vitest tests + TypeScript/Vite build + live container checks passed in Phase 5.9; dedicated Chrome debug port & `validate-step5.sh` noted in Limitations) |
| **Steps 6–8 — Quotas, Outbox, Monitoring, RAG, MCP, AVer** | RPM/TPM/daily/monthly reservations & durable outbox, Prometheus/Grafana stack (`monitoring_net`), RAG/MCP tool services, AVer integrations | **Planned / Explicitly Deferred** |

---

## 2. System Architecture & Network Segmentation

### Request & Trust Flow

```text
Browser / Service Client
   │
   ▼  (http://localhost:3001 -> Nginx UID 101, edge_net)
Nginx Reverse Proxy (frontend/nginx.conf)
   │  • Serves bundled offline React + TypeScript + Vite static UI
   │  • Enforces CSP (default-src 'self'), X-Frame-Options: DENY, nosniff
   │  • Proxies /api/* -> http://fastapi:8000 (proxy_read_timeout 300s)
   ▼
FastAPI Control Plane (backend/app/main.py, 127.0.0.1:8000, edge_net + control_net + gateway_net)
   │  • Exclusive Auth: Authorization: Bearer <JWT> OR X-API-Key: <API_KEY> (401 conflicting_credentials if both)
   │  • PostgreSQL (vk_app_user on control_net): users, refresh_sessions, auth_audit_logs, api_keys
   │  • Redis (control_net): revoked JTI store + atomic Lua login & API-key brute-force throttles
   │  • Enforces RBAC, password-change gate, key expiry/revocation, model allowlists, Cache-Control: no-store
   ▼  (Authorization: Bearer $LITELLM_GATEWAY_KEY over internal gateway_net)
LiteLLM Gateway (litellm:4000, gateway_net + inference_net + litellm_db_net)
   │  • Exclusive AI model router with virtual-key allowlists, num_retries: 0, fallbacks: []
   │  • Dedicated PostgreSQL (litellm_db on litellm_db_net)
   ▼
Replaceable Inference Backend
   ├── mock_llm:8001 (gateway_net, deterministic laptop testing for vk-campus-default/fast/reasoning)
   ├── ollama:11434 (gateway_net, optional --profile laptop-demo for vk-demo-qwen35 -> qwen3.5:2b)
   └── vllm (inference_net only, future Step 3 Track 3B GPU Qwen4-35B-A3B target)
```

### Docker Networks & Port Isolation ([docker-compose.yml](../docker-compose.yml))

| Network | `internal` Flag | Connected Services | Purpose |
|---|---|---|---|
| `edge_net` | `false` | `frontend` (`127.0.0.1:3001:8080`), `fastapi` (`127.0.0.1:8000:8000`) | Local loopback ingress only |
| `control_net` | `true` | `fastapi`, `postgres`, `redis` | Isolated control-plane state & rate limits |
| `gateway_net` | `true` | `fastapi`, `litellm`, `mock_llm`, `ollama` *(laptop-demo)* | Internal control-plane-to-gateway transport |
| `inference_net` | `true` | `litellm`, *(future `vllm`)* | `fastapi` never joins `inference_net` |
| `litellm_db_net` | `true` | `litellm`, `litellm_db` | Dedicated LiteLLM gateway persistence |
| `monitoring_net` | `true` | *(reserved for future monitoring step)* | Future observability stack |

### Credential Separation Rules

- **`vk_app_user` (`DATABASE_URL`):** Runtime least-privilege PostgreSQL user; holds `SELECT, INSERT, UPDATE` only on `api_keys` and append-only `INSERT, SELECT` protections on `auth_audit_logs` (`DELETE`/`TRUNCATE` explicitly revoked).
- **`vk_migrator` (`MIGRATION_DATABASE_URL` / `TEST_DATABASE_URL`):** Used exclusively during `alembic` migrations and `pytest` runs; omitted from running `fastapi` container environment.
- **`LITELLM_GATEWAY_KEY`, `LITELLM_ADMIN_KEY`, `LITELLM_TEST_KEY`:** Never exposed to browser JavaScript, portal responses, audit logs, or Tier 1/Tier 2 API-key callers.
- **Model Allowlists (`ALLOWED_GATEWAY_MODELS`):** No wildcards (`*` is explicitly stripped). Laptop `.env.example` permits `vk-campus-default,vk-campus-fast,vk-campus-reasoning,vk-demo-qwen35`; production/`nvidia` strictly excludes `vk-demo-qwen35`.

---

## 3. Step 5 Database Schema & Privilege Hardening (`0003_api_keys`)

Implemented in [backend/app/models/api_keys.py](../backend/app/models/api_keys.py) (`ApiKey`, `ApiKeyTier`, `ApiKeyStatus`), exported in [backend/app/models/__init__.py](../backend/app/models/__init__.py), and migrated via [backend/alembic/versions/0003_api_keys.py](../backend/alembic/versions/0003_api_keys.py):

- **Core Columns:**
  - `id`: `UUID` PK (`gen_random_uuid()`), `key_hash`: `String(64)` `NOT NULL UNIQUE` (`uq_api_keys_key_hash`), `hmac_key_version`: `Integer` `NOT NULL DEFAULT 1`, `key_prefix`: `String(32)` `NOT NULL`.
  - `tier`: `'tier1'` or `'tier2'`, `status`: `'active'`, `'revoked'`, or `'rotated'`.
  - Identity & Lineage: `owner_user_id` (`UUID FK users.id ON DELETE RESTRICT`), `service_name` (`String(80)` nullable), `name` (`String(120)`), `description` (`Text` nullable), `allowed_models` (`JSONB` nullable), `created_by_user_id` / `revoked_by_user_id` (`FK users.id ON DELETE SET NULL`), `rotated_from_key_id` / `replaced_by_key_id` (self-referencing `FK api_keys.id ON DELETE SET NULL`).
  - Lifecycle Timestamps: `expires_at`, `last_used_at`, `revoked_at`, `revocation_reason` (`String(120)`), `created_at`, `updated_at`.
- **PostgreSQL `CHECK` Constraints & Indexes:**
  - `ck_api_keys_tier`: `tier IN ('tier1', 'tier2')`
  - `ck_api_keys_status`: `status IN ('active', 'revoked', 'rotated')`
  - `ck_api_keys_prefix_format`: `(tier = 'tier1' AND key_prefix ~ '^vk-campus-[0-9a-f]{12}$') OR (tier = 'tier2' AND key_prefix ~ '^vk-user-[0-9a-f]{12}$')`
  - `ck_api_keys_hmac_key_version`: `hmac_key_version >= 1`
  - `ck_api_keys_tier_ownership`: Tier 1 requires `owner_user_id IS NULL` and non-blank `service_name`; Tier 2 requires `owner_user_id IS NOT NULL` and `service_name IS NULL`.
  - Indexes: `ix_api_keys_tier`, `ix_api_keys_owner_user_id`, `ix_api_keys_service_name`, `ix_api_keys_status`, `ix_api_keys_expires_at`, `ix_api_keys_hmac_key_version`.
- **Soft-Revoke Database Defense:**
  - Migration `0003_api_keys` executes `REVOKE DELETE, TRUNCATE ON TABLE api_keys FROM vk_app_user`, `REVOKE DELETE, TRUNCATE ON TABLE api_keys FROM PUBLIC`, and `GRANT SELECT, INSERT, UPDATE ON TABLE api_keys TO vk_app_user`.
  - `owner_user_id` uses `ON DELETE RESTRICT` so historical key records are never orphaned or silently cascade-deleted if user deactivation/lifecycle actions occur.

---

## 4. Cryptography & HMAC-SHA256 Secret Rotation Runbook

Implemented in [backend/app/auth/api_keys.py](../backend/app/auth/api_keys.py) and [backend/app/core/config.py](../backend/app/core/config.py):

### Key Generation & Storage Policy

| Tier | Identity Scope | Prefix Format | Raw Key Structure | Entropy |
|---|---|---|---|---|
| **Tier 1 (`tier1`)** | College applications (`service_name`) | `vk-campus-<12_hex_id>` | `vk-campus-<12_hex_id>.<secret>` | `secrets.token_hex(6)` + `secrets.token_urlsafe(32)` |
| **Tier 2 (`tier2`)** | Campus user (`owner_user_id`) | `vk-user-<12_hex_id>` | `vk-user-<12_hex_id>.<secret>` | `secrets.token_hex(6)` + `secrets.token_urlsafe(32)` |

1. Only the 64-character hexadecimal HMAC-SHA256 digest (`key_hash`) and `hmac_key_version` are stored in `api_keys`.
2. Raw keys are returned **only once** in creation responses (`201 Created`) and are never persisted to PostgreSQL, Redis, audit logs, or application logs.
3. Incoming candidates must match strict syntax regexes (`_PREFIX_PATTERN` and `_SECRET_PATTERN`) before computing HMAC-SHA256 and verifying via constant-time `hmac.compare_digest()`.
4. **Startup Security Guard (`backend/app/main.py` + `backend/app/core/config.py`):** Application lifespan validates `API_KEY_HMAC_SECRET` (>= 32 bytes, rejects known placeholders such as `.env.example` placeholder strings) and validates `API_KEY_HMAC_KEY_VERSION >= 1` plus optional previous-secret ordering (`1 <= API_KEY_HMAC_PREVIOUS_VERSION < API_KEY_HMAC_KEY_VERSION`, and previous secret cannot equal current secret). No insecure fallback secret is ever auto-generated.

### Operational Multi-Version HMAC Secret Rotation Runbook

`require_hmac_config()` verifies keys against both `(API_KEY_HMAC_KEY_VERSION, API_KEY_HMAC_SECRET)` and an optional single prior slot `(API_KEY_HMAC_PREVIOUS_VERSION, API_KEY_HMAC_PREVIOUS_SECRET)`. To rotate cleanly without invalidating active keys:

1. **Pre-check older versions before a second rotation:** Query `SELECT hmac_key_version, COUNT(*) FROM api_keys WHERE status = 'active' GROUP BY hmac_key_version;` using read-only/admin SQL or inspect version metadata via `GET /api/v1/admin/api-keys`. Any active keys older than the upcoming `API_KEY_HMAC_PREVIOUS_VERSION` (for example `v1` keys before moving from `v2` to `v3`) must be reissued/replaced and revoked first, because only **one** previous secret slot is verified simultaneously.
2. **Generate a new secret (>= 32 CSPRNG bytes):**
   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```
3. **Update `.env` (outside Git):**
   - Move existing `API_KEY_HMAC_SECRET` -> `API_KEY_HMAC_PREVIOUS_SECRET`
   - Move existing `API_KEY_HMAC_KEY_VERSION` (`N`) -> `API_KEY_HMAC_PREVIOUS_VERSION` (`N`)
   - Set new CSPRNG secret -> `API_KEY_HMAC_SECRET`
   - Increment `API_KEY_HMAC_KEY_VERSION` -> `N + 1`
4. **Recreate `fastapi` cleanly** (`docker compose --profile laptop up -d fastapi` or production equivalent). Existing version-`N` keys continue authenticating cleanly while all newly issued keys automatically receive `hmac_key_version = N + 1`.
5. **Retire version `N` after grace window:** Once all version-`N` keys have been replaced/revoked or expired, clear `API_KEY_HMAC_PREVIOUS_SECRET=` and `API_KEY_HMAC_PREVIOUS_VERSION=` and restart `fastapi`.

---

## 5. Complete Step 5 API & Gateway Reference

All management routes enforce Step 4 **Bearer JWT exclusively** (passing `X-API-Key` is rejected with `401 conflicting_credentials`), set `Cache-Control: no-store` via FastAPI middleware ([backend/app/main.py](../backend/app/main.py)), and return sanitized metadata without `key_hash` or plaintext secrets.

### A. Admin Tier 1 & Global Key Management (`/api/v1/admin/api-keys` — Admin JWT Required)

Defined in [backend/app/api/admin_api_keys.py](../backend/app/api/admin_api_keys.py) & [backend/app/schemas/api_keys.py](../backend/app/schemas/api_keys.py):

| Method & Path | Purpose & Rules | Request / Query Inputs | Key Responses & Errors |
|---|---|---|---|
| `POST /api/v1/admin/api-keys/tier1` | Issue Tier 1 service API key (`vk-campus-...`) | `service_name` (`^[a-z0-9][a-z0-9_-]{1,79}$`), `name` (2–120), optional `description`, `allowed_models` (must be non-empty subset of `ALLOWED_GATEWAY_MODELS`; `NULL` permits deployment models excluding `*`), optional `expires_in_days` (1..3650) or TZ-aware `expires_at` | `201 Created` with one-time `api_key`; `401`/`403` authz; `503 api_key_config_unavailable`; `500 api_key_persistence_error` |
| `GET /api/v1/admin/api-keys` | Paginated search/filter across Tier 1 & Tier 2 metadata | `page` (1..10000), `page_size` (1..100, default 20), `tier` (`tier1`/`tier2`), `status` (`active`/`revoked`/`rotated`/`expired`), `service_name`, `search` | `200 OK` (`AdminApiKeyPageResponse` with `effective_status`, `is_expired`, `effective_allowed_models`) |
| `GET /api/v1/admin/api-keys/{key_id}` | Inspect single key metadata by UUID | Path UUID `key_id` | `200 OK` (`AdminApiKeyItemResponse`), `404 api_key_not_found` |
| `POST /api/v1/admin/api-keys/{key_id}/revoke` | Soft-revoke active Tier 1 or Tier 2 key under row lock (`FOR UPDATE`) | Optional `{ "reason": "..." }` (default `"revoked_by_admin"`) | `200 OK`, `404 api_key_not_found`, `409 api_key_already_revoked` / `api_key_already_rotated` |

### B. User Tier 2 Personal Key Management (`/api/v1/user/api-keys` — Student/Teacher/Admin JWT Required)

Defined in [backend/app/api/user_api_keys.py](../backend/app/api/user_api_keys.py):

| Method & Path | Purpose & Rules | Key Policies & Error Contracts |
|---|---|---|
| `POST /api/v1/user/api-keys` | Issue personal Tier 2 key (`vk-user-...`) bound strictly to `ctx.user.id` | Locks owner row (`SELECT ... FROM users FOR UPDATE`) to serialize concurrent requests; **max 10 active non-expired Tier 2 keys per user** (`409 max_active_api_keys_exceeded`); **default 90-day expiry**, **max 365 days** (`expires_in_days` 1..365 or TZ-aware `expires_at`); `allowed_models = NULL` inherits caller role's permitted models intersected with deployment allowlist (`student` excludes `vk-campus-reasoning` unless `STUDENT_ALLOW_REASONING=true`); returns `201 Created` with one-time `api_key` |
| `GET /api/v1/user/api-keys` | List caller's own Tier 2 keys only | Parameterized `page`, `page_size`, `status` (`active`/`revoked`/`rotated`/`expired`), `search` |
| `GET /api/v1/user/api-keys/{key_id}` | Inspect single owned Tier 2 key | Returns `404 api_key_not_found` if key belongs to another user or does not exist (anti-enumeration) |
| `POST /api/v1/user/api-keys/{key_id}/revoke` | Revoke owned Tier 2 key under row lock | Optional `{ "reason": "..." }` (default `"revoked_by_owner"`); `404` for non-owned keys; `409` if already revoked/rotated |

### C. Dual-Identity Gateway Inference (`POST /api/v1/chat/completions`)

Implemented in [backend/app/auth/gateway_auth.py](../backend/app/auth/gateway_auth.py) and [backend/app/api/chat.py](../backend/app/api/chat.py):

1. **Exclusive Credential Header Policy:**
   - Presence of both `Authorization: Bearer ...` and `X-API-Key: ...` triggers `401 conflicting_credentials` before any upstream inference call.
   - Missing both returns `401 unauthorized`.
   - `Authorization: Bearer <JWT>` preserves full Step 4 JWT, Redis JTI revocation, active PostgreSQL `RefreshSession`, and `must_change_password` (`403 password_change_required`) enforcement.
2. **API Key Resolution (`GatewayCallerContext`):**
   - Extracts `X-API-Key`, verifies client IP throttle first, checks key format, computes HMAC-SHA256 (active/previous version), and looks up `ApiKey` + Tier 2 `owner_user` state.
   - **Uniform Non-Enumerable Failures (`401 invalid_api_key`):** Missing keys, malformed format, unknown hash, wrong HMAC version, revoked/rotated status, expired `expires_at <= now`, or inactive/locked Tier 2 owner all return the exact same `401 invalid_api_key` message (`"API key is missing, invalid, revoked, or expired."`).
   - **Identity Mapping:** Tier 1 resolves `auth_method="api_key_tier1"`, `caller_kind="service"`, `service_name=...`, `actor_user_id=None`; Tier 2 resolves `auth_method="api_key_tier2"`, `caller_kind="user"`, `actor_user_id=owner.id`, `target_user_id=owner.id`.
   - **Low-Contention `last_used_at` Tracking:** Conditional `UPDATE api_keys SET last_used_at = :now WHERE id = :id AND (last_used_at IS NULL OR last_used_at < :cutoff)` throttled to 60 seconds (`LAST_USED_THROTTLE_SECONDS = 60`).
3. **Model Authorization:**
   - Deployment check (`model not in ALLOWED_GATEWAY_MODELS`) -> `400 invalid_model`.
   - Caller permission check (`model not in caller.allowed_models`) -> `403 model_not_allowed` (Tier 2 effective models intersect key `allowed_models` with owner's live role-allowed models; Tier 1 intersects key `allowed_models` with deployment allowlist).

---

## 6. Security Controls (Step 4.1 + Phase 5.7 Hardening)

- **Atomic Redis Lua Invalid API-Key Brute-Force Throttling ([backend/app/auth/rate_limit.py](../backend/app/auth/rate_limit.py)):**
  - Key namespace: `auth:rl:apikey:ip:<24_hex_hmac_fingerprint>` keyed by HMAC-SHA256 (or SHA-256 fallback) of resolved client IP so raw IPs are bounded/hashed in Redis.
  - Shared atomic Lua script `_atomic_incr_with_ttl` atomically runs `INCR` and initializes or repairs missing/non-positive `EXPIRE` TTL.
  - Defaults in `.env.example` / `config.py`: `API_KEY_FAIL_LIMIT_MAX=10`, `API_KEY_FAIL_WINDOW_SECONDS=300`, `API_KEY_THROTTLE_FAIL_CLOSED=true`. Exceeding the threshold blocks requests with HTTP `429 rate_limited` + `Retry-After` without performing DB lookups. When `API_KEY_THROTTLE_FAIL_CLOSED=true` and Redis is unavailable, requests fail closed with HTTP `503 auth_backend_unavailable` (logged as `api_key_auth_unavailable`).
- **Trusted Proxy & Startup Hardening (`backend/app/core/config.py`, `backend/app/main.py`):**
  - `validate_trusted_proxy_cidrs` parses non-empty `TRUSTED_PROXY_CIDRS` entries on startup and fails fast on invalid CIDRs; `resolve_client_ip()` parses `X-Forwarded-For` right-to-left only when the immediate peer IP belongs to configured trusted proxy CIDRs.
  - `APP_ENV=production` rejects startup if `AUTH_COOKIE_SECURE=false`.
- **Append-Only Audit Logging & Credential Scrubbing ([backend/app/auth/audit.py](../backend/app/auth/audit.py)):**
  - `sanitize_audit_details()` recursively redacts any dictionary keys containing markers (`password`, `secret`, `token`, `authorization`, `cookie`, `api_key`, `raw_key`, `key_hash`, `hmac`, `x-api-key`, `x_api_key`, `bearer`, `credential`, `headers`, `prompt`, `messages`) and scrubs inline `vk-(campus|user)-...`, JWT (`eyJ...`), and `Bearer ...` regex patterns inside values and `User-Agent` headers.
  - Recorded Step 5 & Gateway audit events: `api_key_created`, `api_key_revoked`, `api_key_auth_success`, `api_key_auth_failed`, `api_key_auth_rejected`, `api_key_auth_throttled`, `api_key_auth_unavailable`, `gateway_auth_failed`, `chat_completion`, `chat_completion_blocked`.

---

## 7. React + TypeScript Portal UI (Step 4 + Phase 5.8)

Implemented under [frontend/src/](../frontend/src/) (`App.tsx`, `PortalShell.tsx`, `lib/apiKeysApi.ts`, `components/ApiKeyShared.tsx`, `pages/UserApiKeysPage.tsx`, `pages/AdminApiKeysPage.tsx`, `pages/DashboardPage.tsx`, `types/api.ts`):

- **Navigation & Access Routes:**
  - `/keys` (`UserApiKeysPage`): Available to all authenticated campus roles (`student`, `teacher`, `admin`). Shows personal policy constraints (max 10 active keys, 90d default / 365d max expiry, role model inheritance), search/status filter/pagination, key creation, detail inspection modal, and confirmation-gated revocation.
  - `/admin/api-keys` (`AdminApiKeysPage` inside `<RequireRole role="admin">`): Admin-only Tier 1 service key issuance (presets including `college-chatbot`, `rag-pipeline`, `mcp-service`, `teacher-ai-app`, `student-ai-app`), optional expiry/model scoping, combined Tier 1/Tier 2 metadata search/filter (`tier`, `status`, `service_name`, `search`), detail inspection, and soft-revocation.
- **Browser Secret-Handling Guarantees:**
  - Raw created `api_key` values are stored strictly in transient React component state inside `OneTimeSecretModal`, copied via explicit user click, warned as non-retrievable after close, and cleared on modal close and component unmount.
  - Zero `localStorage` or `sessionStorage` storage for JWTs or API keys; requests authenticate exclusively via in-memory JWT + `HttpOnly` refresh cookies + CSRF headers.
  - UI handles HTTP `401`, `403`, `404`, `409`, `429`, and `5xx` error states cleanly via `formatApiKeyError()`, loading/empty states, responsive desktop/mobile layouts, and zero external CDN requests (offline Vite assets + bundled `@fontsource` fonts).

---

## 8. Supported Inference Backends & Hardware Boundaries

| Profile / Command | Backends Active | Model Aliases | Intended Environment |
|---|---|---|---|
| `./scripts/start-laptop.sh` (`--profile laptop`) | `mock_llm` | `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` | Local Windows 11 + Docker Desktop + WSL2 development & CI tests |
| `./scripts/start-laptop.sh --with-demo` (`laptop` + `laptop-demo`) | `mock_llm` + `ollama` (`qwen3.5:2b`) | Above 3 + `vk-demo-qwen35` | Local laptop small-model demonstration |
| `./scripts/start-nvidia.sh` (`--profile nvidia`, gated) | `vllm` (`Qwen4-35B-A3B`) | Strictly `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` | College Ubuntu GPU server **after** Step 3B.1 hardware approval (`VK_STEP3B_HARDWARE_APPROVED=true`) |

Note: `./scripts/stop-laptop.sh` shuts down the laptop compose profiles cleanly without deleting persistent named volumes (`vk_pg_data`, `vk_redis_data`, `vk_litellm_pg_data`, `vk_ollama_data`).

---

## 9. Phase 5.9 Verified Validation Results & Runtime Inventory

All validation suites below were executed against the completed Steps 1–5.8 codebase (preserved read-only through Phase 5.10):

### Executed Commands & Observed Counts

| Command / Check | Observed Result | Scope & Exact Notes |
|---|---|---|
| `./scripts/validate-step1.sh` | **Passed (`56 passed, 8 skipped` in `57.88s`)** | The 8 skipped tests are `tests/integration/test_llm_gateway.py` because `validate-step1.sh` runs without `LITELLM_TEST_KEY` by design. |
| `./scripts/validate-step2.sh` | **Passed (`64 passed, 0 failed, 0 skipped` in `111.89s`)** | Covers all Step 1 foundation & migrations (`test_health.py`, `test_migrations.py`), Step 2 LiteLLM gateway (`test_llm_gateway.py`), Track 3A contracts (`test_track3a_contracts.py`), Step 4/4.1 auth/RBAC/admin/Lua rate-limit suites, and Step 5 suites (`test_step5_api_key_db.py`, `test_step5_api_key_crypto.py`, `test_step5_admin_api_keys.py`, `test_step5_user_api_keys.py`, `test_step5_gateway_api_key_auth.py`, `test_step5_security_audit.py`). Zero leaked secrets or prompts in container logs. |
| `./scripts/validate-step4.sh` | **Passed (`[1/8]`–`[8/8]`)** | Verifies compose profiles & DB migrations, non-root `frontend` (UID `101`, `127.0.0.1:3001->8080`, `edge_net`), internal port isolation, zero external CDN URLs + CSP/security headers, `Cache-Control: no-store` on `/api/v1/auth/me`, Vitest `5 passed (5)` (`App.test.tsx` `3/3`, `ApiKeys.test.tsx` `2/2`), `tsc --noEmit && vite build` (`0` TS errors, `1606` modules), chained Step 1 & Step 2 suites (`64 passed`), and clean log hygiene scan. |
| Direct Live Endpoint Checks | **Passed** | `GET /health/live` (`200 ok`), `GET /health/ready` (`200 ready`), `GET /health` (`200 healthy`), `mock_llm /health` (`200`), `litellm /health/liveliness` & `/health/readiness` (`200`), Nginx `http://127.0.0.1:3001/` (`200 OK`, CSP + `X-Frame-Options: DENY` + `X-Content-Type-Options: nosniff`), proxied unauthenticated `/api/v1/user/api-keys`, `/api/v1/admin/api-keys`, and `/api/v1/chat/completions` (`401` with `Cache-Control: no-store` on key endpoints). |

### Live Container, Volume & Database State Verified

- **8 Healthy Stack Containers:** `vk-ai-infrastructure-fastapi-1` (`127.0.0.1:8000->8000/tcp`), `vk-ai-infrastructure-frontend-1` (`127.0.0.1:3001->8080/tcp`), `vk-ai-infrastructure-postgres-1` (internal `5432`), `vk-ai-infrastructure-redis-1` (internal `6379`), `vk-ai-infrastructure-litellm-1` (internal `3000, 4000-4001`), `vk-ai-infrastructure-litellm_db-1` (internal `5432`), `vk-ai-infrastructure-mock_llm-1` (internal `8001`), `vk-ai-infrastructure-ollama-1` (internal `11434`, `qwen3.5:2b` 2.7 GB verified via `ollama show`). *(Pre-existing unrelated `vectorless-grafana` / `vectorless-*` stack untouched.)*
- **4 Persistent Volumes Preserved:** `vk-ai-infrastructure_vk_pg_data`, `vk-ai-infrastructure_vk_redis_data`, `vk-ai-infrastructure_vk_litellm_pg_data`, `vk-ai-infrastructure_vk_ollama_data`.
- **Database State:** `alembic current` = `0003_api_keys (head)`; preserved rows (`users=2`, `api_keys=0`, `auth_audit_logs=11`).

---

## 10. Known Limitations & Security Classification Matrix

No **Critical**, **High**, or **Medium** unmitigated security defects were identified during Phase 5.9 validation. The following **Low / Informational** operational limitations are recorded transparently:

| Severity | Area | Verified Observation & Impact | Recommended Action |
|---|---|---|---|
| **Informational** | Live Browser E2E Inspection | Chrome DevTools remote debugging at `127.0.0.1:9222` returned HTTP `403` / lacked `DevToolsActivePort`, preventing automated Chrome clicks on `/keys` and `/admin/api-keys`. Verified via Vitest (`ApiKeys.test.tsx`, `App.test.tsx`), `tsc`/`vite build`, and live Nginx curl checks instead. | Perform one interactive sign-in walkthrough of `/keys` and `/admin/api-keys` in your local Chrome browser or enable local DevTools debugging cleanly. |
| **Informational** | Local Laptop Ollama Cold Load | On the development laptop (15.88 GB Windows host RAM, `D:` SATA HDD VHDX), `ollama` container is healthy and `qwen3.5:2b` is verified present, while live cold-load generation was not re-run in Phase 5.9 due to previously observed host cold-load timeouts. Track 3A routing contracts (`4/4`) pass. | Use `mock_llm` (`vk-campus-*`) for automated local tests; run live `Qwen4-35B-A3B` on the SSD/NVMe college GPU server under Step 3B. |
| **Low** | Reverse Proxy Trusted CIDRs | `TRUSTED_PROXY_CIDRS` is empty in local `.env`. Forwarded header spoofing is safely blocked (startup validation active), so rate-limiting resolves to the Docker bridge/Nginx peer IP locally. | Configure the actual reverse-proxy subnet/CIDR in `.env` before multi-user campus LAN/reverse-proxy deployment. |
| **Informational** | Standalone Step 5 Script | Step 5 backend and frontend suites already execute inside `validate-step2.sh` and `validate-step4.sh`, but a dedicated `scripts/validate-step5.sh` convenience wrapper has not yet been authored. | Optionally add `scripts/validate-step5.sh` alongside/before Step 6 without modifying validated application logic. |
| **Operational** | Multi-Hop HMAC Secret Rotation | `require_hmac_config()` accepts 1 current secret + 1 previous secret (`API_KEY_HMAC_PREVIOUS_SECRET`). Skipping 2+ versions without reissuing older active keys would invalidate active keys from `(N-2)` versions. | Follow Section 4 rotation runbook: verify and replace older active-key versions before incrementing `API_KEY_HMAC_KEY_VERSION` by more than one hop. |

---

## 11. Future Roadmap (Post-Step 5)

1. **Step 6 — Atomic Token Quotas & Durable Usage Outbox:** Per-user, per-role, and per-Tier-1-service RPM/TPM counters, Redis atomic reservation leases, PostgreSQL daily/monthly budget ledgers, HTTP `429` quota enforcement, max output token policies, and durable outbox/reconciliation keyed cleanly off `GatewayCallerContext` (`api_key_tier1` vs `api_key_tier2` vs `jwt`).
2. **Step 3 Track 3B — College GPU Production Deployment:** Hardware compatibility audit on the college Ubuntu GPU server (Step 3B.1), pinned `vLLM` + `Qwen4-35B-A3B` deployment on `inference_net`, `VK_STEP3B_HARDWARE_APPROVED=true`, and concurrency benchmarking.
3. **Steps 7–8 — Observability & Campus AI Services:** Prometheus/Grafana stack on `monitoring_net`, institutional RAG pipelines, MCP service integrations (authenticated via Tier 1 `vk-campus-*` service keys), and AVer applications.
