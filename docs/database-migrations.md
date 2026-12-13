# Database Migrations Runbook (Alembic)

## Principles

* **No `create_all()`:** Schema management happens strictly via versioned Alembic migrations (`backend/alembic/versions/`).
* **Credential Separation:** `alembic/env.py` requires `MIGRATION_DATABASE_URL` (`VK_DB_MIGRATION_USER`) and intentionally refuses to fall back to the restricted runtime `DATABASE_URL` (`VK_DB_APP_USER`).

## Common Commands (Inside `fastapi` Container)

Run with explicit migration credentials (`MIGRATION_DATABASE_URL` from `.env`):

```bash
# Apply all pending migrations
docker compose --profile laptop exec -T \
  -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
  fastapi alembic upgrade head

# Check current revision
docker compose --profile laptop exec -T \
  -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
  fastapi alembic current

# Roll back one revision (or 'base' to roll back all)
docker compose --profile laptop exec -T \
  -e "MIGRATION_DATABASE_URL=${MIGRATION_DATABASE_URL}" \
  fastapi alembic downgrade -1
```

## Testing Migrations Safely

`backend/tests/test_migrations.py` targets `TEST_DATABASE_URL` (the disposable `vk_ai_test` database) and verifies `upgrade head` → `downgrade base` → `upgrade head` without affecting `vk_ai_db`.
