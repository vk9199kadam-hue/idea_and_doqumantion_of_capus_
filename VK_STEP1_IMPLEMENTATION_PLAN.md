# VK Organization — V1.0 Step 1 Technical Implementation Plan

> **Purpose:** Complete technical blueprint for **V1.0 Step 1 (Infrastructure Foundation)**, designed for development on the primary **Windows Laptop (Docker Desktop + WSL2 + Antigravity IDE)** and future deployment on **Ubuntu Server + NVIDIA GPU**.  
> **Architectural Source of Truth:** [VK_AI_INFRASTRUCTURE_PLAN.md](./VK_AI_INFRASTRUCTURE_PLAN.md)

---

## 1. Environment Audit Checklist

### Observed on Secondary Planning Machine (Mac)
* **Workspace:** `/Users/apple/Desktop/1_vichar` contains [VK_AI_INFRASTRUCTURE_PLAN.md](./VK_AI_INFRASTRUCTURE_PLAN.md).
* **Git:** `git version 2.55.0` verified.
* **Docker:** Not installed on Mac (secondary machine used for documentation, review, and planning).

### Pre-Implementation Audit Checklist (Run on Primary Windows Laptop Before Phase 2)
- [ ] **Windows OS:** `winver` / `systeminfo` (Windows 10/11 64-bit).
- [ ] **WSL2:** `wsl --status` and `wsl -l -v` (confirm WSL2 backend enabled and Ubuntu distro healthy).
- [ ] **Docker Desktop:** Confirm Docker Desktop is running with **Use the WSL 2 based engine** enabled (`docker info`).
- [ ] **Docker Compose v2:** `docker compose version` (confirm v2.x).
- [ ] **Git:** `git --version` and `git config --list` (ensure `core.autocrlf=input` or `.gitattributes` LF enforcement for `.sh` scripts).
- [ ] **Disk Space:** Confirm sufficient free space on WSL2 virtual disk (`df -h` inside WSL2).

---

## 2. Final Folder Structure (`VK-AI-INFRASTRUCTURE/`)

Every directory has an explicit Step 1 purpose (no empty placeholder directories):

```text
VK-AI-INFRASTRUCTURE/
├── docker-compose.yml              # Step 1 services, 4 networks, laptop & documented nvidia profiles
├── .env.example                    # Safe template for local & production variables
├── .gitignore                      # Excludes .env, secrets/, __pycache__, .pytest_cache, *.pyc
├── .gitattributes                  # Enforces LF line endings for scripts/*.sh on Windows
├── README.md                       # Step 1 overview, quickstart, and architecture boundaries
├── backend/
│   ├── Dockerfile                  # Non-root Python 3.12-slim build
│   ├── requirements.txt            # Pinned FastAPI, SQLAlchemy 2.x, psycopg, redis, Alembic, pytest
│   ├── alembic.ini                 # Alembic config reading DB URL from environment
│   ├── alembic/
│   │   ├── env.py                  # SQLAlchemy Base.metadata integration
│   │   ├── script.py.mako
│   │   └── versions/
│   │       └── 0001_initial_infra.py
│   ├── app/
│   │   ├── __init__.py
│   │   ├── main.py                 # FastAPI app + lifespan (DB/Redis init & clean shutdown)
│   │   ├── api/
│   │   │   ├── __init__.py
│   │   │   └── health.py           # GET /health, /health/live, /health/ready
│   │   ├── core/
│   │   │   ├── __init__.py
│   │   │   └── config.py           # Pydantic Settings (timeouts, CORS, DB/Redis config)
│   │   ├── database/
│   │   │   ├── __init__.py
│   │   │   └── session.py          # SQLAlchemy 2.x engine, pooling, session & ping helper
│   │   ├── redis/
│   │   │   ├── __init__.py
│   │   │   └── client.py           # redis-py client, lifecycle & PING helper
│   │   ├── models/
│   │   │   ├── __init__.py
│   │   │   └── base.py             # SQLAlchemy DeclarativeBase + minimal infra_metadata table
│   │   ├── schemas/
│   │   │   ├── __init__.py
│   │   │   └── health.py           # Pydantic response models for health endpoints
│   │   └── services/
│   │       ├── __init__.py
│   │       └── health_service.py   # Orchestrates DB + Redis readiness checks with timeouts
│   └── tests/
│       ├── __init__.py
│       ├── conftest.py
│       ├── test_health.py          # Live/ready/failure/no-secret-leakage tests
│       └── test_migrations.py      # Alembic upgrade/downgrade verification on disposable DB
├── database/
│   └── init/
│       └── 01-init-app-user.sh     # Creates restricted non-superuser app DB role on first boot
├── scripts/
│   ├── start-laptop.sh             # Starts Step 1 laptop profile & verifies health
│   ├── stop-laptop.sh              # Cleanly stops containers (preserves volumes)
│   └── validate-step1.sh           # Runs Compose config check, migrations, pytest & port audit
└── docs/
    ├── architecture.md             # V1.0 architecture & Step 1 boundary
    ├── windows-development.md      # Windows Docker Desktop + WSL2 guide
    ├── linux-deployment.md         # Future Ubuntu + NVIDIA deployment guide (untested in Step 1)
    ├── database-migrations.md      # Alembic upgrade & rollback runbook
    └── troubleshooting.md          # WSL2, line endings, DB/Redis recovery guide
```

*(Note: `monitoring/` is omitted in Step 1 rather than creating an empty directory; it will be added in Step 7 when Prometheus/Grafana configs are introduced.)*

---

## 3. Service Architecture (Step 1)

* **`fastapi` (VK Control Plane Foundation):** Serves `/health`, `/health/live`, `/health/ready`; manages SQLAlchemy 2.x and `redis-py` connection pools via FastAPI `lifespan`. Exposes port `8000` to `localhost` only (`127.0.0.1:8000:8000`) for laptop dev until `Nginx` is added in a later step.
* **`postgres` (Authoritative State Store):** Runs in `control_net` with zero host ports, persistent named volume `vk_pg_data`, and a dedicated non-superuser application role.
* **`redis` (Cache & Future Quota Store):** Runs in `control_net` with zero host ports, `AOF` persistence, `requirepass` authentication, and persistent named volume `vk_redis_data`.

---

## 4. Docker Network Attachment Matrix

All four v1.0 networks are defined in `docker-compose.yml` so network topology is locked from Day 1, without adding fake placeholder containers:

| Network | `internal` | Step 1 Attached Services | Future V1.0 Attached Services (Documented) |
| :--- | :--- | :--- | :--- |
| `edge_net` | `false` | `fastapi` | `nginx`, `dashboard`, `grafana`, `fastapi_metrics_bridge` |
| `control_net` | `true` | `fastapi`, `postgres`, `redis` | `postgres_exporter`, `redis_exporter` |
| `gateway_net` | `true` | *(reserved — no Step 1 containers)* | `fastapi`, `litellm`, `vllm`, `vllm_metrics_bridge` |
| `monitoring_net` | `true` | *(reserved — no Step 1 containers)* | `prometheus`, `grafana`, `dcgm_exporter`, exporters/bridges |

---

## 5. Docker Compose Profile Strategy

* **`laptop` profile (Active in Step 1):** Runs `postgres`, `redis`, and `fastapi` on Windows Docker Desktop + WSL2 (Linux containers, no GPU required).
* **`nvidia` profile (Documented Stub / Future Target):** Defined/documented for Ubuntu Server + NVIDIA Container Toolkit (`vllm` GPU reservation), **not** started or claimed as tested in Step 1.

---

## 6. PostgreSQL Configuration

* **Image:** Pin stable `postgres:16-alpine` (exact patch tag/digest verified at Phase 2 start).
* **Volume:** Named Docker volume `vk_pg_data:/var/lib/postgresql/data` (avoids Windows NTFS bind-mount permission issues).
* **Roles:** `POSTGRES_USER` (bootstrap admin, used only for init/migrations) + separate restricted `VK_DB_APP_USER` created by `database/init/01-init-app-user.sh` for FastAPI runtime.
* **Health Check:** `pg_isready -U ${POSTGRES_USER} -d ${POSTGRES_DB}` (`interval: 10s`, `timeout: 5s`, `retries: 5`).
* **Restart Policy:** `unless-stopped`.
* **Pooling:** SQLAlchemy `QueuePool` (`pool_size=10`, `max_overflow=20`, `pool_pre_ping=True`, `pool_recycle=1800`).
* **Initial Schema:** Minimal `infra_metadata` table (`key`, `value`, `updated_at`) to prove Alembic migrations and DB writes/reads without prematurely creating auth or quota tables.

---

## 7. Redis Configuration

* **Image:** Pin stable `redis:7-alpine` (exact patch tag verified at Phase 2 start).
* **Volume:** Named Docker volume `vk_redis_data:/data`.
* **Security & Persistence Command:**
  `redis-server --appendonly yes --appendfsync everysec --requirepass ${REDIS_PASSWORD}`
* **Health Check:** `redis-cli ping` using `REDISCLI_AUTH` env var in the healthcheck so the password is not exposed in process listings.
* **Ports:** None published to host.
* **Restart Policy:** `unless-stopped`.
* **Future Recovery Note:** In later steps, Redis serves as the fast reservation/counter cache; if `vk_redis_data` is ever lost, FastAPI startup reconciliation will rebuild daily/monthly counters and active leases from PostgreSQL.

---

## 8. FastAPI Architecture

* **Stack:** Python 3.12, FastAPI, Pydantic Settings, SQLAlchemy 2.x, `psycopg[binary]` (v3), `redis` (`redis-py`), Alembic, Uvicorn, Pytest.
* **Container Security:** Runs as non-root user (`vkapp`), `PYTHONDONTWRITEBYTECODE=1`, `PYTHONUNBUFFERED=1`.
* **Endpoints:**
  * `GET /health` → Overall summary (`status`, `service`, `version`, `timestamp`, component statuses `up`/`down`).
  * `GET /health/live` → Liveness probe (`200 OK` if process is responsive).
  * `GET /health/ready` → Readiness probe (`200 OK` only if both PostgreSQL `SELECT 1` and Redis `PING` succeed within a strict 2-second timeout; otherwise `503 Service Unavailable`).
* **Safety:** Strict CORS (disabled/empty by default, configurable via env—no `*` wildcard), zero passwords/DSNs/secrets in JSON responses or logs.

---

## 9. Alembic Migration Design

* `alembic.ini` + `alembic/env.py` wired directly to `app.models.base.Base.metadata` and `app.core.config.Settings.database_url`.
* **No `Base.metadata.create_all()`** in `main.py`—schema changes happen strictly via versioned Alembic migrations (`alembic upgrade head`).
* **Rollback:** Tested via `alembic downgrade -1` and `alembic upgrade head` against a disposable test database (`vk_ai_test`).

---

## 10. Security & Secrets Strategy

* **Git Hygiene:** `.gitignore` blocks `.env`, `.env.*` (except `.env.example`), `secrets/`, and local volumes.
* **Local Dev (Windows Laptop):** `.env` copied from `.env.example` with local dev passwords.
* **Future Production (Ubuntu Server):** Root-owned `0600` secret files mounted read-only into containers (or `.env.prod` `0600`), never baked into Docker images.
* **Port Isolation:** Only FastAPI (`127.0.0.1:8000`) is reachable from the host in Step 1; PostgreSQL (`5432`) and Redis (`6379`) have zero host `ports`.

---

## 11. Windows Development Commands (PowerShell / WSL2)

```powershell
# 1. Copy environment template and set local passwords
Copy-Item .env.example .env

# 2. Validate Compose configuration
docker compose --profile laptop config

# 3. Build and start Step 1 services
docker compose --profile laptop up -d --build

# 4. Run Alembic migrations
docker compose --profile laptop exec fastapi alembic upgrade head

# 5. Verify health endpoints
Invoke-RestMethod http://127.0.0.1:8000/health/live
Invoke-RestMethod http://127.0.0.1:8000/health/ready
Invoke-RestMethod http://127.0.0.1:8000/health

# 6. Run automated tests
docker compose --profile laptop exec fastapi pytest -v
```

---

## 12. Future Ubuntu Deployment Commands (Untested in Step 1)

```bash
# Future Ubuntu Server target (Step 1 foundation only)
chmod 600 .env
docker compose --profile laptop config
docker compose --profile laptop up -d --build
docker compose --profile laptop exec fastapi alembic upgrade head
curl -f http://127.0.0.1:8000/health/ready
```
*(In Steps 2–3, `--profile nvidia` will be validated on the college GPU VM.)*

---

## 13. Automated Test Strategy (`pytest`)

* **`test_health.py`:**
  * Verifies `/health/live` returns `200`.
  * Verifies `/health/ready` returns `200` when Postgres & Redis are up, and `503` when either dependency is unreachable (mocked/simulated failure).
  * Asserts response bodies contain **no** connection strings, passwords, or secret keys.
* **`test_migrations.py`:**
  * Runs `alembic upgrade head`, verifies `infra_metadata` table exists, runs `alembic downgrade base`, and re-runs `alembic upgrade head` on a disposable test DB.

---

## 14. Restart & Recovery Test Strategy (Manual Validation)

1. **PostgreSQL Persistence:** Insert a row into `infra_metadata`, run `docker compose --profile laptop restart postgres`, verify the row still exists.
2. **Redis AOF Persistence:** Set a test key in Redis, run `docker compose --profile laptop restart redis`, verify the key survives via AOF.
3. **Resilience / Recovery:** Stop `postgres` → verify `/health/ready` returns `503` → start `postgres` → verify `/health/ready` automatically recovers to `200` without restarting `fastapi`. Repeat for `redis`.
4. **Port Exposure Audit:** Run `docker compose --profile laptop ps` and confirm `5432` and `6379` are **not** published on `0.0.0.0`.

---

## 15. Phase-by-Phase Implementation Schedule

* **Phase 0 (Done on Mac / Pending on Windows):** Workspace inspected; Windows Docker/WSL2 audit run before Phase 2.
* **Phase 1 (Current):** Technical Implementation Plan review & approval.
* **Phase 2 (Implementation):** Scaffold `VK-AI-INFRASTRUCTURE/`, Compose, networks, Postgres, Redis, FastAPI, health endpoints, Alembic.
* **Phase 3 (Validation):** Build & run on Windows Docker Desktop + WSL2, execute migrations, `pytest`, persistence, and restart/recovery tests.
* **Phase 4 (Documentation & Handoff):** Finalize `README.md` + `docs/` and produce Step 1 Acceptance Report.

---

## 16. Step 1 Acceptance Checklist (15 Criteria)

- [ ] `docker compose --profile laptop config` validates with zero errors.
- [ ] `postgres`, `redis`, and `fastapi` containers start and reach `healthy`/`running`.
- [ ] PostgreSQL `pg_isready` health check passes.
- [ ] Redis `PING` health check passes.
- [ ] FastAPI starts cleanly as non-root user.
- [ ] FastAPI connects to PostgreSQL (`SELECT 1`).
- [ ] FastAPI connects to Redis (`PING`).
- [ ] Alembic `upgrade head` applies cleanly.
- [ ] Alembic `downgrade` + `upgrade` rollback verified on disposable DB.
- [ ] PostgreSQL data survives container restart.
- [ ] Redis AOF data survives container restart.
- [ ] FastAPI `/health/ready` recovers automatically after Postgres/Redis restart.
- [ ] Zero DB/Redis credentials appear in health responses or container logs.
- [ ] Zero unintended public DB/Redis ports (`5432`/`6379` not exposed).
- [ ] Verified running on Windows Docker Desktop using Linux containers (WSL2).

---

## 17. Risks, Dependencies & Unresolved Decisions

* **Mac vs. Windows Execution Split:** Because Docker is not installed on this Mac, Phase 2 file creation can happen here or on the Windows laptop, while **Phase 3 container execution and all 15 acceptance tests must be run on the Windows Docker Desktop + WSL2 laptop**.
* **Exact Image & Package Pinning:** Exact patch versions (`postgres:16.x`, `redis:7.x`, `fastapi`, `sqlalchemy`, `psycopg`, `redis`, `alembic`) will be verified and pinned in `docker-compose.yml` and `requirements.txt` during Phase 2.
* **CRLF vs. LF Line Endings:** Windows Git checkouts can break Linux `.sh` scripts with `\r\n`; mitigated via `.gitattributes` enforcing `eol=lf`.

---

## Decision Summary

| Status | Items |
| :--- | :--- |
| **Approved (V1.0 Frozen Scope)** | 4-network topology (`edge_net`, `control_net`, `gateway_net`, `monitoring_net`), Postgres + Redis internal-only isolation, FastAPI `/health/*` endpoints, Alembic-only migrations, non-root FastAPI container, `laptop` profile for Windows WSL2. |
| **Requires Confirmation** | 1. Target path (`VK-AI-INFRASTRUCTURE/` inside workspace).<br>2. Minimal `infra_metadata` table for the initial Alembic migration. |
| **Postponed to Later Steps** | `vLLM`, `Qwen4-35B-A3B`, `LiteLLM`, `Nginx`, Tier 1/Tier 2 API keys, auth/SSO, RPM/TPM & transactional outbox, `Prometheus`/`Grafana`, `Qdrant`/RAG, `MCP`, React Dashboard, `AVer`, and V2.0 licensing. |
