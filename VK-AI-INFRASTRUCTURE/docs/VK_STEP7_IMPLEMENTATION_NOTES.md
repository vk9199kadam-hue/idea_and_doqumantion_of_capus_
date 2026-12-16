# VK Campus AI — Step 7 Implementation Notes & Operational Guide

**Organization:** VK Organization  
**Project:** VK Campus AI (`VK-AI-INFRASTRUCTURE`)  
**Step:** 7 — Monitoring, Observability & Operations (Revised Phases 7.1–7.5)  
**Database Head:** `0005_monitoring_role_grants`  
**Metrics Architecture:** Alternative B — Atomic Textfile Metrics (`vk_metrics_data` shared volume)  
**Grafana Authentication:** Option A — Signed `vk_grafana_proxy_session` Gate + Separate Grafana Login

---

## 1. Starting and Reloading the Monitoring Overlay

The monitoring stack is modular and opt-in via `--profile monitoring` (`docker-compose.monitoring.yml`), leaving lightweight `./scripts/start-laptop.sh` unaffected when omitted:

```bash
# Laptop + Demo Ollama + Monitoring stack
docker compose \
  -f docker-compose.yml \
  -f docker-compose.laptop-demo.yml \
  -f docker-compose.monitoring.yml \
  --profile laptop --profile laptop-demo --profile monitoring up -d --wait

# Reload Prometheus after editing monitoring/prometheus/alerts.yml or prometheus.yml
docker exec vk-ai-infrastructure-prometheus-1 promtool check rules /etc/prometheus/alerts.yml
docker exec vk-ai-infrastructure-prometheus-1 promtool check config /etc/prometheus/prometheus.yml
docker kill --signal=HUP vk-ai-infrastructure-prometheus-1
```

Host ports `3000` (`vectorless-grafana`) and `9090` (`vectorless-prometheus`) remain completely untouched; zero monitoring containers bind host ports.

---

## 2. Provisioning `vk_monitoring_user` Safely

- **Existing PostgreSQL volumes (`vk_pg_data`, `vk_ai_test`):** Idempotent provisioning via `./scripts/provision-monitoring-role.sh` (using `vk_postgres_admin` + `POSTGRES_EXPORTER_PASSWORD` >= 16 non-placeholder chars).
- **Fresh deployments:** Automated via `database/init/01-init-app-user.sh` and Alembic revision `0005_monitoring_role_grants`.
- **Permission invariants:** `LOGIN INHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`, sole role `pg_monitor`, zero owned tables/objects, explicit `REVOKE ALL` on all 10 application/alembic/infra tables and `PUBLIC` / `vk_migrator` / `vk_postgres_admin` default privileges.

---

## 3. Alternative B Atomic Textfile Contract

- **FastAPI writer (`backend/app/services/metrics.py`):** Uses an isolated `CollectorRegistry`, writes `/var/lib/vk-metrics/metrics.prom` via a same-directory temp file -> `flush()` -> `os.fsync()` -> `chmod 0644` -> `os.replace()` inside an async lock. Never overwrites a previously valid file if collection or validation fails.
- **Metrics bridge (`monitoring/metrics_bridge/server.py`):** Runs as read-only non-root container (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges: true`) mounting `vk_metrics_data:/var/lib/vk-metrics:ro`. Serves `GET`/`HEAD /metrics` (`200` if regular UTF-8 valid Prometheus exposition within `METRICS_FRESHNESS_SECONDS=30`, else `503`), returns `404` on other paths and `405` on non-GET/HEAD methods.
- **Zero L3 path between monitoring and `fastapi:8000`:** `fastapi` does NOT join `monitoring_net`, `grafana_net`, `postgres_exporter_net`, or `redis_exporter_net`.

---

## 4. Admin Portal -> Grafana Workflow (Option A)

1. Sign into the VK Campus AI portal (`http://127.0.0.1:3001`) as an `admin` user and open **System Health** (`/admin/system`).
2. Click **Open Grafana** (`POST /api/v1/admin/monitoring/grafana-session` with Bearer JWT + CSRF double-submit header/cookie). FastAPI mints a short-lived signed `HttpOnly` cookie (`vk_grafana_proxy_session`, `Path=/grafana`, `SameSite=Lax`, Redis-backed `jti` revocation).
3. Nginx (`location /grafana/`) validates the cookie via internal `/_internal_grafana_auth` (`auth_request -> /api/v1/admin/monitoring/auth-check`), strips client `X-WEBAUTH-*` / `X-Forwarded-User` headers, and proxies to `http://grafana:3000` over `grafana_net`.
4. Complete Grafana's separate admin login (`GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` from `.env`; `GF_AUTH_ANONYMOUS_ENABLED=false`, `GF_AUTH_PROXY_ENABLED=false`) to view the 5 provisioned read-only dashboards in folder **VK Campus AI**.
5. Logging out of the portal, revoking user sessions, deactivating the user, downgrading their role, bumping `token_version`, or losing Redis/PostgreSQL availability immediately invalidates subsequent `/grafana/` requests fail-closed (`401`/`403`/`503`).
