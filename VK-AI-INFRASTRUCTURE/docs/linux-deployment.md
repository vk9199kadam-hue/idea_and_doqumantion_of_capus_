# Linux Server Deployment Guide (Future Target — Untested in Step 1)

> **Note:** Step 1 validates the `laptop` profile on Windows Docker Desktop + WSL2 only. The `nvidia` GPU target (`vllm` + `Qwen`) will be added and validated in Steps 2–3 on Ubuntu Server 22.04/24.04 LTS.

## Future Host Prerequisites

* Ubuntu Server 22.04 LTS or 24.04 LTS
* Compatible NVIDIA driver (`nvidia-smi` verified)
* Docker Engine + Docker Compose v2 plugin
* NVIDIA Container Toolkit (`nvidia-ctk`)
* Root-owned `0600` `.env` or secret files (never committed to Git)

## Step 1 Foundation Commands on Ubuntu (Pre-GPU)

```bash
chmod 600 .env
docker compose --profile laptop config
docker compose --profile laptop up -d --build --wait
set -a && . ./.env && set +a
docker compose --profile laptop exec -T -e MIGRATION_DATABASE_URL="$MIGRATION_DATABASE_URL" fastapi alembic upgrade head
curl -f http://127.0.0.1:8000/health/ready
```
