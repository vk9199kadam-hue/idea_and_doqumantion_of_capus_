# VK_STEP2_LITELLM_GATEWAY_IMPLEMENTATION_PLAN.md

**Organization:** VK Organization  
**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Phase:** Step 2 — LiteLLM Gateway Integration (Revised Final Plan)  
**Baseline:** Completed Step 1 (Windows local commit `eb4f75c`, GitHub Step 1 commit `68ccdec`)  
**Target Dev Environment:** Windows 11 + Docker Desktop + WSL2 (No NVIDIA GPU Required)  

---

## 1. Current Step 1 Architecture Findings

### Verified Facts (Planning Workspace on Mac)
* `/Users/apple/Desktop/1_vichar` contains the frozen V1.0 architecture ([VK_AI_INFRASTRUCTURE_PLAN.md](./VK_AI_INFRASTRUCTURE_PLAN.md)), Step 1 plan ([VK_STEP1_IMPLEMENTATION_PLAN.md](./VK_STEP1_IMPLEMENTATION_PLAN.md)), and master report ([VK_COMPLETE_MASTER_REPORT.md](./VK_COMPLETE_MASTER_REPORT.md)).
* V1.0 freezes the request path as `Nginx → FastAPI Control Plane → LiteLLM Gateway → vLLM → Qwen4-35B-A3B`.

### Step 1 Codebase Baseline (Windows Laptop — Inspect Before Editing)
* Step 1 (`VK-AI-INFRASTRUCTURE/`) is committed on the Windows laptop (`eb4f75c` / `68ccdec`) with `postgres`, `redis`, `fastapi`, `/health/*` endpoints, Alembic migrations, `vk_app_user` / `vk_migrator` DB isolation, and the 4 Docker networks (`edge_net`, `control_net`, `gateway_net`, `monitoring_net`).
* **Pre-Implementation Rule:** Before modifying any file in Step 2, inspect `git status`, `docker-compose.yml`, `backend/app/core/config.py`, `backend/app/main.py`, and `backend/tests/` on the Windows laptop.

---

## 2. Proposed Step 2 Architecture & Credential Flow

Step 2 implements **only** the internal `LiteLLM` AI Gateway, its dedicated virtual-key database (`litellm_db`), an async `FastAPI → LiteLLM` client, and a deterministic `mock_llm` upstream for GPU-free testing on Windows:

```text
[ External Clients / Campus Apps (via Nginx in prod) ]
         │  (Step 2 validation: Pytest / local FastAPI client)
         ▼
[ FastAPI Control Plane ]  (edge_net, control_net, gateway_net)
         │  Authorization: Bearer LITELLM_GATEWAY_KEY (restricted virtual key)
         │  + X-Request-ID / X-VK-Trace-Id
         ▼
[ LiteLLM AI Gateway ]     (gateway_net + litellm_db_net — ZERO host ports)
    │                  │
    │ (virtual keys)   │ (routes alias: vk-campus-default / fast / reasoning)
    ▼                  ▼
[ litellm_db ]    [ mock_llm ]
(litellm_db_net)  (gateway_net — deterministic test upstream; vLLM in Step 3)
```

### Mandatory Credential Separation & Virtual-Key Model Allowlists
LiteLLM restricts virtual keys via the `models` allowlist field so a key cannot invoke aliases outside its scope:

| Credential | Allowed Models (`models` field) | Where It Is Stored |
| :--- | :--- | :--- |
| `LITELLM_GATEWAY_KEY` | Only `vk-campus-default`, `vk-campus-fast`, `vk-campus-reasoning` | FastAPI server environment |
| `LITELLM_TEST_KEY` | Only `vk-test-*` aliases required by automated tests | Test environment/secret only (never in FastAPI runtime or frontend) |
| `LITELLM_ADMIN_KEY` | Administrative operations (`LITELLM_MASTER_KEY`) | LiteLLM only; provisioning workflow |

* **Authority Rule:** FastAPI remains the sole authority for VK user identity, Tier 1/Tier 2 policies, and durable quota accounting (Steps 4–6). LiteLLM handles inference routing only.

---

## 3. Dedicated LiteLLM Database Design

To persist LiteLLM virtual keys **without** sharing VK's application database or touching `control_net`:
* **Dedicated Container:** `litellm_db` (`postgres:16-alpine`, pinned digest) with persistent named volume `vk_litellm_pg_data`.
* **Dedicated Role & DB:** `LITELLM_DB_NAME=litellm_db` and restricted role `LITELLM_DB_USER=litellm_user` (never `vk_app_user` or `vk_migrator`). `litellm_user` receives only the permissions required to initialize and maintain LiteLLM's own tables and migrations inside `litellm_db`.
* **Complete Isolation:** LiteLLM has **zero** access to VK's `vk_ai` database, application tables, or usage ledger.
* **Backup & Recovery:** `scripts/backup.sh` dumps both `vk_ai` and `litellm_db` internally via `docker compose exec` (`pg_dump`) **without publishing either database's port to the host**. If `litellm_db` is lost, virtual keys can be restored from backup or re-provisioned via `LITELLM_ADMIN_KEY`.

---

## 4. Exact Docker Network & Service Topology

| Service | Attached Networks | Host Ports | Role in Step 2 |
| :--- | :--- | :--- | :--- |
| `fastapi` | `edge_net`, `control_net`, `gateway_net` | `127.0.0.1:8000` (laptop dev only) | VK Control Plane + async `llm_gateway.py` client |
| `postgres` (VK) | `control_net` (`internal: true`) | **None** | VK Step 1 state store (`vk_ai`) |
| `redis` (VK) | `control_net` (`internal: true`) | **None** | VK Step 1 cache/health store |
| `litellm` | `gateway_net` (`internal: true`), `litellm_db_net` (`internal: true`) | **None** | Internal AI Gateway (no access to `control_net` or internet) |
| `litellm_db` | `litellm_db_net` (`internal: true`) | **None** | Dedicated PostgreSQL for LiteLLM virtual keys |
| `mock_llm` | `gateway_net` (`internal: true`) | **None** | Deterministic mock OpenAI server (`--profile laptop` / test) |

* **Offline-First:** `gateway_net` and `litellm_db_net` are `internal: true` (zero outbound internet). `LITELLM_TELEMETRY=False`, `DO_NOT_TRACK=1`, and all configs/mock upstreams run 100% locally.

---

## 5. Proposed Service Configuration (`docker-compose.yml`)

* **`litellm` Service:**
  * **Image:** Pin `ghcr.io/berriai/litellm:<verified-version>@sha256:<verified-digest>` (verify exact tag/digest on Windows before pinning).
  * **Volumes:** `./litellm/config/config.yaml:/app/config.yaml:ro`.
  * **Environment:** `DATABASE_URL` (pointing to `litellm_db` as `litellm_user`), `LITELLM_MASTER_KEY=${LITELLM_ADMIN_KEY}`, `LITELLM_TELEMETRY=False`, `DO_NOT_TRACK=1`.
  * **Health Check:** Use LiteLLM's unauthenticated probe endpoints: `/health/liveliness` (process liveness) and `/health/readiness` (readiness including `litellm_db` connectivity). Do **not** use `/health` for container probes, as it performs active model checks. Verify exact behaviour on the pinned image tag.
  * **Restart Policy:** `unless-stopped`.
* **`litellm_db` Service:**
  * **Image:** Same pinned `postgres:16-alpine` digest as Step 1.
  * **Health Check:** `pg_isready -U ${LITELLM_DB_USER} -d ${LITELLM_DB_NAME}`.
  * **Restart Policy:** `unless-stopped`.

---

## 6. Proposed File Structure (Additions to Existing Repo)

```text
VK-AI-INFRASTRUCTURE/
├── docker-compose.yml                  # Add litellm, litellm_db, mock_llm + litellm_db_net
├── .env.example                        # Add LITELLM_* and LITELLM_DB_* variables
├── litellm/
│   ├── config/
│   │   └── config.yaml                 # Model aliases, mock_llm upstream, Step 3 vLLM comments
│   └── README.md                       # Virtual key provisioning & Step 3 vLLM handoff notes
├── mock_llm/
│   ├── Dockerfile                      # Tiny Python/FastAPI OpenAI-compatible mock server
│   └── app.py                          # Deterministic success, timeout, 503, malformed JSON, 400
├── backend/
│   └── app/
│       ├── core/config.py              # Add LITELLM_BASE_URL, LITELLM_GATEWAY_KEY, timeouts, ENABLE_DEV_GATEWAY_ROUTE=false
│       ├── schemas/gateway.py          # Standardized request/response & error schemas
│       ├── services/llm_gateway.py     # Async httpx client, normalization, zero-retry policy
│       └── api/gateway_dev.py          # Optional dev-only route, strictly disabled unless ENABLE_DEV_GATEWAY_ROUTE=true
├── tests/
│   └── integration/
│       └── test_llm_gateway.py         # Routing tests + FastAPI error-handling tests
└── docs/
    ├── architecture.md                 # Updated with Step 2 topology
    ├── litellm-gateway.md              # Env vars, virtual key setup, Step 3 vLLM transition
    └── troubleshooting.md              # Gateway auth, timeout, and network debugging
```

---

## 7. FastAPI Integration & Endpoint Safety (`llm_gateway.py`)

* **Async Client & Timeout Ordering:** Shared `httpx.AsyncClient` in FastAPI `lifespan`. LiteLLM's configured upstream inference timeout (e.g., `45s`) **must be shorter than** FastAPI's HTTP read timeout (e.g., `60s`), leaving sufficient headroom for LiteLLM to return a controlled error before FastAPI times out (`connect=5.0s`, `read=60.0s`, `write=10.0s`, `pool=5.0s`).
* **Headers & Traceability:** Sends `Authorization: Bearer ${LITELLM_GATEWAY_KEY}`, `X-Request-ID`, and `X-VK-Trace-Id`.
* **Normalized Payloads:** Normalizes `max_tokens` / `max_completion_tokens` to one effective maximum and returns standardized `{request_id, model, content, usage}`.
* **Zero Inference Retries:** Never automatically retry `POST /v1/chat/completions` to avoid duplicate token/GPU charges in Step 6.
* **Two-Layer Error Handling & Mapping:**
  1. *LiteLLM → FastAPI:* Capture LiteLLM's actual HTTP status and sanitized error type (accounting for LiteLLM returning `408` on timeout, `500` on connection refused/DNS failure, `503` when upstream returns unavailable, `400` on invalid model, and observed status on malformed responses—never assuming status codes without testing).
  2. *FastAPI → Caller:* Normalize all upstream failures into VK's consistent API contract (`400 invalid_model`, `503 gateway_unavailable`, `504 gateway_timeout`, `502 gateway_error`), never leaking keys or raw stack traces.
* **Endpoint Safety:** No unrestricted inference endpoint exposed in production. All validation runs via `pytest` integration tests; any manual dev route is strictly gated behind `ENABLE_DEV_GATEWAY_ROUTE=false` (default `false`).

---

## 8. Model Alias Configuration & Deterministic Mock Upstream

| Model Alias | Step 2 Target | Step 3 Target |
| :--- | :--- | :--- |
| `vk-campus-default` | `mock_llm` | `vLLM` (`Qwen4-35B-A3B`) |
| `vk-campus-fast` | `mock_llm` | Future smaller/fast model |
| `vk-campus-reasoning` | `mock_llm` | Future reasoning model |

* **Explicit Fallback:** Disabled—unknown or unavailable aliases fail explicitly (no silent model switching).
* **Deterministic Test-Only Aliases (`mock_llm`):**
  Instead of undocumented request-body tricks, failure modes are triggered via dedicated test-only aliases routed to `mock_llm`:
  * `vk-test-success` → Valid OpenAI completion JSON + `usage` counts (`200`).
  * `vk-test-timeout` → Controlled delay **exceeding LiteLLM's configured inference timeout** (e.g., `> 45s`) so timeout handling is deterministic.
  * `vk-test-unavailable` → Mock server returns **HTTP 503** upstream unavailable.
  * `vk-test-conn-refused` (or stopped/unreachable mock target) → **Connection reset / connection refused** tested separately from HTTP 503, since LiteLLM may report a different upstream status (`500` vs `503`) for transport failures.
  * `vk-test-malformed` → Malformed non-JSON body.
  * Unknown alias (e.g., `vk-test-invalid`) → Invalid model rejection (verify the pinned LiteLLM version's actual status code when virtual-key allowlist authorization interacts with model validation rather than hard-coding `400`; test FastAPI's normalized error contract separately).
  * **Key Restriction:** Keep all `vk-test-*` aliases **excluded** from FastAPI's `LITELLM_GATEWAY_KEY` allowlist; `LITELLM_TEST_KEY` must never be included in the FastAPI runtime environment or any frontend build.
* **Future Step 3 Handoff:** Switching to `vLLM` requires updating only `litellm/config/config.yaml` (`api_base: http://vllm:8000/v1`) with zero changes to FastAPI's `llm_gateway.py`.

---

## 9. Step-by-Step Implementation Order (Steps 2.1 → 2.10)

1. **2.1** Inspect Step 1 repo on Windows & verify pinned `ghcr.io/berriai/litellm` tag/digest and exact health endpoints.
2. **2.2** Add `litellm`, `litellm_db`, `litellm_db_net`, and `mock_llm` to `docker-compose.yml` (zero host ports).
3. **2.3** Enforce network isolation (`litellm` on `gateway_net` + `litellm_db_net`; `fastapi` adds `gateway_net`).
4. **2.4** Create `litellm/config/config.yaml` with stable aliases, `mock_llm` targets, and explicit no-fallback rules.
5. **2.5** Provision `LITELLM_ADMIN_KEY` (admin-only) and generate restricted virtual keys (`LITELLM_GATEWAY_KEY` for FastAPI, `LITELLM_TEST_KEY` for tests). Document how the provisioning script securely reads `LITELLM_ADMIN_KEY` (e.g., from a protected `.env`/secret file without echoing) and never prints it in terminal logs, CI output, or audit reports.
6. **2.6** Implement `backend/app/services/llm_gateway.py` + normalized schemas + `X-Request-ID` propagation.
7. **2.7** Implement error mapping, timeouts, zero-retry protection, and `ENABLE_DEV_GATEWAY_ROUTE=false` guard.
8. **2.8** Build & run `tests/integration/test_llm_gateway.py` (separating LiteLLM routing tests from FastAPI error-handling tests).
9. **2.9** Verify LiteLLM liveness/readiness checks, duration/status logging (zero prompts/keys logged), and document Step 8 metrics.
10. **2.10** Update `docs/`, run all Step 1 regression tests, produce Step 2 audit report, and commit Step 2 separately in Git.

---

## 10. Step 2 Acceptance Criteria (12 Checks)

- [ ] `litellm` and `litellm_db` start and pass verified liveness/readiness health checks.
- [ ] `litellm`, `litellm_db`, and `mock_llm` expose **zero** host ports.
- [ ] `gateway_net` and `litellm_db_net` remain `internal: true` with zero `control_net` access for LiteLLM.
- [ ] `LITELLM_ADMIN_KEY` is never present in FastAPI; FastAPI authenticates via restricted virtual key `LITELLM_GATEWAY_KEY`.
- [ ] Unauthenticated / invalid-key requests to `litellm` are rejected (`401`).
- [ ] `fastapi` communicates with `litellm` over `gateway_net`.
- [ ] `vk-campus-default`, `vk-campus-fast`, and `vk-campus-reasoning` route deterministically to `mock_llm`.
- [ ] Timeout (`504`), unavailable upstream (`503`), malformed response (`502`), and invalid model (`400`) are handled cleanly with zero duplicate retries.
- [ ] No unrestricted dev inference endpoint is active when `ENABLE_DEV_GATEWAY_ROUTE=false`.
- [ ] Zero API keys or sensitive prompts appear in logs.
- [ ] All Step 1 regression tests (`pytest` + `validate-step1.sh`) pass.
- [ ] Documentation updated and Step 2 committed separately in Git.
