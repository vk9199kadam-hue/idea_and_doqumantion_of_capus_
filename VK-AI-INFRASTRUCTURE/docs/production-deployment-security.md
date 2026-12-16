# Production Deployment Security Guide (H4.4)

This document describes the mandatory production security controls for `VK-AI-INFRASTRUCTURE` under TLS deployment (`deploy/nginx/prod-tls.conf` and `deploy/nginx/docker-compose.prod-tls.yml`).

---

## 1. TLS Certificates, Keys & Permissions

1. **HTTPS Only:** Port `80` (`container 8080`) unconditionally redirects `301 https://$host$request_uri`. All portal UI, API (`/api/v1/*`), OpenAI (`/v1/*`), and `/grafana/` traffic flows exclusively over TLS 1.2 / 1.3 (`container 8443`).
2. **Private Key Protection:**
   - The Nginx container runs non-root as **UID `101`** (`nginxinc/nginx-unprivileged:1.27-alpine`).
   - Store certificates outside the Git repository (e.g. `/etc/vk-ai/certs/`):
     - `fullchain.pem`: `0644` (`root:root`)
     - `privkey.pem`: `0400` owned by UID `101` (or `0600` during pre-deploy checks if using a root-installed secret mount / matching service UID):
       ```bash
       sudo install -o 101 -g 101 -m 0400 privkey.pem /etc/vk-ai/certs/privkey.pem
       sudo install -o root -g root -m 0644 fullchain.pem /etc/vk-ai/certs/fullchain.pem
       ```
   - `install-prod.sh` rejects unsafe key permissions (`mode` other than `0600`/`0400`), expired certs (<24h), and cert/key public key mismatches.

---

## 2. Environment, Cookies, RBAC & Secret Isolation

1. **`.env` Security:**
   - Must stay outside Git (`.gitignore`), owned by root/deployer, mode `0600`.
   - All core secrets (`POSTGRES_PASSWORD`, `VK_DB_MIGRATION_PASSWORD`, `VK_DB_APP_PASSWORD`, `REDIS_PASSWORD`, `LITELLM_DB_PASSWORD`, `LITELLM_ADMIN_KEY`, `LITELLM_SALT_KEY`, `JWT_SECRET_KEY`, `CSRF_SECRET_KEY`, `API_KEY_HMAC_SECRET`, and `VLLM_API_KEY` for `nvidia`) MUST be generated via OS CSPRNG (`>= 32` bytes).
   - Never reuse placeholders from `.env.example`.
2. **Production Flags (`APP_ENV=production`):**
   - `AUTH_COOKIE_SECURE=true` is enforced by FastAPI startup validation (`validate_production_cookie_security`) and `install-prod.sh`.
   - `FRONTEND_ORIGINS` MUST use `https://...` (matches Nginx Origin/Referer enforcement and CORS).
   - `ALLOWED_GATEWAY_MODELS` MUST exclude `vk-demo-qwen35` (only `vk-campus-default,vk-campus-fast,vk-campus-reasoning` or explicitly approved registry aliases).
   - `ENABLE_DEV_GATEWAY_ROUTE=false` MUST remain `false`.
   - `EXTERNAL_VLLM_ALLOW_HTTP=false` enforces HTTPS-only external vLLM targets in production.
3. **Trusted Proxy & X-Forwarded-Proto Hardening:**
   - `prod-tls.conf` explicitly passes `X-Forwarded-Proto https` on every proxied route and sets `X-Real-IP` / `X-Forwarded-For`.
   - Configure `TRUSTED_PROXY_CIDRS` strictly to the Docker `edge_net` subnet (or campus edge proxy CIDR) so client-spoofed `X-Forwarded-For` headers are ignored.
4. **Public Endpoint Reduction:**
   - `prod-tls.conf` returns `404` for `/metrics`, `/prometheus/`, `/alertmanager/`, `/api/v1/admin/monitoring/auth-check`, `/docs`, `/redoc`, and `/openapi.json`.
   - `/grafana` and `/grafana/` require an admin CSRF-issued signed `HttpOnly` proxy-session cookie validated internally via `auth_request /_internal_grafana_auth` (and all client-supplied `X-WEBAUTH-*` headers are stripped).
   - Optionally uncomment the `allow <CAMPUS_ADMIN_CIDR>; deny all;` block in `prod-tls.conf` on `/grafana` and `/grafana/` to restrict Grafana access by source IP in addition to RBAC.

---

## 3. Streaming, Gateway & Network Boundaries Preserved

- **SSE Streaming:** `/v1/` and `/api/v1/chat/completions` preserve `proxy_buffering off;`, `proxy_cache off;`, `proxy_request_buffering off;`, `gzip off;`, `proxy_read_timeout 300s;`, and `X-Accel-Buffering: no`.
- **Control Plane Authority:** FastAPI on `edge_net`/`control_net`/`gateway_net` remains the sole public API and quota authority; `LITELLM_ADMIN_KEY` remains isolated in `litellm` and `litellm_sync`, never in `fastapi`.
- **Outbound SSRF Guard:** `llm_egress_proxy` remains on `gateway_net` + `llm_egress_net`, enforcing CIDR allowlists (`EXTERNAL_VLLM_ALLOWED_CIDRS`) and port restrictions (`EXTERNAL_VLLM_ALLOWED_PORTS`).

---

## 4. Safe Operations Lifecycle

- **Upgrades:** Always execute `./scripts/upgrade.sh --profile <profile>` so pinned `@sha256` image digests and pre-upgrade verified backups run before `alembic upgrade head`.
- **Backups & Tested Recovery:** Schedule `./scripts/backup.sh --profile <profile>` to encrypted/restricted off-host storage (`0700`/`0600` permissions, `SHA256SUMS` verified, zero `.env` inclusion). Test `./scripts/restore.sh` periodically against disposable volumes rather than production data.
- **Secret Rotation:** Use dual-key rotation fields (`JWT_PREVIOUS_SECRET_KEY`, `API_KEY_HMAC_PREVIOUS_SECRET` + `API_KEY_HMAC_PREVIOUS_VERSION`) to rotate keys cleanly without immediate downtime.
