"""Isolated LiteLLM model synchronization operator and drift detector (Phase H2).

Security boundary:
- Intended to run ONLY in the isolated `litellm_sync` operator / CLI boundary.
- FastAPI runtime must NEVER hold `LITELLM_ADMIN_KEY` or invoke sync directly.
- Preserves `max_retries: 0` (`num_retries: 0`) and `fallbacks: []` across all models.
- Never prints or persists admin credentials or resolved upstream API keys.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import os
import re
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.model_registry import (
    ModelActorKind,
    ModelAuditAction,
    ModelProviderType,
    ModelRegistry,
    ModelSyncStatus,
)
from app.services.model_registry import append_model_registry_audit
from app.services.ssrf_guard import SsrfValidationError, validate_model_endpoint_for_provider

logger = logging.getLogger(__name__)

_SECRET_PATTERN_RE = re.compile(
    r"(?:sk-[A-Za-z0-9._-]{6,}|vk-(?:campus|user)-[0-9a-f]{12}\.[A-Za-z0-9_-]+|Bearer\s+[A-Za-z0-9._~+/=-]+)",
    re.IGNORECASE,
)


def scrub_sync_error(raw: str, *, extra_secrets: list[str] | None = None) -> str:
    """Redact any accidental credential substrings before storing/logging error summaries."""
    cleaned = raw or ""
    for sec in extra_secrets or ():
        s = (sec or "").strip()
        if s and len(s) >= 4:
            cleaned = cleaned.replace(s, "[REDACTED]")
    cleaned = _SECRET_PATTERN_RE.sub("[REDACTED]", cleaned)
    return cleaned[:500]


@dataclass
class SyncCycleSummary:
    """Observable outcome of one idempotent reconciliation pass (zero secrets)."""

    checked: int = 0
    synced: int = 0
    disabled: int = 0
    unchanged: int = 0
    drifted: int = 0
    failed: int = 0
    gateway_key_updated: bool = False
    errors: list[str] = field(default_factory=list)


def _normalize_litellm_model_id(row: ModelRegistry) -> str:
    uid = row.upstream_model_id.strip()
    if row.provider_type == ModelProviderType.OLLAMA.value:
        if "/" in uid:
            return uid
        return f"ollama_chat/{uid}"
    if "/" in uid:
        prefix = uid.split("/", 1)[0].lower()
        if prefix in {"openai", "ollama", "ollama_chat", "azure", "anthropic", "hosted_vllm"}:
            return uid
    return f"openai/{uid}"


def _build_desired_api_base(row: ModelRegistry, validated_url: str) -> str:
    if row.provider_type in {ModelProviderType.MOCK_LLM.value, ModelProviderType.EXTERNAL_VLLM.value, ModelProviderType.DOCKER_VLLM.value}:
        base = validated_url.rstrip("/")
        return base if base.endswith("/v1") else f"{base}/v1"
    return validated_url.rstrip("/")


def _resolve_upstream_secret(
    row: ModelRegistry,
    *,
    env_map: dict[str, str],
) -> tuple[str | None, str | None]:
    """Resolve upstream credential strictly in memory via secret_ref without persistence."""
    if row.secret_ref:
        val = env_map.get(row.secret_ref, "").strip()
        if not val:
            return None, f"Environment secret_ref '{row.secret_ref}' is missing or empty."
        return val, None

    if row.provider_type == ModelProviderType.MOCK_LLM.value:
        return "mock-internal-key", None
    if row.provider_type in {
        ModelProviderType.EXTERNAL_VLLM.value,
        ModelProviderType.DOCKER_VLLM.value,
    }:
        return "EMPTY", None
    return None, None


def _matches_desired_deployment(
    row: ModelRegistry,
    entry: dict[str, Any],
    *,
    desired_litellm_model: str,
    desired_api_base: str,
) -> bool:
    model_name = str(entry.get("model_name") or "")
    lp = entry.get("litellm_params") or {}
    mi = entry.get("model_info") or {}
    if model_name != row.alias:
        return False
    if str(lp.get("model") or "") != desired_litellm_model:
        return False
    if str(lp.get("api_base") or "").rstrip("/") != desired_api_base.rstrip("/"):
        return False
    if int(lp.get("max_retries") if lp.get("max_retries") is not None else -1) != 0:
        return False
    if str(mi.get("vk_registry_id") or "") != str(row.id):
        return False
    if int(mi.get("vk_config_version") or 0) != int(row.config_version):
        return False
    return True


async def reconcile_model_registry_with_litellm(
    db: AsyncSession,
    *,
    settings: Settings,
    litellm_base_url: str,
    litellm_admin_key: str,
    env_map: dict[str, str] | None = None,
    gateway_key_alias: str = "vk-fastapi-gateway",
    client_override: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> SyncCycleSummary:
    """Reconcile PostgreSQL model_registry rows with LiteLLM admin endpoints idempotently."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    resolved_env = dict(os.environ) if env_map is None else env_map
    admin_key = (litellm_admin_key or "").strip()
    summary = SyncCycleSummary()

    if not admin_key:
        summary.errors.append("LITELLM_ADMIN_KEY is required by sync operator.")
        summary.failed = 1
        return summary

    rows = list(
        (
            await db.execute(
                select(ModelRegistry).order_by(ModelRegistry.alias.asc()).with_for_update()
            )
        )
        .scalars()
        .all()
    )
    summary.checked = len(rows)
    if not rows:
        await db.commit()
        return summary

    headers = {
        "Authorization": f"Bearer {admin_key}",
        "Content-Type": "application/json",
    }

    owns_client = client_override is None
    client = client_override or httpx.AsyncClient(
        base_url=litellm_base_url.rstrip("/"),
        timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0),
        transport=httpx.AsyncHTTPTransport(retries=0),
        trust_env=False,
    )

    extra_secrets_to_scrub: list[str] = [admin_key]
    for r in rows:
        if r.secret_ref and resolved_env.get(r.secret_ref):
            extra_secrets_to_scrub.append(resolved_env[r.secret_ref])

    try:
        try:
            info_resp = await client.get("/v1/model/info", headers=headers)
            if info_resp.status_code >= 400:
                raise RuntimeError(f"LiteLLM GET /v1/model/info failed with HTTP {info_resp.status_code}")
            info_json = info_resp.json()
            live_entries: list[dict[str, Any]] = list(info_json.get("data") or [])
        except Exception as exc:
            err_msg = scrub_sync_error(
                f"Unable to query LiteLLM model inventory ({type(exc).__name__}: {exc})",
                extra_secrets=extra_secrets_to_scrub,
            )
            for row in rows:
                if row.is_active:
                    row.sync_status = ModelSyncStatus.FAILED.value
                    row.last_sync_error = err_msg
                    row.last_synced_at = ts
                    summary.failed += 1
                    await append_model_registry_audit(
                        db,
                        model=row,
                        action=ModelAuditAction.SYNC_FAILED,
                        actor_kind=ModelActorKind.SYNC_OPERATOR,
                        actor_user_id=None,
                        diff_summary={"error": err_msg},
                    )
            await db.commit()
            summary.errors.append(err_msg)
            return summary

        live_by_registry_id: dict[str, list[dict[str, Any]]] = {}
        live_by_alias: dict[str, list[dict[str, Any]]] = {}
        for entry in live_entries:
            mi = entry.get("model_info") or {}
            reg_id = mi.get("vk_registry_id")
            if reg_id:
                live_by_registry_id.setdefault(str(reg_id), []).append(entry)
            m_name = str(entry.get("model_name") or "")
            if m_name:
                live_by_alias.setdefault(m_name, []).append(entry)

        for row in rows:
            matched_entries = live_by_registry_id.get(str(row.id), []) or [
                e for e in live_by_alias.get(row.alias, []) if (e.get("model_info") or {}).get("db_model") is True
            ]

            if not row.is_active:
                # Remove any stale DB-stored deployments in LiteLLM for deactivated models.
                removed_any = False
                for entry in matched_entries:
                    mi = entry.get("model_info") or {}
                    model_id = str(mi.get("id") or "").strip()
                    if model_id and mi.get("db_model") is True:
                        del_resp = await client.post(
                            "/model/delete",
                            headers=headers,
                            json={"id": model_id},
                        )
                        if del_resp.status_code >= 400 and del_resp.status_code != 404:
                            err_msg = scrub_sync_error(
                                f"LiteLLM /model/delete failed HTTP {del_resp.status_code}",
                                extra_secrets=extra_secrets_to_scrub,
                            )
                            row.sync_status = ModelSyncStatus.FAILED.value
                            row.last_sync_error = err_msg
                            row.last_synced_at = ts
                            summary.failed += 1
                            summary.errors.append(f"{row.alias}: {err_msg}")
                            await append_model_registry_audit(
                                db,
                                model=row,
                                action=ModelAuditAction.SYNC_FAILED,
                                actor_kind=ModelActorKind.SYNC_OPERATOR,
                                actor_user_id=None,
                                diff_summary={"error": err_msg},
                            )
                            break
                        removed_any = True
                else:
                    if row.sync_status != ModelSyncStatus.DISABLED.value or row.litellm_model_id is not None or removed_any:
                        row.sync_status = ModelSyncStatus.DISABLED.value
                        row.litellm_model_id = None
                        row.last_sync_error = None
                        row.last_synced_at = ts
                        summary.disabled += 1
                    else:
                        summary.unchanged += 1
                continue

            # Active model path: enforce SSRF check again prior to registering/syncing to LiteLLM.
            try:
                validated = validate_model_endpoint_for_provider(
                    provider_type=row.provider_type,
                    api_base=row.api_base,
                    settings=settings,
                )
            except SsrfValidationError as exc:
                err_msg = scrub_sync_error(str(exc), extra_secrets=extra_secrets_to_scrub)
                row.sync_status = ModelSyncStatus.FAILED.value
                row.last_sync_error = err_msg
                row.last_synced_at = ts
                summary.failed += 1
                summary.errors.append(f"{row.alias}: {err_msg}")
                await append_model_registry_audit(
                    db,
                    model=row,
                    action=ModelAuditAction.SYNC_FAILED,
                    actor_kind=ModelActorKind.SYNC_OPERATOR,
                    actor_user_id=None,
                    diff_summary={"error": err_msg},
                )
                continue

            desired_model = _normalize_litellm_model_id(row)
            desired_base = _build_desired_api_base(row, validated.normalized_url)

            exact_match = len(matched_entries) == 1 and _matches_desired_deployment(
                row,
                matched_entries[0],
                desired_litellm_model=desired_model,
                desired_api_base=desired_base,
            )
            if exact_match and row.sync_status == ModelSyncStatus.SYNCED.value and row.synced_config_version == row.config_version:
                summary.unchanged += 1
                continue

            # Detect drift if previously synced at same config_version yet live LiteLLM differs.
            if row.sync_status == ModelSyncStatus.SYNCED.value and row.synced_config_version == row.config_version and not exact_match:
                row.sync_status = ModelSyncStatus.DRIFTED.value
                summary.drifted += 1
                await append_model_registry_audit(
                    db,
                    model=row,
                    action=ModelAuditAction.DRIFT_DETECTED,
                    actor_kind=ModelActorKind.SYNC_OPERATOR,
                    actor_user_id=None,
                    diff_summary={
                        "reason": "live_litellm_mismatch",
                        "live_count": len(matched_entries),
                    },
                )

            upstream_secret, secret_err = _resolve_upstream_secret(row, env_map=resolved_env)
            if secret_err is not None:
                row.sync_status = ModelSyncStatus.FAILED.value
                row.last_sync_error = secret_err
                row.last_synced_at = ts
                summary.failed += 1
                summary.errors.append(f"{row.alias}: {secret_err}")
                await append_model_registry_audit(
                    db,
                    model=row,
                    action=ModelAuditAction.SYNC_FAILED,
                    actor_kind=ModelActorKind.SYNC_OPERATOR,
                    actor_user_id=None,
                    diff_summary={"error": secret_err},
                )
                continue

            # Remove stale DB deployments for clean replacement without duplicates.
            delete_failed = False
            for old_entry in matched_entries:
                old_mi = old_entry.get("model_info") or {}
                old_id = str(old_mi.get("id") or "").strip()
                if old_id and old_mi.get("db_model") is True:
                    del_resp = await client.post("/model/delete", headers=headers, json={"id": old_id})
                    if del_resp.status_code >= 400 and del_resp.status_code != 404:
                        err_msg = scrub_sync_error(
                            f"LiteLLM /model/delete failed HTTP {del_resp.status_code}",
                            extra_secrets=extra_secrets_to_scrub,
                        )
                        row.sync_status = ModelSyncStatus.FAILED.value
                        row.last_sync_error = err_msg
                        row.last_synced_at = ts
                        summary.failed += 1
                        summary.errors.append(f"{row.alias}: {err_msg}")
                        delete_failed = True
                        break
            if delete_failed:
                await append_model_registry_audit(
                    db,
                    model=row,
                    action=ModelAuditAction.SYNC_FAILED,
                    actor_kind=ModelActorKind.SYNC_OPERATOR,
                    actor_user_id=None,
                    diff_summary={"error": row.last_sync_error},
                )
                continue

            desired_litellm_id = f"vk-reg-{row.id}-v{row.config_version}"
            litellm_params: dict[str, Any] = {
                "model": desired_model,
                "api_base": desired_base,
                "max_retries": 0,
                "timeout": int(min(240, max(30, settings.litellm_read_timeout_seconds))),
            }
            if upstream_secret is not None:
                litellm_params["api_key"] = upstream_secret

            new_payload = {
                "model_name": row.alias,
                "litellm_params": litellm_params,
                "model_info": {
                    "id": desired_litellm_id,
                    "vk_registry_id": str(row.id),
                    "vk_config_version": int(row.config_version),
                    "vk_provider_type": row.provider_type,
                    "max_input_tokens": int(row.context_length),
                    "max_output_tokens": int(row.max_output_tokens),
                },
            }

            try:
                add_resp = await client.post("/model/new", headers=headers, json=new_payload)
                if add_resp.status_code >= 400:
                    err_text = scrub_sync_error(
                        f"LiteLLM /model/new failed HTTP {add_resp.status_code}: {add_resp.text[:250]}",
                        extra_secrets=extra_secrets_to_scrub,
                    )
                    row.sync_status = ModelSyncStatus.FAILED.value
                    row.last_sync_error = err_text
                    row.last_synced_at = ts
                    summary.failed += 1
                    summary.errors.append(f"{row.alias}: {err_text}")
                    await append_model_registry_audit(
                        db,
                        model=row,
                        action=ModelAuditAction.SYNC_FAILED,
                        actor_kind=ModelActorKind.SYNC_OPERATOR,
                        actor_user_id=None,
                        diff_summary={"error": err_text},
                    )
                    continue
                add_data = add_resp.json()
                returned_id = str(
                    (add_data.get("model_info") or {}).get("id")
                    or add_data.get("model_id")
                    or desired_litellm_id
                )
            except Exception as exc:
                err_text = scrub_sync_error(
                    f"LiteLLM /model/new exception ({type(exc).__name__})",
                    extra_secrets=extra_secrets_to_scrub,
                )
                row.sync_status = ModelSyncStatus.FAILED.value
                row.last_sync_error = err_text
                row.last_synced_at = ts
                summary.failed += 1
                summary.errors.append(f"{row.alias}: {err_text}")
                await append_model_registry_audit(
                    db,
                    model=row,
                    action=ModelAuditAction.SYNC_FAILED,
                    actor_kind=ModelActorKind.SYNC_OPERATOR,
                    actor_user_id=None,
                    diff_summary={"error": err_text},
                )
                continue

            row.sync_status = ModelSyncStatus.SYNCED.value
            row.synced_config_version = int(row.config_version)
            row.litellm_model_id = returned_id
            row.last_synced_at = ts
            row.last_sync_error = None
            summary.synced += 1
            await append_model_registry_audit(
                db,
                model=row,
                action=ModelAuditAction.SYNC_SUCCEEDED,
                actor_kind=ModelActorKind.SYNC_OPERATOR,
                actor_user_id=None,
                diff_summary={
                    "litellm_model_id": returned_id,
                    "synced_config_version": int(row.config_version),
                },
            )

        # Synchronize the non-admin gateway virtual key models allowlist cleanly without giving FastAPI admin access.
        synced_active = {
            r.alias
            for r in rows
            if r.is_active and r.sync_status == ModelSyncStatus.SYNCED.value
        }
        deactivated = {r.alias for r in rows if not r.is_active}
        baseline = set(settings.parsed_allowed_gateway_models)
        desired_gateway_models = sorted((baseline - deactivated) | synced_active)
        if desired_gateway_models and (summary.synced > 0 or summary.disabled > 0):
            try:
                upd_resp = await client.post(
                    "/key/update",
                    headers=headers,
                    json={
                        "key_alias": gateway_key_alias,
                        "models": desired_gateway_models,
                    },
                )
                if upd_resp.status_code < 400:
                    summary.gateway_key_updated = True
                else:
                    summary.errors.append(
                        f"LiteLLM /key/update skipped HTTP {upd_resp.status_code}"
                    )
            except Exception as exc:
                summary.errors.append(
                    scrub_sync_error(
                        f"LiteLLM /key/update error ({type(exc).__name__})",
                        extra_secrets=extra_secrets_to_scrub,
                    )
                )

        await db.commit()
    finally:
        if owns_client:
            await client.aclose()

    return summary
