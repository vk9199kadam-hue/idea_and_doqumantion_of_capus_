# VK Campus AI — Step 6 Implementation Notes & Technical Guardrails

**Phases Covered:** Phases 6.1–6.10 (Atomic Quota Engine, Durable Ledger, Outbox Recovery & Quota Portal UI)  
**Canonical Completion Report:** [VK_STEP6_FINAL_COMPLETION_REPORT.md](VK_STEP6_FINAL_COMPLETION_REPORT.md)

---

## 1. Deployment-Wide Safety Ceilings & Configurable Starting Defaults

All Step 6 RPM, TPM, daily token, monthly token, and max-output-token defaults loaded in [backend/app/core/config.py](../backend/app/core/config.py) and [.env.example](../.env.example) are **configurable starting baselines**, not fixed campus-wide limits. Final college production quotas must be calibrated against measured college GPU capacity during Step 3 Track 3B benchmarking.

Startup configuration validation (`Settings.validate_step6_quota_settings()`) rejects:
- Any zero (`0`), negative (`< 0`), boolean, float, non-numeric, or unbounded quota limit.
- Invalid lease/heartbeat timing (`lease < 30s` or `> 3600s`, `heartbeat < 5s` or `> 600s`, or `heartbeat * 2 > lease`) and outbox/reconciliation bounds.
- Any Tier 1, Tier 2, or Role (`student`, `teacher`, `admin`) default exceeding its `STEP6_CEILING_MAX_*` upper bound (`RPM`, `TPM`, `DAILY_TOKENS`, `MONTHLY_TOKENS`, `OUTPUT_TOKENS`), or `monthly < daily`.

---

## 2. Mandatory Technical Corrections for Phases 6.2–6.5

### A. Offline Pre-Inference Input Token Estimation
- **Never** rely on `UTF-8 bytes / 3` as a guaranteed upper bound across Unicode/CJK/emoji/punctuation-heavy prompts.
- **Preferred path:** Use a pinned, offline tokenizer asset bundled into the backend build image (zero external Hugging Face or internet downloads during runtime).
- **Safe offline fallback:** When an exact model tokenizer is unavailable for a configured alias, use a deterministic worst-case input-representation bound (e.g., full UTF-8 byte count `len(text.encode("utf-8"))` plus fixed per-message/role/framing overhead) so estimation cannot underestimate supported byte-fallback BPE representations.
- Clamped output reserve remains `effective_max_output_tokens = min(requested_or_default_max_tokens, policy.max_output_tokens, STEP6_CEILING_MAX_OUTPUT_TOKENS)`.

### B. Versioned Epoch & Concurrency-Safe Redis Rebuild
- Redis recovery (`reconcile_redis_from_postgres`) acquires a distributed lock (`quota:reconcile:lock`) and advances a versioned `quota:epoch` alongside a PostgreSQL `REPEATABLE READ` snapshot watermark `T_snap`.
- Concurrent live reservations and settlements running after `T_snap` record epoch-tagged adjustments keyed by `request_id` so the snapshot baseline swap preserves live post-`T_snap` deltas instead of overwriting them.
- `quota_outbox_events` reconciliation checks `rebuild_epoch` / `created_at <= T_snap` and `request_id` idempotency guards so stale pre-rebuild outbox rows never double-apply deltas onto freshly rebuilt counters.

### C. Usage Settlement & Ambiguous `UNKNOWN` Protection
- **Reasoning tokens:** `actual_total_tokens` uses `GatewayUsage.total_tokens` (`>= prompt_tokens + completion_tokens`); `reasoning_tokens` are stored for telemetry and **never double-counted**.
- **Pre-inference & clean zero-token failures (`FAILED`):** Only confirmed zero-token failures before upstream generation starts refund the full `reserved_total_tokens`.
- **Ambiguous requests (`UNKNOWN`):** Timeouts (`504`), mid-stream resets, or expired worker leases (`INFERENCE_RUNNING`) transition to `UNKNOWN` and **retain their `reserved_total_tokens`** until explicit verified settlement—never auto-refunding potentially consumed GPU tokens.

---

## 3. Phase 6.3 Token Estimator, Redis Key Schema & Epoch Strategy

### A. Offline Token Estimator Contract (`backend/app/services/token_estimator.py`)
- **Tokenizer Priority:** Prefers a pinned local offline tokenizer (`PINNED_TOKENIZER_MANIFEST`) when pre-bundled locally with zero network downloads. When unavailable in minimal builds, deterministically uses `conservative_utf8_byte_fallback` (`PER_MESSAGE_FRAMING_TOKENS = 12`, `CONVERSATION_PRIMING_TOKENS = 16`, `STRUCTURED_TEXT_PART_OVERHEAD_TOKENS = 4`, 1 token per UTF-8 byte).
- **Supported vs. Rejected Message Payloads:**
  - Supported: Non-empty message list matching `GatewayChatRequest` (`role in {"system", "user", "assistant", "tool"}`, `content: str`, or explicitly structured `[{"type": "text", "text": "..."}]` text parts).
  - Rejected (`UnsupportedMessageRepresentationError`): `tool_calls`, `function_call`, multimodal payloads (`image_url`, `input_audio`, `audio`, `attachments`, `images`, `media`, non-text parts), empty `messages=[]`, empty structured part lists, unknown keys, or invalid roles.

### B. Redis Quota Key Schema (`backend/app/services/quota_engine.py`)
All identifiers use deterministic scope IDs (`key:{api_key_id}`, `user:{user_id}`) with zero raw API keys, JWTs, or prompts:
- `quota:epoch` — Versioned monotonic integer epoch initialized to `1`.
- `quota:res:{request_id}` — Reservation hash (`status`, `epoch`, `reserved_input`, `reserved_output`, `reserved_total`, `quota_day`, `quota_month`, `reserved_ms`, `lease_expires_ms`, `scopes`, `settled_outcome`, `actual_total`).
- `quota:rpm:{scope}` — Sliding 60s `ZSET` keyed by unique `request_id` (`TTL 120s`).
- `quota:tpm:{scope}` — Sliding 60s `ZSET` keyed by unique `request_id` (`TTL 120s`).
- `quota:tpm_tokens:{scope}` — `HASH` storing `request_id -> tokens` for collision-free pruning & settlement adjustment (`TTL 120s`).
- `quota:tpm_sum:{scope}` — Active 60s rolling token total (`TTL 120s`, clamped `>= 0`).
- `quota:daily:{scope}:{YYYY-MM-DD}` — UTC daily token total (`TTL 48h`).
- `quota:monthly:{scope}:{YYYY-MM}` — UTC monthly token total (`TTL 35d`).

### C. Phase 6.4 Concurrency & Rebuild Epoch Contract
- `_RESERVE_QUOTA_LUA` stamps active reservations with `quota:epoch` and tracks `quota_day` / `quota_month`.
- `_SETTLE_QUOTA_LUA` enforces single-execution idempotency (`RESERVED -> RECONCILED`), refuses stale/expired leases (`now_ms > lease_expires_ms -> LEASE_EXPIRED`, unless `allow_expired_recovery="1"` from the PostgreSQL stale sweeper), blocks settlement on `UNKNOWN`, and rejects epoch mismatches (`EPOCH_MISMATCH`) while keeping `orig_epoch` on in-flight reservations straddling a live rebuild.

---

## 4. Phases 6.4–6.10 Implemented Architecture & Operations Summary

- **PostgreSQL Schema (`0004_quota_and_usage_ledger`):**
  - `quota_policies`: `SELECT, INSERT, UPDATE, DELETE` granted to `vk_app_user`; enforces scope check constraints (`role_default`, `tier1_default`, `tier2_default`, `user_override`, `api_key_override`), finite positive bounds, and `monthly_token_limit >= daily_token_limit`.
  - `inference_requests`: state transition trigger (`enforce_inference_request_transition()`) across `CREATED -> RESERVED -> INFERENCE_RUNNING -> COMPLETED | FAILED | REJECTED_QUOTA | UNKNOWN`; `vk_app_user` granted `SELECT, INSERT, UPDATE` only.
  - `usage_ledger_events`: immutable append-only (`prevent_usage_ledger_mutation()` blocks `UPDATE`/`DELETE`/`TRUNCATE` for all roles; `vk_app_user` granted `SELECT, INSERT` only); enforces `total_tokens = input_tokens + output_tokens` (reasoning tokens never double-counted).
  - `quota_outbox_events`: unique `(request_id, event_type)` constraint; processed via `FOR UPDATE SKIP LOCKED` exponential backoff worker (`dead_letter` after `quota_outbox_max_attempts`).
- **Gateway & Chat Enforcement (`POST /api/v1/chat/completions`):**
  - Rejects `200 OK` responses missing valid non-negative integer `usage.prompt_tokens`/`completion_tokens` in `llm_gateway.py` (`ambiguous_upstream_outcome=True` -> `UNKNOWN`, never `0`).
  - Returns standardized `429` envelopes (`rate_limit_exceeded` / `token_limit_exceeded`) + telemetry headers (`Retry-After`, `X-Request-ID`, `X-RateLimit-*`, `X-Quota-*`) without invoking LiteLLM, `409 duplicate_request_id` on duplicate request IDs, and `503 quota_backend_unavailable` on fail-closed Redis outages.
- **APIs & React Portal UI:**
  - User endpoints (`GET /api/v1/user/usage`, `GET /api/v1/user/api-keys/{key_id}/usage`, `GET /api/v1/portal/overview`) and admin governance endpoints (`GET /api/v1/admin/quotas/policies`, `PUT .../policies/role/{role_name}`, `PUT`/`DELETE .../users/{user_id}`, `PUT`/`DELETE .../api-keys/{key_id}`, `GET /api/v1/admin/usage/summary`, `POST /api/v1/admin/quotas/reconcile`).
  - React routes `/usage`, `/keys` (`Usage` modal showing shared owner budget), and `/admin/quotas` (`AdminQuotasPage`), rendering degraded warnings rather than showing unavailable counters as zero.
