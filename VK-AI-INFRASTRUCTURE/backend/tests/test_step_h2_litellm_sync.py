"""Phase H2 tests for isolated LiteLLM sync operator, idempotency, drift, secret redaction, and boundary separation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import uuid

from alembic import command
import httpx
from httpx import AsyncClient, MockTransport, Response
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.auth import User
from app.models.model_registry import ModelProviderType, ModelRegistry, ModelScope, ModelSyncStatus
from app.schemas.model_registry import ModelRegistryCreateRequest, ModelRegistryUpdateRequest
from app.services.litellm_sync import reconcile_model_registry_with_litellm, scrub_sync_error
from app.services.model_registry import (
    activate_registered_model,
    deactivate_registered_model,
    register_model,
    update_registered_model,
)
from app.sync_models import SyncOperatorSettings
from app.auth.passwords import password_service_from_settings
from tests.test_migrations import _alembic_config

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _get_test_db_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.fail("TEST_DATABASE_URL must be set to run Phase H2 sync tests.")
    runtime_url = get_settings().database_url.get_secret_value().strip()
    assert url != runtime_url
    return url


def test_sync_operator_settings_excludes_unrelated_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """SyncOperatorSettings boots cleanly WITHOUT REDIS_URL, JWT, CSRF, HMAC, or LITELLM_GATEWAY_KEY."""
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://vk_app_user:dummy@postgres:5432/vk_ai_db")
    monkeypatch.setenv("LITELLM_ADMIN_KEY", "sk-admin-sync-only")
    for forbidden in (
        "REDIS_URL",
        "REDIS_PASSWORD",
        "JWT_SECRET_KEY",
        "CSRF_SECRET_KEY",
        "API_KEY_HMAC_SECRET",
        "LITELLM_GATEWAY_KEY",
        "LITELLM_SALT_KEY",
    ):
        monkeypatch.delenv(forbidden, raising=False)

    cfg = SyncOperatorSettings(_env_file=None)
    assert cfg.litellm_admin_key.get_secret_value() == "sk-admin-sync-only"
    assert not hasattr(cfg, "redis_url")
    assert not hasattr(cfg, "jwt_secret_key")
    assert not hasattr(cfg, "api_key_hmac_secret")
    assert not hasattr(cfg, "litellm_gateway_key")


def test_scrub_sync_error_redacts_credentials() -> None:
    raw = "Upstream auth failed using Bearer sk-super-secret-xyz and sk-admin-key-12345"
    scrubbed = scrub_sync_error(raw, extra_secrets=["sk-super-secret-xyz"])
    assert "sk-super-secret-xyz" not in scrubbed
    assert "sk-admin-key-12345" not in scrubbed
    assert "[REDACTED]" in scrubbed


@pytest.fixture(scope="module")
def ensure_sync_db_head() -> str:
    test_db_url = _get_test_db_url()
    cfg = _alembic_config(test_db_url)
    command.upgrade(cfg, "head")
    return test_db_url


@pytest.mark.asyncio
async def test_reconcile_model_registry_lifecycle_idempotency_and_drift(
    ensure_sync_db_head: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_db_url = ensure_sync_db_head

    monkeypatch.setenv("EXTERNAL_VLLM_ALLOWED_CIDRS", "10.240.0.0/16")
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOWED_PORTS", "443,8443")
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOW_HTTP", "false")
    get_settings.cache_clear()
    settings = get_settings()

    engine = create_async_engine(test_db_url)
    async with engine.connect() as conn:
        outer_tx = await conn.begin()
        sf = async_sessionmaker(
            bind=conn,
            class_=AsyncSession,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        db = sf()

        admin = User(
            id=uuid.uuid4(),
            email=f"sync-admin-{uuid.uuid4().hex[:6]}@vk.edu",
            campus_id=f"SYNC-{uuid.uuid4().hex[:6]}",
            full_name="Sync Admin",
            department="Infra",
            role="admin",
            password_hash=password_service_from_settings(settings).hash_password("ValidPass#2026"),
            is_active=True,
            is_locked=False,
            must_change_password=False,
        )
        db.add(admin)
        await db.commit()

        row = await register_model(
            db,
            body=ModelRegistryCreateRequest(
                alias="vk-campus-sync-ext",
                display_name="Sync Ext Model",
                provider_type=ModelProviderType.EXTERNAL_VLLM,
                upstream_model_id="Qwen/Qwen4-35B-A3B",
                api_base="https://10.240.2.20:8443/v1",
                secret_ref="VLLM_API_KEY",
                scope=ModelScope.CAMPUS,
            ),
            actor_user_id=admin.id,
            settings=settings,
        )
        row = await activate_registered_model(
            db, model_id=row.id, actor_user_id=admin.id, settings=settings
        )

        litellm_models: dict[str, dict] = {}
        calls: list[tuple[str, str]] = []
        gateway_key_updates: list[list[str]] = []

        def _handler(request: httpx.Request) -> Response:
            calls.append((request.method, request.url.path))
            assert request.headers.get("Authorization") == "Bearer sk-admin-test"
            if request.url.path in {"/v1/model/info", "/model/info"}:
                return Response(200, json={"data": list(litellm_models.values())})
            if request.url.path == "/model/new":
                body = json.loads(request.content.decode("utf-8"))
                # Enforce zero retries invariant + resolved secret in memory only
                assert body["litellm_params"]["max_retries"] == 0
                assert body["litellm_params"]["api_key"] == "resolved-runtime-secret-xyz"
                mid = f"litellm-id-{len(litellm_models) + 1}"
                litellm_models[mid] = {
                    "model_name": body["model_name"],
                    "litellm_params": {
                        "model": body["litellm_params"]["model"],
                        "api_base": body["litellm_params"]["api_base"],
                        "max_retries": body["litellm_params"]["max_retries"],
                    },
                    "model_info": {
                        "id": mid,
                        "vk_registry_id": body["model_info"]["vk_registry_id"],
                        "vk_config_version": body["model_info"]["vk_config_version"],
                    },
                }
                return Response(200, json={"model_info": {"id": mid}})
            if request.url.path == "/model/delete":
                body = json.loads(request.content.decode("utf-8"))
                litellm_models.pop(body["id"], None)
                return Response(200, json={"deleted": body["id"]})
            if request.url.path == "/key/update":
                body = json.loads(request.content.decode("utf-8"))
                gateway_key_updates.append(body["models"])
                return Response(200, json={"key_alias": body["key_alias"], "models": body["models"]})
            return Response(404)

        client = AsyncClient(base_url="http://litellm:4000", transport=MockTransport(_handler))
        env_map = {"VLLM_API_KEY": "resolved-runtime-secret-xyz"}

        # Pass 1: Adds new active model and updates gateway virtual key
        s1 = await reconcile_model_registry_with_litellm(
            db,
            settings=settings,
            litellm_base_url="http://litellm:4000",
            litellm_admin_key="sk-admin-test",
            env_map=env_map,
            client_override=client,
        )
        assert s1.synced == 1
        assert s1.failed == 0
        assert s1.gateway_key_updated is True
        assert "vk-campus-sync-ext" in gateway_key_updates[-1]

        # Pass 2: Idempotent no-op
        calls.clear()
        s2 = await reconcile_model_registry_with_litellm(
            db,
            settings=settings,
            litellm_base_url="http://litellm:4000",
            litellm_admin_key="sk-admin-test",
            env_map=env_map,
            client_override=client,
        )
        assert s2.unchanged == 1
        assert s2.synced == 0
        assert all(path in {"/v1/model/info", "/model/info"} for _, path in calls)

        # Pass 3: Mutate model config -> pending config_version bump -> deletes old + creates new
        await update_registered_model(
            db,
            model_id=row.id,
            body=ModelRegistryUpdateRequest(api_base="https://10.240.2.21:8443/v1"),
            actor_user_id=admin.id,
            settings=settings,
        )
        s3 = await reconcile_model_registry_with_litellm(
            db,
            settings=settings,
            litellm_base_url="http://litellm:4000",
            litellm_admin_key="sk-admin-test",
            env_map=env_map,
            client_override=client,
        )
        assert s3.synced == 1
        await db.refresh(row)
        assert row.synced_config_version == row.config_version

        # Pass 4: Simulate external drift in LiteLLM -> sync detects drift & self-heals
        for entry in litellm_models.values():
            entry["litellm_params"]["api_base"] = "https://10.240.99.99:8443/v1"
        s4 = await reconcile_model_registry_with_litellm(
            db,
            settings=settings,
            litellm_base_url="http://litellm:4000",
            litellm_admin_key="sk-admin-test",
            env_map=env_map,
            client_override=client,
        )
        assert s4.drifted == 1
        assert s4.synced == 1
        await db.refresh(row)
        assert row.sync_status == ModelSyncStatus.SYNCED.value

        # Pass 5: Deactivate -> removes from LiteLLM + updates gateway key allowlist without alias
        await deactivate_registered_model(db, model_id=row.id, actor_user_id=admin.id)
        s5 = await reconcile_model_registry_with_litellm(
            db,
            settings=settings,
            litellm_base_url="http://litellm:4000",
            litellm_admin_key="sk-admin-test",
            env_map=env_map,
            client_override=client,
        )
        assert s5.disabled == 1
        assert "vk-campus-sync-ext" not in gateway_key_updates[-1]
        await db.refresh(row)
        assert row.litellm_model_id is None
        assert row.sync_status == ModelSyncStatus.DISABLED.value

        await client.aclose()
        await db.close()
        await outer_tx.rollback()
    await engine.dispose()
    get_settings.cache_clear()
