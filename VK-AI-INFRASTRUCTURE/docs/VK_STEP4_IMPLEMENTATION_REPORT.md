# VK Campus AI — Step 4 Implementation Report

**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Baseline Commit Preserved:** `29528a05c1c60d1692c2416ec51cf9c4ae254f69` (`main`)  
**Scope:** Phases 1–10 — Centralized Authentication, Session Rotation, Server-Side RBAC, Admin User Management, React + TypeScript Portal & Unprivileged Nginx Integration  

---

## 1. Architecture Summary

Step 4 adds centralized campus identity, role-based access control, and a web portal while keeping all completed Step 1–3 components intact:

`Browser -> Nginx frontend (127.0.0.1:3001:8080, edge_net only) -> FastAPI Control Plane (127.0.0.1:8000, control_net + gateway_net) -> LiteLLM (gateway_net) -> mock_llm / Ollama / future vLLM`

Internal credentials (`LITELLM_GATEWAY_KEY`, `LITELLM_ADMIN_KEY`, `LITELLM_TEST_KEY`, `JWT_SECRET_KEY`, `CSRF_SECRET_KEY`, `DATABASE_URL`) never leave backend server/container environments and are never exposed to the browser bundle or frontend API responses.

---

## 2. Implemented Components

### Phase 1 — Database Schema & Append-Only Audit Foundation
- [backend/app/models/auth.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/models/auth.py): SQLAlchemy ORM models `User`, `RefreshSession`, and `AuthAuditLog`.
- [backend/alembic/versions/0002_auth_rbac_users.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/alembic/versions/0002_auth_rbac_users.py):
  - `users`: UUID PK (`gen_random_uuid()`), normalized unique lowercase email (`email = lower(btrim(email))`), nullable unique `campus_id`, role check (`student | teacher | admin`), `password_hash`, `token_version`, `is_active`, `is_locked`, `failed_login_attempts`, `locked_until`, `must_change_password`, `created_by`, nullable `last_login_at`, `created_at`, `updated_at`.
  - `refresh_sessions`: SHA-256 `token_hash` uniqueness, `family_id`, `parent_session_id`, `replaced_by_session_id`, `ip_address`, `user_agent`, `expires_at`, `revoked_at`, `revocation_reason`.
  - `auth_audit_logs`: append-only table with `REVOKE UPDATE, DELETE, TRUNCATE ... FROM vk_app_user` plus PostgreSQL triggers `trg_auth_audit_logs_append_only` (`BEFORE UPDATE OR DELETE`) and `trg_auth_audit_logs_no_truncate` (`BEFORE TRUNCATE`) executing `prevent_auth_audit_log_mutation()`.

### Phase 2–3 — Cryptography, Rate Limiting, JWT, Sessions & CSRF
- [backend/app/auth/passwords.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/auth/passwords.py): Argon2id (`time_cost=3`, `memory_cost=65536` KiB, `parallelism=1`), dummy verification for unknown emails, email normalization, and password complexity validation.
- [backend/app/auth/rate_limit.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/auth/rate_limit.py): Right-to-left `resolve_client_ip` trusting `X-Forwarded-For` solely from `TRUSTED_PROXY_CIDRS`; Redis per-IP and per-(IP, normalized email) throttling using SHA-256 hashed keys with graceful degradation on Redis failure.
- [backend/app/auth/jwt.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/auth/jwt.py): HS256 15-minute access JWT with required claims (`sub`, `sid`, `role`, `tv`, `jti`, `type=access`, `iss=vk-campus-ai`, `aud=vk-campus-portal`, `iat`, `nbf`, `exp`) and `JWT_PREVIOUS_SECRET_KEY` rotation verification.
- [backend/app/auth/csrf.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/auth/csrf.py): Integrity-protected HMAC double-submit `vk_csrf_token` / `X-CSRF-Token` constant-time verification plus strict `Origin` / `Referer` validation against `FRONTEND_ORIGINS` (rejects requests missing both).
- [backend/app/auth/sessions.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/auth/sessions.py):
  - `validate_access_token_session`: validates JWT signature/claims, Redis `auth:revoked:jti:{jti}` (fails closed HTTP `503` when `AUTH_REVOCATION_FAIL_CLOSED=true`), PostgreSQL `RefreshSession` active/unrevoked state (`sid`), and user active/unlocked/role/`token_version`.
  - `rotate_refresh_session`: `SELECT ... FOR UPDATE` row locking on refresh session + replay reuse detection revoking the entire `family_id` and bumping `token_version`.
  - `revoke_single_session`: revokes current `sid` + blacklists `jti` without bumping `token_version`.
  - `revoke_all_user_sessions`: revokes all active sessions + increments `token_version`.

### Phase 4–7 — Protected APIs & Bootstrap CLI
- [backend/app/api/auth.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/auth.py): `/api/v1/auth/login`, `/refresh`, `/logout`, `/logout-all`, `/me`, `/change-password`. Default browser mode sets `vk_refresh_token` (`HttpOnly`, `SameSite=Lax`, `Path=/api/v1/auth`) + `vk_csrf_token` and omits `refresh_token` from JSON; `/api/v1/auth/*` responses carry `Cache-Control: no-store`.
- [backend/app/api/portal.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/portal.py): `GET /api/v1/portal/overview` returning sanitized workspace state, active session count, allowed models, and `quota_engine_status="step5_6_pending"`.
- [backend/app/api/chat.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/chat.py): `POST /api/v1/chat/completions` enforcing active/unlocked JWT + session, blocking `must_change_password` users (`403`), restricting `vk-campus-reasoning` for `student` (`403` when `STUDENT_ALLOW_REASONING=false`), checking deployment allowlist (`400`), and forwarding via `invoke_chat_completion`.
- [backend/app/api/admin.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/api/admin.py): Admin-only endpoints `/users` (`GET`, `POST`, `GET /{id}`, `PATCH /{id}` with advisory lock serialization `pg_advisory_xact_lock(88420402)`, self-protection, and last-admin protection), `/reset-password`, `/revoke-sessions`, `/audit-logs`, `/system/overview`.
- [backend/app/cli.py](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/backend/app/cli.py) & [scripts/bootstrap-admin.sh](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/scripts/bootstrap-admin.sh): Least-privilege initial admin provisioning using runtime `DATABASE_URL` (`vk_app_user`) and advisory transaction lock `pg_advisory_xact_lock(88420401)`.

### Phase 8–9 — Offline React Portal & Unprivileged Nginx Integration
- [frontend/](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend): React 18 + TypeScript + Vite + Tailwind CSS using locally bundled `@fontsource/plus-jakarta-sans`, `@fontsource/jetbrains-mono`, and `lucide-react` (zero runtime external CDN calls), implementing the Bright Yellow (`#FACC15`), Soft Cream (`#FFFBEB`), Charcoal (`#1E293B`), White/Light Grey (`#F8FAFC`/`#F3F4F6`/`#FFFFFF`) UI theme.
- [frontend/src/lib/apiClient.ts](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/src/lib/apiClient.ts): Memory-only access JWT store, double-submit CSRF header attachment, and `singleFlightRefresh()` deduplication across concurrent requests.
- [frontend/Dockerfile](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/Dockerfile) & [frontend/nginx.conf](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/frontend/nginx.conf): Multi-stage build using pinned `node:22-alpine@sha256:2dcba0c1231f6aeb65339ab6c76a46f4c1e5f697de5a48243abdcbf50edbc498` and `nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0`, running as UID `101` on port `8080`, mapped strictly to `127.0.0.1:3001:8080` in [docker-compose.yml](file:///d:/Desktop/docker_sateup/idea_and_doqumantion_of_capus_/VK-AI-INFRASTRUCTURE/docker-compose.yml) (keeping host port `3000` free for unrelated `vectorless-grafana`).
