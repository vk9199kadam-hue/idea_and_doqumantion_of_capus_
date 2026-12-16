# VK Organization — AI Infrastructure Plan Report & Technical Roadmap (v1.0)

**Status:** Version 1.0 — Frozen Blueprint  
**Prepared for:** Server Management & Technical Leadership  
**Organization:** VK Organization  
**Target Environment:** On-Premise NVIDIA GPU VM (Ubuntu Server + Docker Compose)  
**Primary Stack:** `Nginx` → `FastAPI` (Control Plane) → `LiteLLM` (AI Gateway) → `vLLM` (`Qwen4-35B-A3B`)  

---

## 1. Executive Summary & Handoff Model

VK Organization is building a self-hosted, enterprise-grade **AI Infrastructure Platform** for campus and organizational use. Instead of paying recurring per-seat fees for external cloud AI tools (ChatGPT, Cursor, etc.) and exposing sensitive institutional data externally, all inference, API key management, token accounting, RAG knowledge bases, and agentic workflows will run inside a **private, containerized Docker Compose stack** on the college/organization GPU server.

### Clear Division of Responsibilities
| Party | Responsibilities |
| :--- | :--- |
| **Server Management (Sir)** | Provision the NVIDIA GPU VM (Ubuntu Server), install compatible NVIDIA GPU drivers, Docker Engine + Compose, NVIDIA Container Toolkit, persistent storage, and private network/HTTPS access. |
| **VK Organization** | Deliver the tested `VK-AI-INFRASTRUCTURE` Docker Compose package, model serving configuration, AI Gateway, FastAPI backend, React + TypeScript Admin Dashboard, monitoring stack, and deployment/backup scripts. |

> **Critical Deployment Principle:** Application Docker images **must not** bundle NVIDIA drivers, GPU hardware dependencies, or multi-gigabyte model weights. The host VM supplies the GPU runtime via NVIDIA Container Toolkit; model weights are downloaded to persistent host storage and mounted into the `vLLM` container at runtime.

### Turnkey Delivery & Pilot #1 Philosophy
* **Air-Gapped / Zero Ongoing Connection:** VK Organization develops, tests, and packages the complete platform in a **private GitHub repository** and **private Docker registry**. Once deployed onto the college server, the stack runs 100% self-contained with **no ongoing connection** back to VK servers.
* **Ownership vs. Usage:** The college receives full usage rights to the deployed platform and campus tools, while **VK Organization retains 100% IP ownership** of the codebase and Docker packaging. Future upgrades or custom development are handled as separate engagements.
* **Pilot #1 (Own College Trial — Experience-First):** For the initial deployment at our own college, VK is providing the complete setup and services **at zero financial fee** to gain real-world production experience, measure actual GPU/token behavior, and use those learnings to finalize commercial licensing and policies for future clients.

---

## 2. Complete Technical Architecture

Rather than packing everything into one monolithic container, the platform uses a **multi-container Docker Compose architecture** connected over an isolated internal Docker network.

```mermaid
flowchart TB
    subgraph External["External Clients & Apps"]
        C1["College Chatbots (Student / Teacher)"]
        C2["AI Coding Studio (IDE)"]
        C3["Developer API Consumers"]
        C4["AVer Video Platform (Separate Module)"]
    end

    subgraph Edge["Edge & Security"]
        NGINX["Nginx Reverse Proxy<br/>(HTTPS · Routing · Rate Guard)"]
    end

    subgraph Core["Stage 1: Core AI Platform"]
        GW["LiteLLM AI Gateway<br/>(Routing · Virtual Keys · Metrics)"]
        API["FastAPI Control Plane<br/>(Auth · Key Tiers · Token Engine)"]
        DASH["Admin Dashboard<br/>(React + TypeScript)"]
        VLLM["LLM Engine: vLLM<br/>(Qwen4-35B-A3B · GPU)"]
        PG[("PostgreSQL<br/>Users · Keys · Usage")]
        REDIS[("Redis<br/>Atomic Counters · Queues")]
        PROM["Prometheus"]
        EXP["Dedicated Exporters<br/>(DCGM · Postgres · Redis)"]
        GRAF["Grafana Dashboards"]
    end

    subgraph Stage2["Stage 2: Optional AI Modules"]
        QDRANT[("Qdrant Vector DB")]
        EMB["Embeddings Service<br/>(Sentence Transformers)"]
        MCP["MCP + Agent Services<br/>(Official MCP SDK)"]
    end

    C1 & C2 & C3 & C4 --> NGINX
    NGINX --> API
    NGINX --> DASH
    NGINX --> GRAF
    API <--> REDIS
    API <--> PG
    API --> GW
    GW --> VLLM
    API --> MCP
    MCP --> QDRANT
    MCP --> EMB
    EXP --> PG
    EXP --> REDIS
    PROM --> EXP
    GRAF --> PROM
```

### Technology Stack Matrix

| Component | Technology | Purpose | Stage |
| :--- | :--- | :--- | :--- |
| **GPU Inference** | `vLLM` | High-throughput OpenAI-compatible serving with continuous batching | Stage 1 |
| **LLM Model** | `Qwen4-35B-A3B` | MoE reasoning, coding, and general generation | Stage 1 |
| **GPU Runtime** | NVIDIA Container Toolkit | Exposes host GPUs cleanly to Docker containers | Host |
| **Reverse Proxy** | `Nginx` | HTTPS termination, path routing, request size/header protection | Stage 1 |
| **AI Gateway** | `LiteLLM Proxy` | Internal `/v1/chat/completions` model routing, gateway credentials, Prometheus metrics (not a second user-quota authority) | Stage 1 |
| **Backend API** | `FastAPI` (Python) | Auth, Tier 1/Tier 2 key lifecycle, atomic token policy, admin & portal APIs | Stage 1 |
| **Primary Database** | `PostgreSQL` | Users, roles, hashed API keys, budgets, usage audit logs | Stage 1 |
| **Cache & Queue** | `Redis` | Sub-millisecond RPM rate limiting, atomic token counters, job queues | Stage 1 |
| **Admin Dashboard** | `React + TypeScript` | Control plane for users, keys, budgets, GPU & API analytics | Stage 1 |
| **Monitoring** | `Prometheus` + Exporters/Bridges | Scrapes dedicated exporters/bridges on `monitoring_net` (`DCGM`, `vLLM` bridge, `FastAPI` bridge, `postgres_exporter`, `redis_exporter`) | Stage 1 |
| **Visualization** | `Grafana` | Live operational dashboards for GPU, API, and system health | Stage 1 |
| **Vector Database** | `Qdrant` | Institutional RAG storage with RBAC metadata filtering | Stage 2 |
| **Embeddings** | `Sentence Transformers` | Local document & query vectorization | Stage 2 |
| **Tools & Agents** | `Official MCP SDK` | Standardized college tool connectors & agentic workflows | Stage 2 |

### Docker Network Boundaries & Service Attachments
`internal: true` networks block external routing, while multi-network containers communicate strictly across the networks to which they are attached:

| Network | Attached Services | Purpose & Isolation |
| :--- | :--- | :--- |
| `edge_net` | `Nginx`, `FastAPI`, `Admin Dashboard`, `Grafana`, `fastapi_metrics_bridge` | External/campus ingress only; Nginx has zero access to DBs or inference (`Grafana` proxied behind Nginx auth) |
| `control_net` | `FastAPI`, `PostgreSQL`, `Redis`, `postgres_exporter`, `redis_exporter` | `internal: true` — isolated state, auth, and atomic quota layer (exporters use read-only restricted credentials) |
| `gateway_net` | `FastAPI`, `LiteLLM`, `vLLM`, `vllm_metrics_bridge` | `internal: true` — isolated inference routing; unreachable from Nginx |
| `monitoring_net` | `Prometheus`, `Grafana`, `DCGM Exporter`, `postgres_exporter`, `redis_exporter`, `vllm_metrics_bridge`, `fastapi_metrics_bridge` | `internal: true` — dedicated read-only `/metrics` scraping only; no admin interfaces or app credentials exposed |

---

## 3. Two-Tier API Key Management

All external API traffic enters through **Nginx** and is authenticated and authorized by the **FastAPI Control Plane**. FastAPI forwards approved inference requests to the internal **LiteLLM Gateway**. Keys (`sk-vk-...`) are stored **hashed** in PostgreSQL (only shown once at creation) and cached in Redis for fast validation.

* **V1.0 Authority Boundary:** VK-issued API keys are authenticated by **FastAPI**, and FastAPI enforces all VK quotas and policies. **LiteLLM** uses internal gateway credentials solely for model routing and must **not** act as a second independent user-quota authority.

### Tier 1: Internal Application API Keys
* **Consumers:** Student & Teacher Chatbots, RAG Pipeline, MCP Tool Services, and server-hosted Coding Studio (`code-server`).
* **Policies:**
  * High RPM/TPM priority queues so campus apps stay responsive.
  * **Never truly unlimited:** Enforces high daily/monthly safety caps and emergency circuit-breaker thresholds to prevent runaway loops from starving the GPU.
  * **Security:** Stored strictly in server-side `.env` / secrets; **never** embedded in browser bundles, mobile apps, or student laptops. *(If students run local VS Code + Continue/Cline on personal laptops, they must authenticate using their personal **Tier 2 / Campus-Auth key**, not a Tier 1 key.)*

### Tier 2: Personal Developer API Keys
* **Consumers:** Students, faculty, and campus developers building projects or learning API integration.
* **Policies:**
  * Self-service creation, revocation, and regeneration via the Developer/Admin Portal.
  * Configurable per-key limits (e.g., **10 RPM**, **50,000 tokens/day**).
  * Automatic **monthly or semester expiration** dates.
  * Per-key usage logs and remaining budget visibility.

---

## 4. Atomic Token Management, Durability & Independent Limits

The platform is designed for **durable usage accounting, idempotent reconciliation, and recovery from supported service and infrastructure failures**, using **PostgreSQL** as the authoritative accounting store while **Redis** handles real-time counters and conservative reservations.

### Independent Limit Dimensions
Every API key policy configures and enforces five independent limits:

| Limit | Purpose | Enforcement Mechanism |
| :--- | :--- | :--- |
| **RPM** | Requests per minute | Redis sliding-window sorted set (`ZREMRANGEBYSCORE` + `ZCARD`) |
| **TPM** | Tokens per minute | Redis sorted set with timestamped token events + atomic Lua script (pre-reserved & reconciled) |
| **Daily Token Quota** | Maximum daily consumption | Redis daily counter (`quota:daily:{key_id}:{YYYY-MM-DD}`) + PostgreSQL ledger |
| **Monthly Token Quota** | Maximum monthly consumption | Redis monthly counter (`quota:monthly:{key_id}:{YYYY-MM}`) + PostgreSQL ledger |
| **Maximum Output Tokens** | Caps individual generation requests | FastAPI normalizes `max_tokens` / `max_completion_tokens` and clamps to `min(requested, policy.max_output_tokens)` |

### Request Lifecycle (Durable State Machine + Conservative Lease + Outbox)
All requests follow a durable PostgreSQL-backed state machine linked by a unique `request_id`. Because **PostgreSQL and Redis cannot share a single ACID transaction**, every state transition and Redis reservation is implemented as an **idempotent operation** keyed by `request_id`, with deterministic recovery for crashes between operations:

`CREATED` → `RESERVED` → `INFERENCE_RUNNING` → `COMPLETED` | `FAILED` | `UNKNOWN`

1. **Authenticate & Initialize (`CREATED`):** **Nginx** routes API traffic **exclusively** to the **FastAPI Control Plane** (`LiteLLM` and `vLLM` sit on `internal: true` networks with zero host ports and inaccessible admin endpoints). FastAPI assigns a unique `request_id` (idempotency), hashes `Authorization: Bearer sk-vk-...`, loads Tier 1/Tier 2 policy, and creates the initial `CREATED` record in **PostgreSQL** (the durable request-state authority).
2. **Conservative Pre-Inference Reservation (`RESERVED`):**
   * Check key status (`active`, not `expired`, not `revoked`).
   * Enforce rolling **RPM** and rolling **TPM** (via Redis sorted-set Lua script, reserving `reserved_tokens` against TPM as well).
   * Calculate/estimate exact `input_tokens`, normalize `max_tokens` / `max_completion_tokens`, and clamp `effective_max_output_tokens`.
   * Reserve worst-case consumption (`reserved_tokens = input_tokens + effective_max_output_tokens`) if `used_tokens + reserved_tokens <= daily_limit` (and `monthly_limit`), rejecting overflows with **HTTP 429**.
   * Execute the idempotent Redis reservation (`request_id`-keyed so retries never double-reserve) with a **renewable reservation lease + heartbeat**, then transition PostgreSQL state to `RESERVED`.
3. **Inference (`INFERENCE_RUNNING`):** Transition PostgreSQL state to `INFERENCE_RUNNING`, then forward internally to **LiteLLM Proxy** → `vLLM` (`/v1/chat/completions`) with explicit connection, inference, and total request timeouts, injecting `max_tokens = effective_max_output_tokens` and `stream_options: {"include_usage": true}`.
4. **Post-Flight Reconciliation & Recovery (`COMPLETED` / `FAILED` / `UNKNOWN`):**
   * **Normal / Stream Completion (`COMPLETED`) or Clean Failure (`FAILED`):** Read exact `prompt_tokens` + `completion_tokens` (or partial/zero on failure). In one **PostgreSQL transaction** keyed by `request_id`, transition state, write the finalized usage event (using **protected, append-only audit storage**—restricted `INSERT`-only app permissions, though DBAs retain administrative access), and insert an **outbox event**. Idempotently adjust Redis (`actual_tokens - reserved_tokens`) and release the lease.
   * **Worker Crash / Ambiguous Outcome (`UNKNOWN`):** If a worker crashes after inference may have started and before usage is recorded, mark state `UNKNOWN`. **Do not automatically release its reservation** until the idempotent recovery process verifies the outcome and reconciles both PostgreSQL and Redis.
   * **Redis Startup Reconciliation:** On Redis restart, rebuild daily/monthly counters from PostgreSQL **completed usage events + active reservations + `UNKNOWN`/pending requests** for the current quota periods.
5. **Dashboard Sync:** Admin Dashboard reads authoritative totals from PostgreSQL + live active counters from Redis.

### Standard Quota Exceeded Response (HTTP 429)
```json
{
  "error": {
    "type": "token_limit_exceeded",
    "message": "Your daily token limit has been reached.",
    "limit": 50000,
    "used": 50000,
    "reset_at": "2026-12-14T00:00:00Z"
  }
}
```

---

## 5. Admin Dashboard Specification (React + TypeScript)

The Admin Dashboard serves as the single operational control plane for VK Organization and college administrators:

1. **User Management:** Create/manage Students, Faculty, and Developers; assign roles and default tier quotas.
2. **API Key Management:** Issue Tier 1/Tier 2 keys, set expiry dates, revoke compromised keys instantly.
3. **Token Management:** Configure daily/monthly token budgets, RPM caps, and view per-user/per-department consumption.
4. **GPU Monitoring:** Embedded Grafana panels or live Prometheus metrics (VRAM usage, GPU utilization %, temperature, power draw).
5. **API Analytics:** Request volume, P50/P95 latency, tokens/sec, and error rates (429s, 5xx).
6. **Model Management:** Active model status (`Qwen4-35B-A3B`), context length, health checks, and future model slots.
7. **Security & Audit:** Access logs, failed auth attempts, permission changes, and key-creation audit trail.
8. **Infrastructure Health:** PostgreSQL, Redis, Qdrant, and persistent disk utilization + backup status.

---

## 6. AVer Integration Boundary (Separate Application Module)

**AVer** (video processing, transcript analysis, viral clip generation, hooks, captions, social kit, and AVer credits) **must remain decoupled** from VK AI Infrastructure:

```text
VK AI Infrastructure (Core Platform)
        │
        │  Authenticated HTTP API (Dedicated AVer Key + Quota)
        ▼
AVer Backend (Separate App & DB)
        ├── Transcript Analysis
        ├── Viral Clip & Hook Generation
        ├── Caption & Social Kit Generation
        └── AVer User Accounts & Credit Ledger
```

* **Why:** Video rendering workers, media storage, and end-user AVer credit billing have completely different scaling and business rules from campus developer APIs.
* **How:** AVer authenticates to VK AI Infrastructure using its own dedicated service key with its own isolated budget and rate limits.

---

## 7. Deployment Package Structure

```text
VK-AI-INFRASTRUCTURE/
├── docker-compose.yml          # Multi-container orchestration (supports laptop & nvidia profiles)
├── .env.example                # Template for secrets, DB URLs, master keys, and domain config
│
├── nginx/
│   └── nginx.conf              # Reverse proxy, TLS termination, routing, rate/body limits
│
├── llm/
│   ├── Dockerfile              # Optional thin wrapper/healthcheck config for vLLM
│   └── model-config/           # Serving flags (tensor-parallel, max-model-len, gpu-mem)
│
├── gateway/
│   ├── Dockerfile              # LiteLLM Proxy container + custom hooks if needed
│   ├── litellm_config.yaml     # Model list (Qwen4-35B-A3B), routing, RPM/TPM & budget rules
│   └── callbacks/              # Custom token/429 accounting hooks synced with FastAPI/Redis
│
├── backend/
│   ├── Dockerfile
│   ├── api/                    # FastAPI routers
│   ├── auth/                   # JWT / RBAC / admin authentication
│   ├── keys/                   # Tier 1 & Tier 2 key lifecycle
│   ├── tokens/                 # Atomic Redis accounting & PostgreSQL sync
│   └── services/               # Shared business logic & health checks
│
├── dashboard/
│   └── Dockerfile              # React + TypeScript production build served via Nginx/static
│
├── rag/                        # Stage 2: Qdrant ingestion + Sentence Transformers service
├── mcp/                        # Stage 2: Official MCP SDK servers & agent workflows
│
├── monitoring/
│   ├── prometheus/             # prometheus.yml scraping dedicated exporters/bridges on monitoring_net
│   └── grafana/                # Provisioned datasources & pre-built GPU/vLLM dashboards
│
├── database/                   # PostgreSQL init SQL / Alembic migrations
└── scripts/
    ├── install.sh              # Pre-flight check (Docker, NVIDIA runtime, directory setup)
    ├── download-model.sh       # Pulls Qwen4-35B-A3B weights into persistent host storage
    ├── start.sh                # Validates .env and starts Stage 1 (or Stage 1+2) stack
    └── backup.sh               # Automated PostgreSQL + Qdrant snapshot backup
```

---

## 8. Version 1.0 Implementation Order & Roadmap

### Recommended Build Sequence (9 Steps)
1. **Docker Compose, Segmented Networks & PostgreSQL/Redis** (versioned **Alembic** migrations + rollback strategy).
2. **vLLM & Qwen Deployment** (pin exact `Qwen4` revision, `vLLM` version/image, tokenizer, chat template, quantization, `max-model-len`, and `max_tokens` config).
3. **LiteLLM Integration** (pinned `LiteLLM` version, internal-only routing to `vLLM`, admin endpoints disabled externally).
4. **FastAPI Authentication & API Key Lifecycle** (College SSO / authenticated account provisioning + Tier 1/Tier 2 keys).
5. **Atomic RPM, Rolling TPM, Daily & Monthly Quota Engine** (conservative reservation + renewable lease + `max_tokens` normalization).
6. **Durable Usage Accounting & Recovery** (unique `request_id` idempotency, PostgreSQL transactional outbox, timeouts, graceful shutdown, Redis startup reconciliation).
7. **Admin Dashboard & Monitoring** (React + TypeScript dashboard + Prometheus + DCGM + Grafana).
8. **Load, Security & Disaster-Recovery Testing** (concurrent 5-limit rate-limit tests, auth/RBAC/prompt-injection/network-isolation tests, model failure handling, and tested PostgreSQL/Redis/model-storage recovery).
9. **Stage 2: Institutional RAG, MCP, Coding Studio & AVer** (`Qdrant` pre-retrieval RBAC, `Sentence Transformers`, Official MCP SDK, and separate AVer integration).

### Pilot #1 Non-Negotiables (Cannot Be Postponed)
Even for the first free college pilot, Stage 1 must ship with:
* Unique `request_id`s to prevent duplicate credit deductions.
* Connection, inference, and total request timeouts + graceful shutdown for in-flight requests.
* Automated PostgreSQL backups with a **tested restore**.
* Authentication, authorization, and Docker `internal: true` network isolation.
* Reliable quota reservation, lease recovery, and privacy governance (data retention, access policies, and consent for pilot metrics).

> **Production-Readiness Boundary:** Completing **Step 1** (Docker Compose, networks, PostgreSQL, Redis, FastAPI health, and Alembic migrations) establishes the infrastructure foundation only. Full production readiness is achieved only after GPU integration, authentication, quota enforcement, durable accounting, security testing, and disaster-recovery validation (Steps 2–8).

---

## 9. Server-Side Checklist for Server Management (Sir)

Before deploying Stage 1 on the college server, please confirm the following host prerequisites:

- [ ] **NVIDIA GPU:** H100 80 GB preferred (final VRAM, precision, and context-length limits to be verified by benchmarking `Qwen4-35B-A3B` on the actual server).
- [ ] **OS:** Ubuntu Server (22.04 LTS or 24.04 LTS).
- [ ] **NVIDIA Driver:** Compatible Linux driver installed and verified via `nvidia-smi`.
- [ ] **Docker:** Docker Engine + Docker Compose v2 plugin installed.
- [ ] **NVIDIA Container Toolkit:** Installed and configured (`nvidia-ctk`) so containers can access `--gpus all`.
- [ ] **Persistent Storage:** Dedicated high-speed SSD/NVMe volume mounted for model weights, PostgreSQL data, and Qdrant vectors.
- [ ] **Networking & Security:** Private campus/organization network routing + HTTPS domain or institutional reverse-proxy forwarding.

### Operational Security & Production Hardening Checklist
- [ ] **HTTPS & Authenticated Access:** Nginx terminates TLS; Admin Dashboard requires JWT/SSO authentication.
- [ ] **Protected Monitoring Endpoints:** Grafana and Prometheus sit behind Nginx authentication (never exposed raw on public ports).
- [ ] **Internal-Only Network Isolation:** Do not publish internal host `ports` for PostgreSQL, Redis, LiteLLM, vLLM, or Qdrant; use dedicated Docker `internal: true` networks so Nginx cannot reach databases or inference engines directly.
- [ ] **Secrets Management:** Use root-owned `0600` secret files (or Docker Secrets) mounted into containers—never commit `.env` credentials to Git or bake them into images.
- [ ] **Pinned Versions & Model Config:** Document and pin exact `Qwen4` revision, `vLLM` image version, `LiteLLM` version, tokenizer/chat template, quantization, and `max-model-len` before go-live.
- [ ] **Automated Backups & Disaster Recovery:** Scheduled `backup.sh` (`pg_dump` + Qdrant snapshots) plus documented and tested recovery procedures for PostgreSQL, Redis, and model storage.
- [ ] **Disk Alerts & Log Rotation:** Configured `logrotate` and Prometheus `node_exporter` disk-space alerts (>80% threshold).
- [ ] **Admin Audit Trail:** Protected, append-only PostgreSQL `audit_logs` (`INSERT`-only app role permissions) recording all user, key, and quota changes.
- [ ] **Zero Outbound Telemetry:** Set `LITELLM_TELEMETRY=False`, `DO_NOT_TRACK=1`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`, and block outbound egress on the air-gapped network.

---

## 10. Governance, IP Protection & Pilot #1 Learning Policies

### A. V1.0 Pilot Delivery & Security (No Commercial Licensing in V1.0)
* **Experience-First Pilot:** For **V1.0 (Pilot #1 at our own college)**, VK is **not** enforcing commercial licensing, billing agreements, or compiled-code DRM. The sole focus is gaining production experience, validating reliability, and learning real-world operations.
* **V1.0 Protections Retained:** Private GitHub repository, private Docker registry with revocable deploy tokens, root-owned `0600` protected secrets, simple written pilot scope, and complete offline pre-staging of all Docker images, model/embedding weights, and dependencies before air-gapping.

### B. Future Commercial IP Protection & Offline Licensing (Deferred Until AVer Development Is Complete — V2.0)
The following commercial protection mechanisms are **explicitly deferred to V2.0**:
* **Compiled Custom Layers:** Compiling proprietary Python (`FastAPI` Policy Layer, custom RAG/MCP logic) to `.so` binaries via Cython/Nuitka inside multi-stage Docker builds (paired with legal EULA terms, since root SSH access can still inspect binaries).
* **Hardware Fingerprinting & RSA-Signed Offline Licenses:** Binding deployments to a hashed server fingerprint (`/etc/machine-id`) and verifying RSA-signed `license.vk` files locally.
* **Offline License Renewal & Verification:** Admin Dashboard upload/verification workflow for annual renewals without internet access.

### C. Pilot #1 Metrics to Capture (For Designing Future V2.0 Licenses)
During the free college trial, VK will track four real-world baselines:
1. **Peak Concurrency & GPU Load:** How many simultaneous users `vLLM` (`Qwen4-35B-A3B`) handles smoothly before queuing.
2. **Average Daily Token Usage:** Real tokens/day per student and per faculty member to calibrate future Tier 1/Tier 2 pricing.
3. **Operational Failure Modes:** Common PDF parsing errors, prompt-injection attempts, and API loop bugs to harden the platform.
4. **Impact Proof:** Anonymized Grafana metrics, active user counts, and faculty feedback as case-study proof for future colleges.

### D. Future Commercial & Legal Policy Blueprint (V2.0)
* **Clear Ownership Split:** The **college owns 100% of its institutional data** (PDFs, theses, vector databases, user/usage logs); **VK Organization owns 100% of the platform software, Docker packaging, and IP**.
* **Permitted Deployment Count:** Non-exclusive, non-transferable license restricted to **one designated server** (additional campuses/nodes require separate licenses).
* **Backup Responsibilities:** VK provides automated `backup.sh` tooling; college IT owns host disk health, backup storage retention, and VM-level snapshots.
* **Support Obligations & AMC:** Initial deployment includes a fixed bug-fix warranty window (e.g., 30–60 days); model upgrades, new MCP connectors, and custom features are covered under an Annual Maintenance Contract (AMC) or separate engagement.
* **Offline Support Protocol:** Since servers have zero persistent connection to VK, support uses exported health/Grafana logs or scheduled temporary screen-share/VPN windows.
* **Termination Procedures:** Upon termination, the college retains full exports of its PostgreSQL data and document/vector stores, while VK-proprietary Docker images, containers, and license files are decommissioned and removed from the server.

---

## 11. Implemented Steps 1–7 Alignment & Deviations from Initial v1.0 Blueprint

The Steps 1–7 control-plane, quota, and observability implementation has been completed under `VK-AI-INFRASTRUCTURE/`. While the architectural trust boundaries (`Nginx -> FastAPI -> LiteLLM -> Inference Engine`), multi-network isolation, and PostgreSQL + Redis durable quota model match this blueprint, the actual implementation reflects the following concrete refinements:

| Blueprint Item | Actual Verified Implementation (Steps 1–6) |
|---|---|
| Key Format (`sk-vk-...`) | Separated explicitly by tier: `vk-campus-<12_hex_id>.<secret>` (Tier 1 service keys) and `vk-user-<12_hex_id>.<secret>` (Tier 2 personal keys), stored as versioned HMAC-SHA256 digests (`0003_api_keys`). |
| Quota Ownership (`api_key_tier2`) | Tier 2 personal keys atomically enforce **both** per-key limits (`key:{api_key_id}`) and the owner's user-level roll-up limits (`user:{owner_user_id}`) shared with Portal JWT Playground usage, preventing 10x limit multiplication. |
| Request Auth Headers | Portal & management endpoints accept `Authorization: Bearer <JWT>` (+ CSRF cookie/header for browser cookie mode). Inference (`/api/v1/chat/completions`) accepts either `Bearer <JWT>` or `X-API-Key`, returning HTTP `401 conflicting_credentials` if both are sent. |
| Database Tables (`0004_quota_and_usage_ledger`) | Implemented as `quota_policies`, `inference_requests` (with PL/pgSQL transition trigger), immutable append-only `usage_ledger_events` (non-double-counted reasoning tokens), and `quota_outbox_events` (`FOR UPDATE SKIP LOCKED` + dead-letter + versioned epoch rebuild). |
| Laptop Validation Backend | Local dev validates against deterministic `mock_llm` (`--profile laptop`) and optional pinned `ollama` `qwen3.5:2b` (`--profile laptop-demo`). Production `vLLM` + `Qwen4-35B-A3B` (`--profile nvidia`) remains hardware-gated behind Step 3B.1 server audit. |
| Monitoring & Observability (Step 7) | Implemented via opt-in `docker-compose.monitoring.yml` (`--profile monitoring`) with **Alternative B Atomic Textfile Metrics** (`FastAPI :rw -> vk_metrics_data -> read-only metrics_bridge :ro -> Prometheus`), `alertmanager`, isolated `postgres_exporter`/`redis_exporter` (`vk_monitoring_user`, `0005_monitoring_role_grants`), `25` alert rules, `5` Grafana dashboards behind Option A proxy-session auth (`/grafana/`), extended `/admin/system`, and GPU-gated `dcgm_exporter` (`--profile nvidia --profile monitoring`). |
| Stage 1 Pending Hardware/External Scope | Live college NVIDIA GPU (`vLLM` + `Qwen4-35B-A3B` + `dcgm_exporter` runtime benchmark) remains hardware-gated behind Step 3B.1 server audit; Stage 2 (RAG/`Qdrant`, MCP, `AVer`) remains deferred. |

For complete verified operational, API, schema, observability, and test evidence through Step 7, refer to `VK-AI-INFRASTRUCTURE/docs/VK_STEP7_FINAL_COMPLETION_REPORT.md` (and `VK-AI-INFRASTRUCTURE/docs/VK_STEP6_FINAL_COMPLETION_REPORT.md` for Step 6).
