# VK Campus AI — Phase H1: Read-Only Hosting Readiness Audit

**Organization:** VK Organization  
**Canonical Git Root:** `D:\Desktop\docker_sateup\idea_and_doqumantion_of_capus_`  
**Target Repository:** `D:\Desktop\docker_sateup\idea_and_doqumantion_of_capus_\VK-AI-INFRASTRUCTURE`  
**Audit Date:** 2026-12-16  
**Audit Mode:** **STRICTLY READ-ONLY** (Zero edits to source code, Compose, Nginx, `.env`, migrations, DB, Redis, containers, or Git index; only this report created)  

> **Classification Legend:**  
> - **`VERIFIED COMPLETE`**: Directly confirmed in current source, configuration, live container checks, and existing test suites.  
> - **`PARTIALLY IMPLEMENTED`**: Core building blocks exist, with explicit gaps identified before hosting/streaming/registry/ops readiness.  
> - **`MISSING`**: Capability does not exist yet in the repository.  
> - **`NOT VERIFIED`**: Cannot be executed or proven in the current environment without external hardware or mutating test runs.

---

## 1. Executive Summary & Readiness Verdict

Steps 1–7 of **VK Campus AI** provide a verified, tested, security-isolated control plane on laptop (`--profile laptop`, `--profile laptop-demo`, `--profile monitoring`). However, **Track H (`H2`–`H4`) hosting capabilities are not yet implemented**, and this read-only audit surfaced **five critical technical findings** that must be designed cleanly before writing code in Phases H2–H4:

1. **LiteLLM Key-Isolation Conflict (`validate-step2.sh:89–93`):** Persistent `fastapi` runtime is explicitly forbidden from holding `LITELLM_ADMIN_KEY`. Any Phase H2 `model_registry -> LiteLLM` synchronization must **not** grant `fastapi` `LITELLM_ADMIN_KEY` (`LITELLM_MASTER_KEY`).
2. **Step 6 Streaming Quota State Gap (`quota_engine.py:483` vs `quota_recovery.py:1062`):** Although PostgreSQL `VALID_INFERENCE_STATE_TRANSITIONS` allows `UNKNOWN -> COMPLETED`, Redis `_SETTLE_QUOTA_LUA` currently rejects non-`UNKNOWN` settlements once `sweep_stale_inference_requests` sets Redis reservation status to `UNKNOWN` (`STATE_CONFLICT`), and `settle_completed_request_transactionally` (line `520`) assumes an existing ledger row always has a `"usage_settlement"` outbox event (`scalar_one()` crashes if `FAILED` already wrote `"zero_token_refund"`). Plus no reservation lease-heartbeat helper exists yet.
3. **No OpenAI `/v1/*` Compatibility or SSE Streaming Route:** Neither `main.py` nor `nginx.conf` mounts `/v1/models` or `/v1/chat/completions`, `gateway_auth.py` blocks API keys in `Authorization: Bearer` globally, `llm_gateway.py` is strictly buffered JSON, and `nginx.conf` lacks `proxy_buffering off`.
4. **SSRF Boundary Extends to LiteLLM Runtime:** Connection-time IP pinning in FastAPI protects FastAPI health probes, but external `vLLM` inference requests originate from `litellm`; DNS-rebinding/SSRF safety requires IP-literal/pinned resolution or container-level egress enforcement alongside `litellm`.
5. **`backup.sh` Hardcodes `--profile laptop` & Restore Is Missing:** `scripts/backup.sh` fails under `--profile nvidia`, and zero `restore.sh`, `install-prod.sh`, `upgrade.sh`, or TLS Nginx templates exist yet.

> ### **PHASE H1 READINESS VERDICT: AUDIT COMPLETE — DO NOT START H3 STREAMING OR H2 CODING UNTIL DECISIONS IN SECTION 12 ARE APPROVED**
> Baseline is clean and verified (`e31799ead625ef6fe625b0700c2bcb0ac6de0944`, Alembic `0005_monitoring_role_grants`), and concrete prerequisite fixes for H2, H3, and H4 are locked below.

---

## 2. Verified Git and Alembic Baseline

| Check Command | Actual Observed Output | Classification |
|---|---|---|
| `git rev-parse --show-toplevel` | `D:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_` | **`VERIFIED COMPLETE`** |
| `git branch --show-current` | `main` | **`VERIFIED COMPLETE`** |
| `git rev-parse HEAD` | `e31799ead625ef6fe625b0700c2bcb0ac6de0944` (`docs: finalize steps 1-7 documentation baseline`) | **`VERIFIED COMPLETE`** |
| `git diff --stat` / `git diff --cached --stat` | Empty (`0` modified tracked files, `0` staged files) | **`VERIFIED COMPLETE`** |
| `git status --short` | `10` untracked planning/audit/cleanup `.md` files (`docs/VK_STEP4_PRE_IMPLEMENTATION_AUDIT.md` + `9` root `VK_*.md` files) prior to creating this report | **`VERIFIED COMPLETE`** |
| `alembic heads` *(inside `fastapi`)* | `0005_monitoring_role_grants (head)` | **`VERIFIED COMPLETE`** |
| `alembic current` *(via `-e MIGRATION_DATABASE_URL` matching `validate-step1.sh`)* | `0005_monitoring_role_grants (head)` *(Note: bare `alembic current` fails cleanly as designed because runtime `DATABASE_URL` omits migration credentials per `alembic/env.py:22–28`)* | **`VERIFIED COMPLETE`** |
| Live Docker Compose stack (`docker compose ... ps`) | `14` `vk-ai-infrastructure-*` containers `Up` (`13` `(healthy)` + scratch `redis_exporter` `Up`) | **`VERIFIED COMPLETE`** |

*Baseline Verification Result:* Repository matches expected `e31799ead625ef6fe625b0700c2bcb0ac6de0944` and `0005_monitoring_role_grants` exactly.

---

## 3. Actual Implementation Findings (File Paths & Line References)

| Area | Exact Verified Observation & References | Classification |
|---|---|---|
| **Control-Plane Chat Route** | `backend/app/api/chat.py` defines `router = APIRouter(prefix="/api/v1/chat")` (`L57`) and `POST /completions` (`L91–L112`), calling `resolve_gateway_caller` (`L108`), `resolve_caller_quota_scopes` (`L221`), `estimate_chat_tokens_offline` (`L253`), `create_inference_request` (`L290`), `reserve_quota` (`L331`), `mark_request_reserved` (`L490`), `mark_request_inference_running` (`L496`), `invoke_chat_completion` (`L511`), and returning buffered `JSONResponse` (`L656–L660`). Zero streaming route or `stream` flag exists. | **`PARTIALLY IMPLEMENTED`** |
| **Gateway Auth Rules** | `backend/app/auth/gateway_auth.py` (`resolve_gateway_caller`, `L226–L545`) rejects simultaneous `Authorization` + `X-API-Key` (`401 conflicting_credentials`, `L238–L253`), rejects `vk-campus-*` / `vk-user-*` in `Authorization: Bearer` (`401 unauthorized`, `L273–L294`), calls `get_current_context` for `Bearer JWT` (`L296`), and enforces Redis IP brute-force throttling + HMAC digest verify for `X-API-Key` (`L314–L535`). `_compute_tier1_allowed_models` (`L85–L89`) & `_compute_tier2_allowed_models` (`L92–L98`) enforce `allowed_models` cleanly without wildcards. | **`VERIFIED COMPLETE`** *(for `/api/v1/chat/completions`)* / **`MISSING`** *(for `/v1/*`)* |
| **Gateway Client & Schemas** | `backend/app/services/llm_gateway.py`: `build_gateway_client` (`L53–L66`) sets `httpx.AsyncHTTPTransport(retries=0)` (`L61`) and timeouts (`connect=5.0, read=60.0, write=10.0, pool=5.0`). `invoke_chat_completion` (`L169–L394`) calls `client.post("/v1/chat/completions")` (`L223`), maps `_map_litellm_http_error` (`L94–L166`) with `ambiguous_upstream_outcome` flag, and requires JSON `choices[0]["message"]` + integer `usage` (`L319–L371`). `GatewayChatRequest` (`schemas/gateway.py:L21–L41`) has no `stream` field and `GatewayModel` response schema does not exist. | **`VERIFIED COMPLETE`** *(buffered)* / **`MISSING`** *(SSE streaming)* |
| **App Routing & CSP Headers** | `backend/app/main.py` (`create_app`, `L73–L159`) mounts routers at `L139–L150` (`/api/v1/*`, `/health*`); zero `/v1/*` OpenAI router is registered. | **`MISSING`** *(for `/v1/*`)* |
| **No-Retry / No-Fallback Invariants** | `litellm/config/config.yaml` (`L87–L98`) and `config.nvidia.yaml` (`L37–L48`) enforce `max_retries: 0`, `num_retries: 0`, `fallbacks: []`, `context_window_fallbacks: []`, `content_policy_fallbacks: []`. Runtime verified in `litellm pkg: 1.113.4`. | **`VERIFIED COMPLETE`** |

---

## 4. Existing Test Coverage & Missing Tests

Observed across `backend/tests/` (`138` test functions counted via `Select-String 'def test_'` across `test_*.py`):
- **Existing Verified Coverage Relevant to Hosting Baseline:**
  - `test_step6_chat_quotas.py` (`4` tests), `test_step6_config.py` (`7`), `test_step6_quota_db.py` (`6`), `test_step6_quota_engine.py` (`4`), `test_step6_quota_recovery.py` (`4`), `test_step6_security_concurrency_audit.py` (`4`), `test_step6_token_estimator.py` (`4`), `test_step6_usage_and_admin_apis.py` (`2`).
  - `test_track3a_contracts.py` (`4` tests: allowlist wildcard rejection, demo block in prod allowlist, reasoning token accounting, `503` zero-retry Ollama failure).
  - Step 5 API key & gateway auth (`23` tests across `test_step5_*.py`), Step 4/7 tests (`73` tests across auth/RBAC/migrations/health/monitoring).
  - *(Actual suite execution NOT re-run during read-only H1 audit so state remains untouched; baseline `259 passed` reported in pre-H1 Step 7 completion docs.)*
- **Missing Automated Tests Required Across H2–H4:**
  - **H2:** Model registry uniqueness, single active default per scope, graceful model deactivation during in-flight requests, SSRF DNS-rebind connection-time rejection (`127.0.0.1`, `169.254.169.254`, public IPs, HTTP `302` redirect block), bounded health probes, LiteLLM sync verification without `LITELLM_ADMIN_KEY` in `fastapi`.
  - **H3:** All `6` Step 6 streaming failure scenarios (below), `/v1/models` key-scoped filtering (`JWT` rejected on `/v1/*`), `/v1/chat/completions` (`Bearer vk-*`, conflicting credentials, unauthorized model alias, unsupported params, SSE + non-SSE responses, OpenAI error envelope).
  - **H4:** Multi-profile `backup.sh` + disposable PostgreSQL `restore.sh` roundtrip verification, `install-prod.sh` / `upgrade.sh` dry/staged checks.

---

## 5. Six-Scenario Streaming Quota Failure Matrix

Audited directly against `backend/app/models/quotas.py`, `backend/app/services/quota_engine.py`, `backend/app/services/quota_recovery.py`, and `backend/app/api/chat.py`:

| # | Streaming Failure Scenario | Current Code Behavior | Safe Today for Streaming? | Becomes `UNKNOWN` When Required? | Duplicate Settlement Prevented? | Exact Missing Code & Tests Required in H3 |
|---|---|---|---|---|---|---|
| **1** | **Client disconnects mid-generation** | No streaming handler exists (`chat.py` waits synchronously for `client.post`). | **NO** (`MISSING`) | Must become **`UNKNOWN`** once upstream bytes started or cancellation outcome is unverified | `InferenceRequest` + `UsageLedgerEvent` `request_id` uniqueness protects DB; Lua `RECONCILED` idempotency protects Redis | Detect `request.is_disconnected()`, attempt `aclose()` on upstream SSE stream, **never assume upstream stopped / never auto-refund** unless confirmed zero-byte pre-transmission; mark `UNKNOWN` retaining full reservation (`settle_quota(outcome="unknown")` + `mark_request_unknown_transactionally`). Test mid-stream disconnect + upstream still running. |
| **2** | **FastAPI process crashes during generation** | Request stays in DB `INFERENCE_RUNNING`; `sweep_stale_inference_requests` (`quota_recovery.py:915–1075`) runs periodically on restart and transitions `lease_expires_at < now` -> `UNKNOWN` (`L1029–L1074`) and marks Redis `"UNKNOWN"`. | **YES** *(for buffered)* / **PARTIAL** *(streaming)* | **YES** (`INFERENCE_RUNNING -> UNKNOWN`, never auto-refunds!) | **YES** (`FOR UPDATE SKIP LOCKED` + `request_id` unique) | Add streaming crash integration test verifying container kill mid-SSE keeps full reservation under `UNKNOWN` via `sweep_stale_inference_requests` & survives `rebuild_redis_quotas_from_postgres`. |
| **3** | **LiteLLM or `vLLM` times out during streaming** | `llm_gateway.py` maps `ReadTimeout`/`WriteTimeout`/`504`/`502` (`L111–L118`, `L241–L256`) to `ambiguous_upstream_outcome=True` -> `mark_request_unknown_transactionally` (`chat.py:L519`). `ConnectError`/`503` -> zero-token refund (`ambiguous_upstream_outcome=False`). | **PARTIAL** | **YES** (mid-stream read timeout must map `ambiguous_upstream_outcome=True` -> `UNKNOWN`) | **YES** | Distinguish pre-stream connect error (`zero_token_refund`) vs post-headers / mid-chunk `httpx.ReadTimeout` or `RemoteProtocolError` (`UNKNOWN`). Add SSE timeout & malformed SSE chunk tests. |
| **4** | **Upstream completes, final usage chunk is lost** | `llm_gateway.py:L325–L328` raises `ValueError` -> `ambiguous_upstream_outcome=True` (`L380–L386`) -> `UNKNOWN`. | **PARTIAL** *(buffered behavior works; streaming parser missing)* | **YES** (must preserve `UNKNOWN`, never bill `0`!) | **YES** | Send `stream_options: {"include_usage": true}` to LiteLLM; if SSE `[DONE]` or EOF occurs without a valid integer `usage` chunk, transition to `UNKNOWN` (retaining conservative reservation, never setting `actual=0`). Add test! |
| **5** | **Duplicate settlement or reconciliation event arrives** | **BUG FOUND (`quota_recovery.py:517–526`):** If `existing_ledger` exists, `settle_completed_request_transactionally` queries `QuotaOutboxEvent.event_type == "usage_settlement"` with `.scalar_one()` — raises `NoResultFound` if request was already settled as `FAILED` (`"zero_token_refund"`)! In `_SETTLE_QUOTA_LUA:455–459`, already-`RECONCILED` safely returns `ALREADY_RECONCILED`. | **PARTIAL** *(bug in `scalar_one()` race)* | Preserves existing terminal state | **PARTIAL** *(prevented by `UsageLedgerEvent` `UNIQUE(request_id)`, but raises `NoResultFound` if ledger/outbox mismatch)* | Replace `.scalar_one()` at `quota_recovery.py:518–525` with safe lookup returning `existing_ledger` + matching existing outbox cleanly without crashing or changing outcome (`settle_zero_token_failure_transactionally:625` has same pattern — inspect both!). Add duplicate/racing settlement test. |
| **6** | **Redis lease expires while upstream generation is still running** | **TWO GAPS FOUND:** (a) No lease-heartbeat helper exists (`extend_reservation_lease` missing). (b) Once `sweep_stale_inference_requests` marks PG=`UNKNOWN` and Redis=`"UNKNOWN"` (`L1029–L1066`), PG allows `UNKNOWN -> COMPLETED` (`quotas.py:109`), **but `_SETTLE_QUOTA_LUA:483` rejects `"UNKNOWN"` with `STATE_CONFLICT` (`if status ~= "RESERVED"`)**, pushing late completion outbox to `DEAD_LETTER`! | **NO** (`MISSING` heartbeat + Lua `"UNKNOWN"` completion conflict) | Moves to **`UNKNOWN`** at `lease_expires_at` (`L1029`) | Preserved in PG; broken in Redis `"UNKNOWN" -> "RECONCILED"` transition | (1) Add atomic `extend_reservation_lease(db, redis, request_id)` heartbeat extending `InferenceRequest.lease_expires_at` and Redis `lease_expires_ms`/hash TTL ONLY while FastAPI & stream stay live (keeping `UNKNOWN` sweeper effective if FastAPI dies!). (2) Update `_SETTLE_QUOTA_LUA` to permit authorized `allow_expired_recovery` settlement from `status == "UNKNOWN"` -> `"RECONCILED"` (recomputing `delta = actual_total - reserved_total`), reconciling late completion cleanly! Add explicit test. |

---

## 6. Verified LiteLLM Synchronization Findings (`litellm 1.113.4`)

- **Observed Configuration (`litellm/config/config.yaml`, `config.nvidia.yaml`, `docker-compose.yml:L191–L221`):**
  - `litellm` runs `ghcr.io/berriai/litellm:main-stable` (`litellm pkg: 1.113.4`) connected to dedicated `litellm_db` via `LITELLM_DATABASE_URL`, with `LITELLM_MASTER_KEY: ${LITELLM_ADMIN_KEY}`, `LITELLM_TELEMETRY: "False"`, `DO_NOT_TRACK: "1"`, `disable_spend_logs: true`.
  - Live proxy inspection confirmed LiteLLM includes `store_model_in_db` support (`proxy_server.py:L6035–L6558`) and management routes (`/model/new`, `/model/update`, `/model/{model_id}/update`, `/model/delete`, `/model/info`, `/v1/models`), **but `store_model_in_db` is currently `False` (unset)** — today LiteLLM loads models exclusively from read-only mounted YAML (`config.yaml` / `config.nvidia.yaml`).
- **Key Security Boundary (`validate-step2.sh:L89–L93`, `docker-compose.yml:L81`):**
  - Persistent `fastapi` runtime **must never** hold `LITELLM_ADMIN_KEY` (`LITELLM_MASTER_KEY`). Thus `fastapi` cannot call LiteLLM `/model/new` or `/model/delete` directly with `LITELLM_MASTER_KEY` without violating Step 2/4/5 key separation.
- **Recommended Safe H2 Synchronization Design (Zero `LITELLM_ADMIN_KEY` Exposure in FastAPI Runtime):**
  - **PostgreSQL `model_registry` in `vk_ai_db`** stores governance metadata (`alias`, `provider_type`, `upstream_model_id`, `api_base`, `secret_ref`, capabilities, default/active status, `config_version`).
  - **Supported Sync Mechanism (Cleanly Preserving `LITELLM_ADMIN_KEY` Isolation):** Enable `store_model_in_db: true` (paired with `proxy_batch_write_at` / model-DB reload config verified in LiteLLM docs/container in H2) + drive updates strictly through an **isolated operator CLI / short-lived admin sync job (`scripts/sync-litellm-models.sh` or dedicated internal one-shot sync helper using `LITELLM_ADMIN_KEY` outside `fastapi`'s env)** — OR trigger a dedicated authenticated minimal control helper — keeping `num_retries: 0` & `fallbacks: []` locked in `config.yaml` and preserving `fastapi` (`LITELLM_GATEWAY_KEY`-only). All external `vLLM` calls flow strictly `FastAPI -> LiteLLM -> external/docker vLLM`, never bypassing `LiteLLM`.

---

## 7. External `vLLM` SSRF & DNS-Rebinding Assessment

- **FastAPI Probes vs LiteLLM Upstream Calls:**
  - Preliminary `socket.getaddrinfo()` followed by `httpx.get("https://host/...")` is **vulnerable to TOCTOU DNS rebinding** (DNS server returns `10.10.0.5` during check, then `169.254.169.254` or `127.0.0.1` when `httpx` connects).
- **Mandatory Implementation Controls for H2:**
  1. **Registration Allowlist:** Require `provider_type == "external_vllm"` URLs to use `http`/`https` (zero credentials in URL userinfo), resolve to private/approved campus CIDRs (`EXTERNAL_VLLM_ALLOWED_CIDRS`), and reject loopback (`127.0.0.0/8`, `::1`), link-local / cloud metadata (`169.254.0.0/16`), multicast, CGNAT/unapproved public IPs.
  2. **Connection-Time Pinned IP (`No Separate DNS Gap`):** For FastAPI bounded health probes (`<= 3s`), build a custom `httpx` transport/backend connector that resolves DNS once, checks **every** returned IP against allowed CIDRs, **opens the TCP socket directly to that exact verified IP string**, sets explicit `Host: <original_host>:<port>` header + TLS `extensions={"sni_hostname": original_host}` for certificate SAN verification, and sets `follow_redirects=False`.
  3. **LiteLLM Egress Guard (CRITICAL CATCH):** Because `LiteLLM` (`litellm 1.113.4`) makes the actual `/v1/chat/completions` connection upstream using its own `httpx`/`openai` stack (without FastAPI's Python transport!), H2 should register external `vLLM` endpoints using **validated IP literals (or pinned static hosts)** AND/OR enforce Docker `gateway_net` / host firewall egress rules blocking `litellm` from cloud metadata `169.254.169.254` and unauthorized public CIDRs.
  4. **Access & Audit:** Store `secret_ref` only (env key name, never raw API key values in DB/UI), restrict registration/activation/health-check triggers strictly to `admin` with CSRF, rate-limit health checks, and log all changes in `auth_audit_logs`.

---

## 8. `/v1/*` API Compatibility Implementation Requirements (H3)

To support plug-and-play OpenAI clients (`LibreChat`, `Docling`, VS Code `Continue`/`Cline`, `AVer`) **without** breaking Portal JWT/CSRF security:
1. **Isolated OpenAI Auth Dependency (`resolve_openai_compat_caller`):**
   - Mounted **only** on `/v1/models` and `/v1/chat/completions`.
   - Accepts **API keys only** (`vk-campus-*` or `vk-user-*`) via **either** `Authorization: Bearer <api_key>` **or** `X-API-Key: <api_key>` (still returning `401 conflicting_credentials` if both headers are sent with distinct values, and **rejecting Portal JWTs on `/v1/*`**!).
   - Preserves existing `resolve_gateway_caller` strictness on `/api/v1/chat/completions` (`Authorization: Bearer vk-*` stays rejected on `/api/v1/*`).
   - Reuses exact Step 5 HMAC verification, Redis Lua IP brute-force throttling, `is_active`/`is_locked` owner checks, `allowed_models` computation, and Step 6 quota engine.
2. **`GET /v1/models` Parity:** Returns OpenAI `{"object": "list", "data": [...]}` filtered strictly to `model_registry.is_active == True` **intersected with `caller.allowed_models`** (a Student key NEVER sees reasoning/admin-only models it cannot call!).
3. **`POST /v1/chat/completions`:** Supports both `stream=false` (JSON) and `stream=true` (OpenAI SSE `data: {...}\n\n` + `data: [DONE]\n\n`), returning OpenAI-formatted error envelopes (`error.message`, `error.type`, `error.code`) + `429` + `X-RateLimit-*` headers.

---

## 9. Nginx SSE Readiness Findings (`frontend/nginx.conf`)

Audited lines `1–171` of `frontend/nginx.conf`:
- **Finding 1 (`MISSING` `/v1/` location block):** Currently only `/nginx-health`, `/metrics` (`404`), `/prometheus/` (`404`), `/alertmanager/` (`404`), `/grafana/`, `/api/v1/auth/`, `/api/`, `/assets/`, and `/` (`SPA try_files` fallback) exist. Any `/v1/models` or `/v1/chat/completions` call currently hits `location /` (`L163`), failing!
- **Finding 2 (`MISSING` `proxy_buffering off;`):** Neither `/api/` (`L144–L153`) nor any chat location sets `proxy_buffering off;` / `proxy_cache off;` / `chunked_transfer_encoding on;` / `add_header X-Accel-Buffering "no";`. Nginx's default proxy buffering stalls SSE token streaming!
- **Finding 3 (`VERIFIED COMPLETE` Timeouts & Headers):** `proxy_read_timeout 300s;` (`L152`) and `X-Real-IP`, `X-Forwarded-For`, `X-Request-ID` exist cleanly on `/api/` (`L147–L152`). `Authorization` passes cleanly unless overwritten (`X-WEBAUTH-*` stripped cleanly on `/grafana/` only).
- **Exact H3 Nginx Changes Needed:** Add dedicated `location /v1/` and `location = /api/v1/chat/completions` blocks with `proxy_pass http://fastapi:8000;`, `proxy_http_version 1.1;`, `proxy_buffering off;`, `proxy_cache off;`, `proxy_request_buffering off;`, `proxy_read_timeout 300s;`, `Cache-Control "no-store"`, `X-Content-Type-Options "nosniff"`, `X-Frame-Options "DENY"`.

---

## 10. Backup, Restore and Operations Gap Analysis (`scripts/`)

| Item | Audited Finding (`scripts/*` & Docker Volumes) | Classification |
|---|---|---|
| **`scripts/backup.sh` Profiles & Coverage** | Covers **both** `vk_ai_db` (`postgres:L36–39`) and `litellm_db` (`litellm_db:L42–45`), writes `0600` SQL dumps to timestamped folder (`L33, L47`). **Defect (`L36, L42`):** hardcodes `--profile laptop`, breaking `--profile nvidia` backups! | **`PARTIALLY IMPLEMENTED`** |
| **Automated Restore (`scripts/restore.sh`)** | **Zero restore script or tested disaster-recovery verification** exists anywhere under `scripts/`. | **`MISSING`** |
| **Production Install / Upgrade (`install-prod.sh`, `upgrade.sh`)** | Only laptop dev helpers (`start-laptop.sh`, `stop-laptop.sh`, `provision-litellm-keys.sh`, `provision-monitoring-role.sh`, `bootstrap-admin.sh`) and `start-nvidia.sh` (`VK_STEP3B_HARDWARE_APPROVED=true` gate) exist. No production server installer or upgrade automation exists. | **`MISSING`** |
| **Production TLS Nginx Template** | `frontend/nginx.conf` serves plain HTTP on container `:8080` (`127.0.0.1:3001` host loopback). No TLS/HTTPS ingress config or `AUTH_COOKIE_SECURE=true` verification script exists. | **`MISSING`** |
| **Future Track B1 Backup Scope** | Confirmed current volumes (`8`: `vk_pg_data`, `vk_litellm_pg_data`, `vk_redis_data`, `vk_ollama_data`, `vk_metrics_data`, `vk_prometheus_data`, `vk_alertmanager_data`, `vk_grafana_data`). When Track B1 lands (`vk_qdrant_data`, `vk_mcp_replay_data`), `backup.sh` + `restore.sh` must explicitly include **Qdrant collection snapshots** (via snapshot API/relay) and **consistent SQLite `.backup` / WAL checkpoint copies** of `vk_mcp_replay_data`. | **`MISSING`** *(H4 design hook needed now)* |

---

## 11. Dependency-Ordered Implementation Specifications (`H2 -> H3 -> H4`)

1. **Phase H2 — Dynamic Model Registry + Verified LiteLLM Sync + SSRF Controls:**
   - **Migration `0006_model_registry` (`0005 -> 0006`):** `model_registry` table (`unique(alias)`, partial unique index ensuring `<= 1` active `is_default` per scope, `config_version`, `REVOKE ALL FROM PUBLIC, vk_monitoring_user`), SQLAlchemy model, schema validation.
   - **LiteLLM Sync & Security:** Confirm exact `store_model_in_db` reload latency / isolated sync helper (keeping `LITELLM_ADMIN_KEY` out of persistent `fastapi`), implement pinned-IP SSRF transport + `follow_redirects=False` + `EXTERNAL_VLLM_ALLOWED_CIDRS` + static-IP/egress guard for `litellm`, rate-limited bounded health probes, safe deactivation draining, Admin `/api/v1/admin/models` CRUD + `AdminModelsPage.tsx`.
2. **Phase H3 — Streaming Quota Fix + SSE Streaming + OpenAI `/v1/*` Compatibility:**
   - **Quota Pre-Requisites:** Fix `_SETTLE_QUOTA_LUA` (`UNKNOWN -> RECONCILED` for `allow_expired_recovery`), fix `settle_completed_request_transactionally` / `settle_zero_token_failure_transactionally` duplicate-outcome lookup, add `extend_reservation_lease` heartbeat (`RESERVED`/`INFERENCE_RUNNING`).
   - **Gateway & Nginx:** Add `stream_chat_completion` (`stream_options: {"include_usage": true}`), `resolve_openai_compat_caller` (`/v1/models`, `/v1/chat/completions`), Nginx `/v1/` + `proxy_buffering off`. Pass all `6` streaming failure tests + `/v1/*` compatibility matrix.
3. **Phase H4 — Server Ops, Verified Backup/Restore & Release Gate:**
   - Fix `scripts/backup.sh` multi-profile support (+ B1 snapshot/SQLite WAL hooks), create & verify `scripts/restore.sh` on disposable DB volumes, add `scripts/install-prod.sh`, `scripts/upgrade.sh`, `deploy/nginx/prod-tls.conf`, and `scripts/validate-hosting.sh` (including mock + Ollama + simulated external `vLLM` + Steps 1–7 regression).

---

## 12. Risks, Blockers & Decisions Requiring Approval Before H2

1. **Decision 1 — Preferred LiteLLM Sync Pattern Without Violating `fastapi` Key Separation:**
   - Approve keeping `fastapi` `LITELLM_GATEWAY_KEY`-only and synchronizing `model_registry -> LiteLLM` via **`store_model_in_db: true` populated by a short-lived/isolated sync script or internal sync command** (`scripts/sync-litellm-models.sh`) OR adding an explicit internal sync boundary rather than exposing `LITELLM_ADMIN_KEY` inside `fastapi` env.
2. **Decision 2 — Scope of `external_vllm` Hostnames vs IP Literals:**
   - Because `litellm` itself opens the upstream inference socket using standard Python libraries, decide whether H2 requires **static private IP literals** (eliminating DNS rebinding at both FastAPI and LiteLLM completely) OR hostnames restricted via container firewall egress rules. *(Recommended: accept IP literals directly in `api_base` for `external_vllm`, plus TLS SNI host if HTTPS used!)*
3. **Decision 3 — Migration Numbering Confirmation (`0006_model_registry` First):**
   - Confirm `0006_model_registry` lands first under Track H, so existing Track B1 (`Step 8.1`) draft migrations (`0006`–`0008`) will shift cleanly to `0007`–`0009` when Track B1 plans are reconciled after Track H.
4. **Hardware Blocker (External to Track H):** Track C live `Qwen4` GPU execution stays hardware-gated pending college Ubuntu GPU server access; H2–H4 validate against `mock_llm`, `ollama qwen3.5:2b`, and an isolated simulated OpenAI-compatible vLLM endpoint container.
