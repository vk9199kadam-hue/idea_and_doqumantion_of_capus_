"""Isolated LiteLLM synchronization operator entrypoint (never holds Redis/JWT/API-key secrets)."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import suppress
import ipaddress
import logging
import signal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.database.session import close_db, get_db_session, init_db
from app.services.litellm_sync import reconcile_model_registry_with_litellm

logger = logging.getLogger("vk.litellm_sync")


class SyncOperatorSettings(BaseSettings):
    """Minimal environment settings for the isolated LiteLLM synchronization operator.

    Deliberately excludes REDIS_URL, REDIS_PASSWORD, JWT_SECRET_KEY, CSRF_SECRET_KEY,
    API_KEY_HMAC_SECRET, and LITELLM_GATEWAY_KEY so the operator obeys least privilege.
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: SecretStr = Field(..., alias="DATABASE_URL")
    litellm_base_url: str = Field(default="http://litellm:4000", alias="LITELLM_BASE_URL")
    litellm_admin_key: SecretStr = Field(default=SecretStr(""), alias="LITELLM_ADMIN_KEY")
    allowed_gateway_models: str = Field(
        default="vk-campus-default,vk-campus-code,vk-campus-reasoning",
        alias="ALLOWED_GATEWAY_MODELS",
    )
    external_vllm_allowed_cidrs: str = Field(default="", alias="EXTERNAL_VLLM_ALLOWED_CIDRS")
    external_vllm_allowed_ports: str = Field(default="443,8000,8443", alias="EXTERNAL_VLLM_ALLOWED_PORTS")
    external_vllm_allow_http: bool = Field(default=False, alias="EXTERNAL_VLLM_ALLOW_HTTP")
    litellm_sync_interval_seconds: int = Field(default=15, alias="LITELLM_SYNC_INTERVAL_SECONDS")
    litellm_read_timeout_seconds: float = Field(default=120.0, alias="LITELLM_READ_TIMEOUT_SECONDS")
    health_check_timeout_seconds: float = Field(default=2.0, alias="HEALTH_CHECK_TIMEOUT_SECONDS")
    db_pool_size: int = Field(default=3, alias="DB_POOL_SIZE")
    db_max_overflow: int = Field(default=2, alias="DB_MAX_OVERFLOW")
    db_pool_pre_ping: bool = Field(default=True, alias="DB_POOL_PRE_PING")
    db_pool_recycle: int = Field(default=1800, alias="DB_POOL_RECYCLE")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @property
    def parsed_allowed_gateway_models(self) -> tuple[str, ...]:
        seen: set[str] = set()
        items: list[str] = []
        for raw in self.allowed_gateway_models.split(","):
            val = raw.strip()
            if val and val not in seen:
                seen.add(val)
                items.append(val)
        return tuple(items)

    @property
    def parsed_external_vllm_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in self.external_vllm_allowed_cidrs.split(","):
            val = raw.strip()
            if val:
                nets.append(ipaddress.ip_network(val, strict=False))
        return tuple(nets)

    @property
    def parsed_external_vllm_ports(self) -> tuple[int, ...]:
        ports: list[int] = []
        for raw in self.external_vllm_allowed_ports.split(","):
            val = raw.strip()
            if val:
                ports.append(int(val))
        return tuple(ports)


def get_sync_settings() -> SyncOperatorSettings:
    """Load strictly minimal sync-operator settings from process environment."""
    return SyncOperatorSettings()


async def run_once(settings: SyncOperatorSettings | None = None) -> int:
    cfg = settings or get_sync_settings()
    admin_key = cfg.litellm_admin_key.get_secret_value().strip()
    if not admin_key:
        logger.error("LITELLM_ADMIN_KEY must be provided inside the isolated sync operator.")
        return 1

    db_gen = get_db_session()
    db = await anext(db_gen)
    try:
        summary = await reconcile_model_registry_with_litellm(
            db,
            settings=cfg,  # type: ignore[arg-type]
            litellm_base_url=cfg.litellm_base_url,
            litellm_admin_key=admin_key,
        )
        logger.info(
            "LiteLLM sync cycle checked=%s synced=%s disabled=%s unchanged=%s drifted=%s failed=%s key_updated=%s",
            summary.checked,
            summary.synced,
            summary.disabled,
            summary.unchanged,
            summary.drifted,
            summary.failed,
            summary.gateway_key_updated,
        )
        return 1 if summary.failed > 0 and summary.errors else 0
    finally:
        await db_gen.aclose()


async def run_loop(settings: SyncOperatorSettings | None = None) -> None:
    cfg = settings or get_sync_settings()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    init_db(cfg)  # type: ignore[arg-type]
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    interval = max(2, int(cfg.litellm_sync_interval_seconds))
    try:
        while not stop_event.is_set():
            try:
                await run_once(cfg)
            except Exception as exc:
                logger.warning("Sync loop cycle encountered %s", type(exc).__name__)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=float(interval))
    finally:
        await close_db()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="VK Campus AI isolated LiteLLM model sync operator")
    parser.add_argument("--once", action="store_true", help="Run a single reconciliation pass and exit")
    args = parser.parse_args(argv)

    cfg = get_sync_settings()
    if args.once:
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        )

        async def _single() -> int:
            init_db(cfg)  # type: ignore[arg-type]
            try:
                return await run_once(cfg)
            finally:
                await close_db()

        return asyncio.run(_single())

    asyncio.run(run_loop(cfg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
