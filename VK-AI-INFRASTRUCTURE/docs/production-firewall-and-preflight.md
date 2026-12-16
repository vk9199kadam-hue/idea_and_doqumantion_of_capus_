# Production Host Firewall & Preflight Guide (H4.4)

This guide defines the mandatory Ubuntu 22.04 / 24.04 firewall, port, and host preflight rules for `VK-AI-INFRASTRUCTURE`.

---

## 1. Public & Private Host Port Matrix

When deployed with `deploy/nginx/docker-compose.prod-tls.yml`, **only Nginx (`frontend`) publishes host ports**:

| Host Port | Protocol | Exposure | Purpose | Source Restriction |
|---|---|---|---|---|
| `443` (`VK_HTTPS_PORT`) | TCP | Campus / Authorized Network | HTTPS portal, `/api/v1/*`, `/v1/*`, and authenticated `/grafana/` | Campus CIDR / institutional perimeter |
| `80` (`VK_HTTP_PORT`) | TCP | Optional (redirect only) | Immediate `301` redirect to `https://$host$request_uri` | Campus CIDR |
| `22` | TCP | Admin Bastion Only | SSH host administration | Restricted admin bastion IPs |

All internal platform services **MUST NEVER** have public host ports or external routing:

- `postgres` (`5432`) — internal `control_net`, `postgres_exporter_net`
- `redis` (`6379`) — internal `control_net`, `redis_exporter_net`
- `litellm` (`4000`) — internal `gateway_net`, `litellm_db_net` (and `inference_net` under `nvidia`)
- `litellm_db` (`5432`) — internal `litellm_db_net`
- `litellm_sync` — internal `control_net`, `gateway_net`
- `llm_egress_proxy` (`8098`) — internal `gateway_net`, `llm_egress_net`
- `fastapi` (`8000`) — `ports: !override []` in TLS overlay (reached solely by Nginx over `edge_net`)
- `vllm` (`8000`) — internal `inference_net` only
- `metrics_bridge` (`9101`), `prometheus` (`9090`), `alertmanager` (`9093`), `grafana` (`3000`), `postgres_exporter` (`9187`), `redis_exporter` (`9121`), `dcgm_exporter` (`9400`) — unpublished; behind Nginx `/grafana/` proxy-session gate only

---

## 2. Example Host Firewall (`ufw` / Ubuntu 22.04 & 24.04)

Configure UFW explicitly before opening campus traffic:

```bash
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow from <ADMIN_BASTION_CIDR> to any port 22 proto tcp comment "VK Ops SSH"
sudo ufw allow 80/tcp comment "VK HTTP->HTTPS 301 Redirect Only"
sudo ufw allow 443/tcp comment "VK Campus AI HTTPS Ingress"
sudo ufw enable
sudo ufw status verbose
```

To enforce defense-in-depth against SSRF or cloud metadata access from Docker containers:

```bash
# Explicitly block container/host access to link-local cloud metadata on DOCKER-USER
sudo iptables -I DOCKER-USER -d 169.254.169.254/32 -j DROP
sudo iptables -I DOCKER-USER -d 169.254.0.0/16 -j DROP
```

(`llm_egress_proxy` and `backend/app/services/ssrf_guard.py` already reject loopback, link-local, metadata, multicast, and unapproved CIDRs at the application/proxy layer.)

---

## 3. Host Hardware & OS Preflight

Run the preflight & secret generator script prior to launching production services:

```bash
./scripts/install-prod.sh \
  --profile external \
  --template .env.production.example \
  --env-file .env \
  --generate-secrets \
  --tls-cert /etc/vk-ai/certs/fullchain.pem \
  --tls-key /etc/vk-ai/certs/privkey.pem \
  --prepare-only
```

Verify:

1. **OS:** Ubuntu `22.04` LTS or `24.04` LTS.
2. **Container Runtime:** Docker Engine + Docker Compose v2 (`>= 2.x`).
3. **Utilities:** `bash`, `docker`, `python3`, `openssl`, `sha256sum`, `curl`, `df`, `nproc`.
4. **Disk & Memory:** Minimum thresholds (`VK_MIN_CPU_CORES=4`, `VK_MIN_RAM_MB=8192`, `VK_MIN_DISK_MB=20480`, plus NVMe space for database WAL/backups and future model storage).
5. **Ports:** TCP `80` and `443` free and unbound before container startup.
6. **Hardware-Gated GPU Profile (`nvidia`):** Do **not** activate `--profile nvidia` or `./scripts/start-nvidia.sh` until Step 3B.1 (`nvidia-smi`, `nvidia-ctk`, pinned `VLLM_IMAGE` `@sha256:` digest, and NVMe `Qwen4` staging) passes on the physical GPU host.
