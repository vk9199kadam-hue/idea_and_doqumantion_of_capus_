# VK Campus AI — Phase H4 Operations Automation & Release Preparation Report

**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Canonical Git Root:** `D:\Desktop\docker_sateup\idea_and_doqumantion_of_capus_`  
**Branch:** `main`  
**Preserved Base HEAD:** `949bbb501e6b7c59f9306717ea5363b1a1264c06` (`feat(hosting): implement Phase H2 model registry and Phase H3 SSE/OpenAI API`)  
**Alembic Current / Heads:** `0006_model_registry (head)` *(verified unchanged)*  
**Status:** **H4 IMPLEMENTATION COMPLETE (LAPTOP/STAGING VERIFIED; GPU & PHYSICAL SERVER DEPLOYMENT REMAIN HARDWARE-GATED)**  
**Date:** 2026-12-16  

---

## 1. Deliverables Summary

| Sub-Stage | Artifact(s) | Purpose |
|---|---|---|
| **Shared Ops Library** | [common.sh](scripts/lib/common.sh) | Safe non-evaluating `.env` parser, secret strength validation (`>=32` bytes), profile/compose arg resolution (`laptop`, `laptop-demo`, `external`, `nvidia`, `--monitoring`), SHA-256 checksum verification |
| **H4.1 Install Automation** | [install-prod.sh](scripts/install-prod.sh) | Ubuntu 22.04/24.04 preflight, Docker/Compose v2 check, utility/CPU/RAM/disk/port checks, OS CSPRNG secret generation (`0600`, non-overwrite by default), TLS cert/key validation, Compose validation |
| **H4.2 Safe Upgrade** | [upgrade.sh](scripts/upgrade.sh) | Config verification, immutable `@sha256` & registry enforcement, pre-upgrade backup + checksum gate, `alembic upgrade head`, tiered rollout, `/health/ready` wait, post-upgrade smoke checks, non-destructive failure handling |
| **H4.3 Backup & Restore** | [backup.sh](scripts/backup.sh), [restore.sh](scripts/restore.sh) | Profile-aware PostgreSQL dumps (`vk_ai_db`, `litellm_db`), safe config capture (zero secrets), optional Redis RDB, honest Track B1 hooks (`qdrant`, `mcp_replay_ledger`), SHA-256 manifests, target/overwrite-gated restoration & smoke checks |
| **H4.4 TLS & Hardening** | [prod-tls.conf](deploy/nginx/prod-tls.conf), [docker-compose.prod-tls.yml](deploy/nginx/docker-compose.prod-tls.yml), [.env.production.example](.env.production.example), [.gitignore](.gitignore), [docker-compose.monitoring.yml](docker-compose.monitoring.yml), [production-firewall-and-preflight.md](docs/production-firewall-and-preflight.md), [production-deployment-security.md](docs/production-deployment-security.md) | HTTPS-only TLS 1.2/1.3 ingress (`80->443` `301`), HSTS, strict headers, unbuffered SSE (`/v1/`, `/api/v1/chat/completions`), `AUTH_COOKIE_SECURE=true`, firewall rules, cert key UID `101` handling |
| **H4.5 Unified Validation** | [validate-hosting.sh](scripts/validate-hosting.sh), [test_h4_ops.py](scripts/tests/test_h4_ops.py), [test_step_h2_model_registry.py](backend/tests/test_step_h2_model_registry.py) | Unified profile-aware validation coordinator (`PASS` / `FAIL` / `SKIP` / `BLOCKED`), full H4 automated & disposable restore test suite, H2 monitoring-role schema-qualification fix (`public.{tbl}`) |

---

## 2. Detailed Architecture & Design

### H4.1 — Production Installation (`scripts/install-prod.sh`)
- **System Preflight:** Validates Ubuntu `22.04` or `24.04` (from `/etc/os-release` or test fixture `VK_OS_RELEASE_FILE`), Docker Engine connectivity, Docker Compose `v2+`, required utilities (`bash`, `docker`, `python3`, `openssl`, `sha256sum`, `curl`, `df`, `nproc`), minimum CPU/RAM/disk resources, and unbound host ports (`80`, `443`). Never silently runs `apt` package installs or downloads model weights.
- **Secret Generation:** Uses Python OS CSPRNG (`secrets.token_urlsafe(48)`, `>= 32` bytes) to populate empty/placeholder credentials and synchronizes derived DSNs (`DATABASE_URL`, `MIGRATION_DATABASE_URL`, `TEST_DATABASE_URL`, `REDIS_URL`, `LITELLM_DATABASE_URL`). Preserves existing strong secrets unless `--overwrite-secrets --confirm-overwrite-secrets` are both specified. Writes atomically via `0600` temp file replacement, verifies `0600`/`0400` permissions + ownership, verifies `.env` is ignored by Git when inside the repository, and never logs secret values.
- **TLS & GPU-Free Prep:** Validates PEM cert readability, >24h validity, `0600`/`0400` private key permissions, and cert/key public-key match via `openssl`. Supports `--prepare-only` and `--profile external` / `laptop` without local GPU or Qwen4 weights.

### H4.2 — Safe Upgrade Workflow (`scripts/upgrade.sh`)
1. Loads `.env` safely, verifies production invariants (`AUTH_COOKIE_SECURE=true` when `APP_ENV=production`), and validates Docker Compose config.
2. Parses resolved `docker compose config` and Dockerfiles to require immutable `@sha256:` digests on all external images and base `FROM` lines, rejecting `:latest` and unapproved registries. Correctly catches unpinned `nvidia` GPU placeholders (`vllm/vllm-openai:qwen4`, `dcgm-exporter`) until Step 3B.1 digest pinning.
3. Invokes `scripts/backup.sh` and verifies `SHA256SUMS`, `metadata.json`, and SQL dump completion markers **before** mutating containers or schemas.
4. Starts data tier (`postgres`, `redis`, `litellm_db`), records pre-upgrade Alembic revision, and executes `alembic upgrade head` using `MIGRATION_DATABASE_URL`.
5. Rolls gateway (`llm_egress_proxy`, backend, `litellm`, `litellm_sync`), control plane (`fastapi`), and edge (`frontend`) services in controlled order, waits up to `VK_READY_TIMEOUT_SECONDS` for `fastapi /health/ready`, and runs live/ready/`nginx-health`/`/v1/models` `401` smoke tests + Alembic head verification.
6. On failure (`EXIT` handler), preserves persistent volumes, never auto-runs `alembic downgrade`, preserves the verified pre-upgrade backup path, and emits safe container status diagnostics without leaking secrets.

### H4.3 — Profile-Aware Backup & Restore (`scripts/backup.sh`, `scripts/restore.sh`)
- **Backup Coverage:** Creates unique timestamped directories (`0700`, files `0600`), dumps `vk_ai_db` (`--clean --if-exists`) and `litellm_db` (`--clean --if-exists --no-owner`), captures non-secret templates (`docker-compose*.yml`, `.env.example`, `.env.production.example`, `litellm/config/*.yaml`, `nginx.conf`, `deploy/`), captures optional Redis RDB (`redis-cli --rdb -`), records PostgreSQL/Alembic/profile metadata in `metadata.json`, and checks Track B1 presence (`qdrant` storage snapshot + `mcp_relay` SQLite `.backup` WAL snapshot) — reporting `not_present` honestly (`backed_up: false`) when absent rather than fabricating backups.
- **Security & Integrity:** Verifies zero `.env`, `*.env`, `*.key`, or `*.pem` files exist in backup output, scans all backed-up files for plaintext runtime secret values, generates `SHA256SUMS`, and re-verifies checksums + SQL dump completion markers (`-- PostgreSQL database dump complete`). Handles WSL DrvFs hosts with an explicit POSIX-mode warning while strictly enforcing `0700` on native Linux filesystems.
- **Restore Safety & Consistency:** Refuses execution without `--backup-dir`, `--target-project <project>`, `--confirm-overwrite`, and (when `APP_ENV=production`) `--allow-production-restore`. Verifies checksums and dump markers before any mutation, waits for PostgreSQL TCP `127.0.0.1:5432` readiness after first-boot `initdb` restarts, stops app writers, ensures `vk_monitoring_user` role compatibility if present in dumps, restores both `vk_ai_db` and `litellm_db` (`ON_ERROR_STOP=1`), brings containers online (`--no-build`), verifies `0006_model_registry (head)` + 4 core tables, and executes `/health/live`, `/health/ready`, and `/v1/models` `401` smoke checks.

### H4.4 — Production TLS & Nginx Hardening
- **`deploy/nginx/prod-tls.conf` & `docker-compose.prod-tls.yml`:** Forces HTTP `:80` (`8080`) -> `301 https://$host$request_uri`, terminates TLSv1.2/TLSv1.3 on `:443` (`8443`, HTTP/2), removes host port `8000` binding on `fastapi`, adds `Strict-Transport-Security`, sets `X-Forwarded-Proto https`, blocks `/metrics`, `/prometheus/`, `/alertmanager/`, `/api/v1/admin/monitoring/auth-check`, `/docs`, `/redoc`, and `/openapi.json` (`404`), preserves `/_internal_grafana_auth` + untrusted header stripping + optional campus-CIDR restriction comments, and retains `proxy_buffering off;`, `proxy_cache off;`, `proxy_request_buffering off;`, `proxy_read_timeout 300s;`, and `X-Accel-Buffering: no` for SSE streaming on `/v1/` and `/api/v1/chat/completions`.
- **`.env.production.example`:** Locks `APP_ENV=production`, `AUTH_COOKIE_SECURE=true`, `ENABLE_DEV_GATEWAY_ROUTE=false`, `EXTERNAL_VLLM_ALLOW_HTTP=false`, HTTPS `FRONTEND_ORIGINS`, production-only `ALLOWED_GATEWAY_MODELS` (no `vk-demo-qwen35`), and `GRAFANA_ROOT_URL` interpolation support.

### H4.5 — Unified Validation (`scripts/validate-hosting.sh`)
- Coordinates multi-profile Compose syntax validation, profile mutual-exclusion checks, container health, internal Docker network isolation (`control_net`, `gateway_net`, `litellm_db_net`, `inference_net`, `monitoring_net`, `postgres_exporter_net`, `redis_exporter_net`, `grafana_net`), zero public internal ports, FastAPI `LITELLM_ADMIN_KEY`/`TEST_KEY`/`SALT_KEY` absence, `/health/live` + `/health/ready`, Alembic `0006_model_registry (head)`, live Nginx headers & `/v1/` fail-closed routing, zero-CDN offline frontend assets, full backend `pytest` suite (`POSTGRES_EXPORTER_PASSWORD` forwarded so zero tests skip), `llm_egress_proxy` tests, frontend Docker builder (`npm test && npm run build`), H4.1/H4.2 tests, live H4.4 TLS container test (`--with-tls-test`), live backup verification + H4.3 disposable restore (`--with-restore-test`), and log secret-hygiene scan.
- Outputs explicit `PASS` / `FAIL` / `SKIP` / `BLOCKED` counters without ever counting skipped or hardware-blocked checks as `PASS`.

---

## 3. Verified Test & Restore Evidence

### Unified Hosting Validation (`./scripts/validate-hosting.sh --profile laptop --monitoring --with-tls-test --with-restore-test`)
- **Result:** **`PASS: 17 | FAIL: 0 | SKIP: 0 | BLOCKED: 1`** (Exit code `0`, 9m26s)
- **Backend Full Regression Suite (`pytest -q` inside `fastapi` with `TEST_DATABASE_URL`, `LITELLM_TEST_KEY`, `POSTGRES_EXPORTER_PASSWORD`):** **`290 passed, 0 failed, 0 skipped`** (`21` upstream `httpx` deprecation warnings).
  - *Note:* Forwarding `POSTGRES_EXPORTER_PASSWORD` surfaced a latent missing schema qualifier (`FROM {tbl}` -> `FROM public.{tbl}`) at [test_step_h2_model_registry.py](backend/tests/test_step_h2_model_registry.py#L280), which was corrected so PostgreSQL `42501` InsufficientPrivilege verification passes under active `vk_monitoring_user` isolation.
- **`llm_egress_proxy` Unit Tests:** **PASS**.
- **Frontend Builder (`docker build --target builder -f frontend/Dockerfile frontend`):** **PASS** (Vitest + TypeScript + Vite production build).
- **H4.1 `install-prod.sh` Tests (`TestH41InstallProd`):** **7 / 7 PASS** (Ubuntu 22.04/24.04 checks, Compose v2 check, weak/missing env rejection, >=32-byte CSPRNG secret generation + `0600` + zero stdout/stderr secret leak, existing secret preservation + `--confirm-overwrite-secrets` guard, TLS key perm/cert-mismatch checks, insufficient RAM rejection).
- **H4.2 `upgrade.sh` Tests (`TestH42Upgrade`):** **7 / 7 PASS** (controlled rollout order, backup failure & corrupt checksum abort before migration, safe migration failure stop without auto-downgrade or `-v`, `/health/ready` timeout without false rollback, `:latest` rejection, real `nvidia` compose placeholder digest detection).
- **H4.3 Backup & End-to-End Disposable Restore (`TestH43BackupAndRestore`):** **2 / 2 PASS**
  - Refused missing `--target-project`, missing `--confirm-overwrite`, and production `APP_ENV` without `--allow-production-restore`.
  - Executed real `scripts/backup.sh --profile laptop --monitoring` against live `vk_ai_db` and `litellm_db`: verified `0700` dir / `0600` dumps on ext4 `/tmp`, zero `.env`/secrets, `metadata.json` accurately marking absent B1 `qdrant` & `mcp_replay_ledger` as `not_present`, and rejection of tampered dump `SHA256SUMS`.
  - Executed real `scripts/restore.sh` against fresh isolated project `vk_h43_disposable_restore` with disposable PostgreSQL & Redis volumes (`no_host_ports.yml` override reusing prebuilt images): verified `0006_model_registry (head)`, `4` core tables, exact `users` row count parity against live `vk_ai_db`, and live `/health/live`, `/health/ready`, `/v1/models` `401` smoke checks inside the restored stack before tearing down ONLY the disposable project and volumes.
- **H4.4 Live Production TLS Container Test (`TestH44ProductionTLS`):** **2 / 2 PASS**
  - Validated `.env.production.example` + `install-prod.sh --generate-secrets` (`APP_ENV=production`, `AUTH_COOKIE_SECURE=true`, HTTPS `FRONTEND_ORIGINS`, exclusion of `vk-demo-qwen35`) and `docker-compose.prod-tls.yml` resolved config (`80`/`443` published on `frontend`, zero ports on `fastapi`/DB/Redis/LiteLLM).
  - Ran live `nginxinc/nginx-unprivileged:1.27-alpine` container with `prod-tls.conf` + self-signed test cert: verified `nginx -t`, HTTP `301 -> https://`, HTTPS `HTTP/2 200` with `Strict-Transport-Security`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Content-Security-Policy`, and `404` on `/metrics`, `/prometheus/`, `/alertmanager/`, `/api/v1/admin/monitoring/auth-check`, `/docs`, `/redoc`, `/openapi.json`.
- **H4.5 Validation Suite (`TestH45ValidateHosting`):** **2 / 2 PASS** (explicit `SKIP` / `BLOCKED` accounting without inflating `PASS`, `nvidia` hardware-gate non-zero exit when unapproved).
- **Compatibility Validation (`./scripts/validate-step4.sh`):** **PASS** (`1/8`–`8/8` complete; note `validate-step1/2.sh` internally omit `POSTGRES_EXPORTER_PASSWORD`, yielding `286 passed, 4 skipped` there while `validate-hosting.sh` achieves `290 passed, 0 skipped`).

---

## 4. Known Limitations & Remaining Production Requirements

1. **Laptop Staging vs Physical Production Server:** All checks executed in WSL2 Ubuntu against the Docker `laptop` + `monitoring` stack and isolated disposable containers/volumes (`BLOCKED: 1` for Track C NVIDIA GPU Qwen4 inference). Laptop mock verification does **not** prove physical GPU server readiness or college TLS CA/firewall integration.
2. **Host Filesystem Mode Bits on Windows DrvFs:** Running `backup.sh` directly into `/mnt/d/.../backups/` on Windows WSL2 DrvFs preserves functionality but relies on NTFS permissions (`backup.sh` logs an explicit warning); strict `0700`/`0600` enforcement activates natively on Ubuntu ext4/xfs/btrfs servers and `/tmp` tests.
3. **Production Deployment Pre-Cutover Checklist (Hardware-Gated):**
   - Execute Step 3B.1 physical Ubuntu 22.04/24.04 + `nvidia-smi` + `nvidia-ctk` hardware audit on the college GPU server.
   - Pin immutable `@sha256:` digests for `VLLM_IMAGE` and `DCGM_EXPORTER_IMAGE` before running `./scripts/upgrade.sh --profile nvidia`.
   - Install CA-issued TLS cert (`0644`) and private key (`0400`, UID `101`) at `/etc/vk-ai/certs/`, configure UFW (`443`, `80`, restricted SSH `22`), set `TRUSTED_PROXY_CIDRS`, and run `./scripts/install-prod.sh` + `./scripts/validate-hosting.sh --profile nvidia --monitoring --with-tls-test`.
   - Activate Qdrant and MCP replay SQLite backup/restore paths when Track B1 (`Step 8.1+`) is implemented.
