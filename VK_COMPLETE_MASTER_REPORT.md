# VK Organization — Complete Master Vision, Architecture & Step 1 Implementation Report

> **Purpose of This Document:** This is the **single, self-contained master reference** for the entire **VK Organization AI Infrastructure (V1.0)** project. It is designed so any developer or AI assistant on the **primary Windows laptop (Antigravity IDE + Docker Desktop + WSL2)** can read this single file and immediately understand the full startup vision, business/delivery model, frozen V1.0 technical architecture, and exact Step 1 implementation plan.

---

## Part 1: The Complete Vision & Startup Philosophy

### 1.1 The Core Idea ("Campus AI-in-a-Box")
VK Organization is building a **private, self-hosted, on-premise AI Infrastructure Platform** for colleges and institutions:
* **Problem:** Paying per-seat cloud AI subscriptions (ChatGPT, Cursor, etc.) for thousands of students and faculty is financially unsustainable, and colleges cannot risk uploading unpublished PhD theses, internal reports, or upcoming exam papers to external cloud AIs.
* **Solution:** Deploy an open-source LLM (`Qwen4-35B-A3B` via `vLLM`) and a complete AI control plane inside a **Docker Compose package** on the college's own NVIDIA GPU server.
* **What the Platform Enables (Full Roadmap):**
  1. **Internal AI API & Developer Portal:** Two-tier API key management so campus apps run reliably while students/faculty can generate personal rate-limited API keys to learn API calling and build projects.
  2. **Unified Institutional Vector DB & RAG (Stage 2):** Stores PhD theses, research papers, syllabi, and past question papers in `Qdrant` with strict **pre-retrieval RBAC** (student vs. teacher permissions enforced before any chunk reaches the LLM).
  3. **Role-Based Chatbots + MCP Automation (Stage 2):** Student & Teacher chatbots connected to campus workflows via the **Official MCP SDK**.
  4. **College AI Coding Studio (Stage 2):** Cursor-like coding assistance via VS Code/VSCodium + open-source AI extensions (`Continue` / `Cline`) or server-hosted `code-server`, connected to the VK AI Gateway. *(We intentionally do NOT fork a full IDE to avoid cross-platform maintenance overhead.)*

### 1.2 Pilot #1 Philosophy (Own College — Zero Fee, Experience-First)
* **First Trial at Our Own College:** Provided at **zero financial fee** to gain real-world production experience, benchmark actual GPU concurrency, measure real student/teacher token usage, discover failure modes, and gather hard case-study proof.
* **Air-Gapped Turnkey Delivery:** VK builds, tests, and packages the platform in a **private GitHub repository** and **private Docker registry**. Once deployed onto the college server, the stack runs 100% self-contained with **zero ongoing connection** back to VK.
* **Ownership & V1.0 vs. V2.0 Licensing:**
  * The **college owns 100% of its institutional data** (PDFs, vectors, user/usage logs).
  * **VK Organization owns 100% of the platform software, Docker packaging, and IP.**
  * **V1.0 (Pilot #1):** No commercial licensing, billing agreements, or compiled-code DRM—only private GitHub, private registry, `0600` protected secrets, written pilot scope, and full offline pre-staging.
  * **V2.0 (Deferred Until AVer Development Is Complete):** Cython/Nuitka compiled layers, hardware fingerprinting, RSA-signed offline licenses, and annual renewal workflows.

### 1.3 Key Strategic Decisions Locked In
| Decision | Choice | Reason |
| :--- | :--- | :--- |
| **AI Gateway** | `LiteLLM Proxy` + `vLLM` (over `New API`) | Python-native, lets VK's FastAPI + React/TS Admin Dashboard own auth, quotas, and UI cleanly without fighting a Go credit-reselling portal. |
| **Control Plane Authority** | `FastAPI` owns auth & quotas; `LiteLLM` routes only | Prevents dual quota authorities; clients cannot bypass FastAPI to hit LiteLLM directly. |
| **Packaging** | Multi-container Docker Compose (not 1 giant container) | Clean isolation, independent upgrades, and proper NVIDIA GPU runtime separation. |
| **AVer Video Platform** | Kept **100% separate** from VK AI Infrastructure | AVer (transcripts, viral clips, hooks, captions, social kit, AVer credits) has separate rendering/billing needs and consumes VK AI via its own dedicated API key. |

---

## Part 2: Frozen V1.0 Technical Architecture

### 2.1 End-to-End Architecture Diagram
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
        GW["LiteLLM AI Gateway<br/>(Internal Routing · Metrics)"]
        API["FastAPI Control Plane<br/>(Auth · Key Tiers · Token Engine)"]
        DASH["Admin Dashboard<br/>(React + TypeScript)"]
        VLLM["LLM Engine: vLLM<br/>(Qwen4-35B-A3B · GPU)"]
        PG[("PostgreSQL<br/>Authoritative Ledger · Keys")]
        REDIS[("Redis<br/>Rolling RPM/TPM · Leases")]
        PROM["Prometheus"]
        EXP["Dedicated Exporters & Bridges<br/>(DCGM · Postgres · Redis · vLLM · FastAPI)"]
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

### 2.2 Docker Network Boundaries & Service Attachments
`internal: true` networks block external routing; multi-network containers communicate strictly across their attached networks:

| Network | `internal` | Attached Services (Full V1.0) | Purpose & Isolation |
| :--- | :--- | :--- | :--- |
| `edge_net` | `false` | `Nginx`, `FastAPI`, `Admin Dashboard`, `Grafana`, `fastapi_metrics_bridge` | Campus ingress only; Nginx has zero access to DBs or inference (`Grafana` behind Nginx auth) |
| `control_net` | `true` | `FastAPI`, `PostgreSQL`, `Redis`, `postgres_exporter`, `redis_exporter` | Isolated state, auth, and atomic quota layer (exporters use read-only restricted credentials) |
| `gateway_net` | `true` | `FastAPI`, `LiteLLM`, `vLLM`, `vllm_metrics_bridge` | Isolated inference routing; unreachable from Nginx |
| `monitoring_net` | `true` | `Prometheus`, `Grafana`, `DCGM Exporter`, `postgres_exporter`, `redis_exporter`, `vllm_metrics_bridge`, `fastapi_metrics_bridge` | Dedicated read-only `/metrics` scraping only; no admin interfaces or app credentials exposed |

### 2.3 Two-Tier API Key & Durable Quota Design
* **Tier 1 (Internal Application Keys):** For server-side campus chatbots, RAG, MCP tools, and server-hosted `code-server`. High priority + safety circuit-breaker caps (never truly unlimited, never exposed to client laptops). *(Local VS Code on student laptops uses Tier 2 / Campus-Auth keys.)*
* **Tier 2 (Personal Developer Keys):** Self-service keys for students/faculty (e.g., 10 RPM, 50,000 tokens/day, semester expiry), returning HTTP `429` (`token_limit_exceeded`) when exhausted.
* **Five Independent Limits:** `RPM` (Redis sliding-window sorted set), `TPM` (Redis sorted-set Lua script with pre-reservation & reconciliation), `Daily Token Quota`, `Monthly Token Quota`, and `Max Output Tokens` (FastAPI normalizes `max_tokens` / `max_completion_tokens`).
* **Durable Request State Machine:**
  `CREATED` → `RESERVED` → `INFERENCE_RUNNING` → `COMPLETED` | `FAILED` | `UNKNOWN`
  * Because PostgreSQL and Redis cannot share one ACID transaction, every step is **idempotent by `request_id`**.
  * **Conservative Reservation:** Reserves `input_tokens + effective_max_output_tokens` in Redis with a **renewable lease + heartbeat**.
  * **Crash Safety:** `UNKNOWN` reservations are never auto-released until reconciliation verifies the outcome.
  * **PostgreSQL Authority:** Final usage + outbox event are written in one PostgreSQL transaction (`INSERT`-only protected, append-only audit permissions for app role). Redis startup reconciliation rebuilds counters from completed + active + `UNKNOWN` records.

### 2.4 Handoff Model (Server Management Sir vs. VK Organization)
* **Sir Provides:** NVIDIA GPU VM (H100 80 GB preferred, benchmarked with `Qwen4-35B-A3B`), Ubuntu Server 22.04/24.04, NVIDIA Driver, Docker Engine + Compose v2, NVIDIA Container Toolkit, persistent NVMe/SSD storage, private network, and HTTPS/domain routing.
* **VK Provides:** Tested Docker Compose package, model config (weights downloaded to host storage, never baked into images), FastAPI + LiteLLM + Dashboard + Monitoring, and pre-staged offline artifacts before air-gapping.

---

## Part 3: Step 1 — Infrastructure Foundation (Immediate Implementation Plan)

### 3.1 Development Environment
* **Primary Dev Machine:** Windows 10/11 laptop with **Docker Desktop (WSL2 backend)**, **Docker Compose v2**, **Git**, and **Antigravity IDE**. All containers run as Linux containers; no NVIDIA GPU required for Step 1.
* **Secondary Planning Machine:** Mac laptop (no Docker; used for docs/review).
* **Production Target:** Ubuntu Server 22.04/24.04 + NVIDIA GPU (portable Linux containers, zero Windows host dependencies).

### 3.2 Strict Scope of Step 1
* **Included:** Folder structure, `docker-compose.yml` (`laptop` profile active, `nvidia` profile documented), 4 networks, PostgreSQL (pinned `postgres:16-alpine`, persistent volume, restricted app user, `pg_isready`), Redis (pinned `redis:7-alpine`, persistent volume, AOF, `requirepass`, `redis-cli ping`), FastAPI (`/health`, `/health/live`, `/health/ready`, lifespan, timeouts, non-root user), Alembic migrations (`infra_metadata` initial table + rollback test), `.env.example`, `.gitignore`, `.gitattributes`, scripts, pytest suite, and docs.
* **Explicitly Postponed (Do NOT Build in Step 1):** `vLLM`, `Qwen4-35B-A3B`, `LiteLLM`, `Nginx`, Tier 1/Tier 2 API keys, auth/SSO, RPM/TPM & outbox, `Prometheus`/`Grafana`, `Qdrant`/RAG, `MCP`, React Dashboard, `AVer`, and V2.0 licensing.
* **Boundary:** Completing Step 1 validates the infrastructure foundation only—not full production readiness.

### 3.3 Step 1 Folder Structure (`VK-AI-INFRASTRUCTURE/`)
```text
VK-AI-INFRASTRUCTURE/
├── docker-compose.yml              # Step 1 services, 4 networks, laptop & documented nvidia profiles
├── .env.example                    # Safe template for local & production variables
├── .gitignore                      # Excludes .env, secrets/, __pycache__, .pytest_cache, *.pyc
├── .gitattributes                  # Enforces LF line endings for scripts/*.sh on Windows
├── README.md
├── backend/
│   ├── Dockerfile                  # Non-root Python 3.12-slim build
│   ├── requirements.txt            # Pinned FastAPI, SQLAlchemy 2.x, psycopg, redis, Alembic, pytest
│   ├── alembic.ini
│   ├── alembic/
│   │   ├── env.py
│   │   ├── script.py.mako
│   │   └── versions/0001_initial_infra.py
│   ├── app/
│   │   ├── main.py                 # FastAPI app + lifespan
│   │   ├── api/health.py           # GET /health, /health/live, /health/ready
│   │   ├── core/config.py          # Pydantic Settings
│   │   ├── database/session.py     # SQLAlchemy 2.x pool & ping
│   │   ├── redis/client.py         # redis-py client & ping
│   │   ├── models/base.py          # DeclarativeBase + infra_metadata table
│   │   ├── schemas/health.py
│   │   └── services/health_service.py
│   └── tests/
│       ├── conftest.py
│       ├── test_health.py
│       └── test_migrations.py
├── database/init/01-init-app-user.sh
├── scripts/
│   ├── start-laptop.sh
│   ├── stop-laptop.sh
│   └── validate-step1.sh
└── docs/
    ├── architecture.md
    ├── windows-development.md
    ├── linux-deployment.md
    ├── database-migrations.md
    └── troubleshooting.md
```

### 3.4 Step 1 Acceptance Criteria (15 Checks)
1. `docker compose --profile laptop config` validates cleanly.
2. `postgres`, `redis`, and `fastapi` containers start and become `healthy`/`running`.
3. PostgreSQL `pg_isready` health check passes.
4. Redis `PING` health check passes.
5. FastAPI runs as non-root user.
6. FastAPI connects to PostgreSQL (`SELECT 1`).
7. FastAPI connects to Redis (`PING`).
8. Alembic `upgrade head` applies cleanly.
9. Alembic `downgrade` + `upgrade` rollback verified on disposable DB.
10. PostgreSQL data survives container restart.
11. Redis AOF data survives container restart.
12. FastAPI `/health/ready` recovers automatically after Postgres/Redis restart (`503` → `200`).
13. Zero DB/Redis credentials appear in health responses or logs.
14. Zero unintended public DB/Redis ports (`5432`/`6379` not exposed).
15. Verified running on Windows Docker Desktop using Linux containers (WSL2).

---

## Part 4: Handoff Instructions for the Windows Laptop Antigravity Session

When opening this workspace on the **Windows 11 laptop** in **Antigravity IDE**, paste this prompt to start immediately:

```text
Read @VK_COMPLETE_MASTER_REPORT.md.

We are on the primary Windows 11 laptop with Docker Desktop + WSL2.
Both confirmation items are approved:
1. Create VK-AI-INFRASTRUCTURE/ inside the workspace.
2. Use the minimal infra_metadata table for the initial Alembic migration.

Execute Phase 0 (Windows, WSL2, Docker Desktop, Docker Compose v2, Git, and disk audit) first, then proceed with Phase 2 (Step 1 Implementation) and Phase 3 (Validation) one phase at a time.
```
