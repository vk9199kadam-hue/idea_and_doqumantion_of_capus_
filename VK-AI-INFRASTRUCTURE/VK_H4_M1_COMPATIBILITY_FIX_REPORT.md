# VK Campus AI — H4.2 M1 Compatibility Fix Report

**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Canonical Git Root:** `D:\Desktop\docker_sateup\idea_and_doqumantion_of_capus_`  
**Branch:** `main`  
**Verified Base `HEAD`:** `949bbb501e6b7c59f9306717ea5363b1a1264c06` (`feat(hosting): implement Phase H2 model registry and Phase H3 SSE/OpenAI API`)  
**Alembic Current / Heads:** `0006_model_registry (head)`  
**Date:** 2026-12-16  
**Finding Resolved:** M1 from [VK_H4_GIT_COMMIT_READINESS_AUDIT.md](VK_H4_GIT_COMMIT_READINESS_AUDIT.md)  

---

## 1. Exact Files Modified

Strictly scoped to the two authorized implementation/test files plus this report:

1. [scripts/upgrade.sh](scripts/upgrade.sh) (`640` lines total; modified from `442` lines)
2. [scripts/tests/test_h4_ops.py](scripts/tests/test_h4_ops.py) (`1,201` lines total; modified from `934` lines)
3. [VK_H4_M1_COMPATIBILITY_FIX_REPORT.md](VK_H4_M1_COMPATIBILITY_FIX_REPORT.md) *(this report)*

Unmodified as required: `scripts/lib/common.sh`, `scripts/backup.sh`, `scripts/restore.sh`, `deploy/nginx/prod-tls.conf`, `deploy/nginx/docker-compose.prod-tls.yml`, `.env*`, all H2/H3 code, and all 10 excluded planning drafts.

---

## 2. Root Cause of M1

1. `scripts/upgrade.sh` did not accept `--compose-override PATH`, even though `scripts/lib/common.sh` (`vk_build_compose_args`) and `scripts/backup.sh` already supported a 4th Compose override argument (`--compose-override`).
2. Step `[8/8]` of `scripts/upgrade.sh` hardcoded `wget -q --spider http://127.0.0.1:8080/nginx-health` inside the `frontend` container. Under `deploy/nginx/docker-compose.prod-tls.yml` + `deploy/nginx/prod-tls.conf`, port `8080` returns `301 https://$host$request_uri` while active `/nginx-health` (`200 "ok\n"`) is served on `127.0.0.1:8081` and `8443 ssl`.

---

## 3. Implementation Details

### `--compose-override PATH` Support ([scripts/upgrade.sh](scripts/upgrade.sh#L56-L74))
- Parses `--compose-override PATH` before changing directory to `PROJECT_ROOT`, resolving relative paths from caller CWD (or `PROJECT_ROOT` fallback) via `os.path.realpath`.
- Rejects missing, empty, non-regular-file (e.g. directories), or unreadable override paths with non-zero exit before running any Docker or backup commands.
- Reuses `vk_build_compose_args "${PROFILE}" "${MONITORING}" "${PROJECT_NAME}" "${EXTRA_COMPOSE}"` from [scripts/lib/common.sh](scripts/lib/common.sh) without modifying `common.sh`, ensuring `-f <resolved_override>` applies consistently across `config`, `up`, `alembic`, `exec`, `port`, and `ps`.
- Forwards `--compose-override "${EXTRA_COMPOSE}"` to `scripts/backup.sh` in step `[3/8]`.

### Dynamic HTTP / Production TLS Health Check ([scripts/upgrade.sh](scripts/upgrade.sh#L450-L632))
- Reads the active Nginx configuration from the running `frontend` container (`cat /etc/nginx/conf.d/default.conf`) rather than hardcoding ports `8080`, `8081`, or `8443`.
- Parses top-level `server { ... }` blocks with brace-depth tracking and selects only server blocks exposing `location [=] /nginx-health` with `return 200` (ignoring redirect-only `return 301` servers; failing if zero valid `200` endpoints exist).
- **Normal HTTP server blocks:** Executes `wget -S -T 5` inside `frontend`, capturing HTTP status headers and body cleanly (`---VK_BODY---`), explicitly failing if the first HTTP status line is non-`200` or if any `301`/`302`/`303`/`307`/`308` redirect appears, and verifying response body equals `"ok"`.
- **Production TLS (`ssl`) server blocks:** Resolves the published host port via `vk_compose port frontend <port>`, determines `server_hostname` from `VK_TLS_SERVER_NAME` or `FRONTEND_ORIGINS`, constructs `ssl.create_default_context(cafile=VK_TLS_CA_CERT_PATH or VK_TLS_CERT_PATH)` with `verify_mode = ssl.CERT_REQUIRED` and `check_hostname = True` (never disabling TLS verification globally), opens a bounded `5.0s` TLS socket (`PinnedHTTPSConnection`), asserts HTTP status is `200` (explicitly rejecting `301`), and asserts body equals `"ok"`.

---

## 4. Added Regression Tests ([scripts/tests/test_h4_ops.py](scripts/tests/test_h4_ops.py))

Added 5 focused regression methods (alongside all 7 existing `TestH42Upgrade` tests) exercising M1 end-to-end:

1. `test_missing_and_invalid_compose_override_rejected` — non-existent file, directory path, and `chmod 000` unreadable file rejection.
2. `test_valid_compose_override_passed_consistently_across_ops` — verifies `-f <resolved_override>` is supplied to every `docker compose` command and `--compose-override <resolved_override>` is passed to `backup.sh`.
3. `test_http_301_redirect_rejected_as_readiness` — HTTP server responding `301 -> 200` is rejected cleanly.
4. `test_prod_tls_health_check_selection_and_https_verification` — runs `upgrade.sh` with `deploy/nginx/docker-compose.prod-tls.yml` & `prod-tls.conf` against an ephemeral real `http.server` TLS endpoint with SAN cert (`ai.campus.example`), confirming `127.0.0.1:8081` HTTP + `:8443` HTTPS `200 "ok\n"` pass without touching `:8080`.
5. `test_https_301_redirect_and_bad_cert_and_timeout_stop_safely` — confirms HTTPS `301` response, untrusted CA/cert mismatch (`CERT_REQUIRED`), and closed/failing HTTPS endpoint each abort safely with `"NO automatic downgrade or rollback executed"`.

---

## 5. Executed Test Commands & Results

1. **Shell Syntax Check & H4.2 Regression Suite (`TestH42Upgrade`, `task-6447`):**
   - Command: `bash -n scripts/upgrade.sh && python3 -m unittest scripts.tests.test_h4_ops.TestH42Upgrade -v`
   - Result: **12 / 12 PASS** in `13.501s` (`0` failures, `0` skipped).
2. **H4.1, H4.4 TLS & H4.5 Suites (`TestH41InstallProd`, `TestH44ProductionTLS`, `TestH45ValidateHosting`, `task-6448`):**
   - Command: `python3 -m unittest scripts.tests.test_h4_ops.TestH41InstallProd scripts.tests.test_h4_ops.TestH44ProductionTLS scripts.tests.test_h4_ops.TestH45ValidateHosting -v`
   - Result: **11 / 11 PASS** in `91.282s` (`0` failures, `0` skipped).
3. **Real Compose TLS Override Dry-Run:**
   - Command: `VK_TLS_CERT_PATH=/etc/ssl/certs/ca-certificates.crt VK_TLS_KEY_PATH=/etc/ssl/certs/ca-certificates.crt bash scripts/upgrade.sh --profile laptop --compose-override deploy/nginx/docker-compose.prod-tls.yml --dry-run`
   - Result: **PASS** (exit `0`, Compose syntax & pinned image validation passed).
4. **Git Hygiene (`git diff --check`):**
   - Result: Exited `0` across tracked files.

---

## 6. Untouched Scope & Remaining Low Findings

- **H2/H3 & Excluded Drafts:** Verified untouched (`git rev-parse HEAD` remains `949bbb501e6b7c59f9306717ea5363b1a1264c06`; tracked changes remain strictly the 4 files from the H4 manifest; all 10 excluded planning drafts remain untouched).
- **Remaining Low Findings (Deferred as Authorized):**
  - **L1:** `prod-tls.conf:7` comment (`0400/0440`) vs `install-prod.sh:588` (`0600`/`0400`).
  - **L2:** Explicit post-restore `litellm_db` SQL row-count query alongside `vk_ai_db` parity checks in `restore.sh` / `TestH43BackupAndRestore`.
  - **L3:** Nginx `add_header` override on JSON `/api/` and `/api/v1/auth/` blocks in `prod-tls.conf`.
