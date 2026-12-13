"""FastAPI application entrypoint and lifespan management."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.gateway_dev import router as gateway_dev_router
from app.api.health import router as health_router
from app.core.config import get_settings
from app.database.session import close_db, init_db
from app.redis.client import close_redis, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client


def _configure_logging(log_level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Initialize and cleanly tear down async DB, Redis, and gateway HTTP clients."""
    settings = get_settings()
    _configure_logging(settings.log_level)
    init_db(settings)
    init_redis(settings)
    init_gateway_client(settings)
    try:
        yield
    finally:
        await close_gateway_client()
        await close_redis()
        await close_db()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings = get_settings()
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        lifespan=lifespan,
    )

    if settings.parsed_cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=settings.parsed_cors_origins,
            allow_credentials=False,
            allow_methods=["GET"],
            allow_headers=["Authorization", "Content-Type"],
        )

    application.include_router(health_router)
    if settings.enable_dev_gateway_route:
        application.include_router(gateway_dev_router)
    return application


app = create_app()
