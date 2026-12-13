# Troubleshooting Guide

## 1. Shell Script Fails with `bad interpreter` or `\r` Errors
* Ensure `.gitattributes` has `*.sh text eol=lf` and re-save/checkout `.sh` files with LF line endings.

## 2. `postgres` Init Script (`01-init-app-user.sh`) Did Not Run
* PostgreSQL `docker-entrypoint-initdb.d` scripts run **only when the `vk_pg_data` volume is empty**.
* If `.env` usernames/passwords changed after first boot during local dev, reset the volume (`docker compose --profile laptop down -v`) and start again. *(Never run `-v` in production!)*

## 3. `alembic upgrade head` Fails with `MIGRATION_DATABASE_URL must be set`
* The running `fastapi` container intentionally omits migration/admin credentials. Pass `-e MIGRATION_DATABASE_URL=...` when running Alembic, or use `./scripts/start-laptop.sh`.

## 4. `/health/ready` Returns `503 Service Unavailable`
* Inspect container statuses: `docker compose --profile laptop ps`.
* Inspect logs: `docker compose --profile laptop logs postgres redis fastapi`.
* Once `postgres` or `redis` recovers, `/health/ready` automatically returns `200 OK` without restarting `fastapi`.

## 5. `litellm` Takes Longer on First-Ever Boot
* On a brand-new `vk_litellm_pg_data` volume, LiteLLM applies initial Prisma migrations into `litellm_db`. `docker-compose.yml` configures `start_period: 180s`; subsequent restarts start quickly.

## 6. LiteLLM Gateway Returns `401` or `403`, or FastAPI Returns `400 invalid_model`
* `401`: Re-run `./scripts/provision-litellm-keys.sh --laptop` and recreate `fastapi`.
* `403 key_model_access_denied` / `400 invalid_model`: Expected when a key or FastAPI `ALLOWED_GATEWAY_MODELS` rejects `vk-test-*`, unknown aliases, or `vk-demo-qwen35` in production (`--prod` / `nvidia`).

## 7. Ollama `vk-demo-qwen35` Returns `404 model not found` or `503 gateway_unavailable`
* Models are never auto-downloaded during inference. Run `./scripts/pull-demo-model.sh` to pull `qwen3.5:2b` into `vk_ollama_data`.
* Cold loading `qwen3.5:2b` on CPU / SATA HDD takes ~2.5 minutes (`load_duration ~154s`); verify `LITELLM_READ_TIMEOUT_SECONDS=240.0` in `.env` and `timeout: 240` in `litellm/config/config.yaml`.

## 8. `start-laptop.sh` or `start-nvidia.sh` Exits With Profile Conflict or Blocked Gate
* `laptop`/`laptop-demo` cannot be combined with `nvidia` (check CLI args and `COMPOSE_PROFILES`).
* `start-nvidia.sh` intentionally blocks unless `VK_STEP3B_HARDWARE_APPROVED=true` after completing Step 3B.1 on the college Ubuntu GPU server.
