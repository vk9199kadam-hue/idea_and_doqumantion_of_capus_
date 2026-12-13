# Troubleshooting Guide (Step 1)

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
* On a brand-new `vk_litellm_pg_data` volume, LiteLLM applies 269 initial Prisma migrations into `litellm_db`. `docker-compose.yml` configures `start_period: 180s` to accommodate first-boot initialization; subsequent restarts start in seconds.

## 6. LiteLLM Gateway Returns `401` or `403`
* `401`: Re-run `./scripts/provision-litellm-keys.sh` and restart `fastapi` (`docker compose --profile laptop up -d fastapi`) so `LITELLM_GATEWAY_KEY` is populated.
* `403 key_model_access_denied`: Expected when `LITELLM_GATEWAY_KEY` attempts to invoke a `vk-test-*` or unknown alias; FastAPI maps this to `400 invalid_model`.

