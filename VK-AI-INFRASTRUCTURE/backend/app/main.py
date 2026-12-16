"""FastAPI application entrypoint and lifespan management."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import time
from fastapi import FastAPI, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.admin import router as admin_router
from app.api.admin_api_keys import router as admin_api_keys_router
from app.api.admin_models import router as admin_models_router
from app.api.admin_quotas import router as admin_quotas_router
from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.gateway_dev import router as gateway_dev_router
from app.api.health import router as health_router
from app.api.monitoring import router as monitoring_router
from app.api.openai_v1 import router as openai_v1_router
from app.api.portal import router as portal_router
from app.api.usage import router as usage_router
from app.api.user_api_keys import router as user_api_keys_router
from app.auth.dependencies import Step4APIError
from app.core.config import get_settings
from app.database.session import close_db, init_db
from app.redis.client import close_redis, init_redis
from app.services.llm_gateway import close_gateway_client, init_gateway_client
from app.services.metrics import (
    MetricsBackgroundWriter,
    collect_and_write_metrics_once,
    get_metrics_registry,
    record_http_request,
)
from app.services.quota_recovery import QuotaBackgroundWorkers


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
    # Force eager validation of proxy CIDRs and production security settings at boot.
    _ = settings.parsed_trusted_proxy_networks
    settings.validate_production_cookie_security()
    settings.validate_production_hmac_security()
    settings.validate_step6_quota_settings()
    settings.validate_step7_monitoring_settings()
    init_db(settings)
    init_redis(settings)
    init_gateway_client(settings)
    quota_workers = QuotaBackgroundWorkers()
    quota_workers.start()
    metrics_writer = MetricsBackgroundWriter()
    if settings.metrics_enabled:
        await collect_and_write_metrics_once(settings)
        metrics_writer.start(settings)
    try:
        yield
    finally:
        await metrics_writer.stop()
        await quota_workers.stop()
        await close_gateway_client()
        await close_redis()
        await close_db()


def create_app() -> FastAPI:
    """Create and configure the FastAPI application instance."""
    settings = get_settings()
    _ = settings.parsed_trusted_proxy_networks
    settings.validate_production_cookie_security()
    settings.validate_step6_quota_settings()
    settings.validate_step7_monitoring_settings()
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        lifespan=lifespan,
    )

    if settings.parsed_cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=settings.parsed_cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "X-CSRF-Token", "X-Request-ID"],
        )

    @application.middleware("http")
    async def _auth_no_store_headers(request: Request, call_next) -> Response:
        registry = get_metrics_registry()
        started = time.perf_counter()
        status_code = 500
        registry.http_requests_in_progress.inc()
        try:
            response = await call_next(request)
            status_code = response.status_code
        finally:
            registry.http_requests_in_progress.dec()
            route_obj = request.scope.get("route")
            route_tmpl = getattr(route_obj, "path", None)
            record_http_request(
                method=request.method,
                route_template=route_tmpl,
                status_code=status_code,
                duration_seconds=time.perf_counter() - started,
                registry=registry,
            )

        path = request.url.path
        if (
            path.startswith("/api/v1/auth")
            or path.startswith("/api/v1/admin/api-keys")
            or path.startswith("/api/v1/user/api-keys")
            or path.startswith("/api/v1/user/usage")
            or path.startswith("/api/v1/admin/quotas")
            or path.startswith("/api/v1/admin/models")
            or path.startswith("/api/v1/admin/usage")
            or path.startswith("/api/v1/admin/monitoring")
            or path.startswith("/v1/")
        ):
            if "no-store" not in response.headers.get("Cache-Control", "").lower():
                response.headers["Cache-Control"] = "no-store"
            response.headers["Pragma"] = "no-cache"
        return response

    @application.exception_handler(RequestValidationError)
    async def _validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if request.url.path.startswith("/v1/"):
            first_err = exc.errors()[0] if exc.errors() else {}
            loc = first_err.get("loc") or ()
            param = str(loc[-1]) if loc else None
            msg = str(first_err.get("msg") or "Invalid request parameters.")
            return JSONResponse(
                status_code=400,
                content={
                    "error": {
                        "message": msg if not param else f"{param}: {msg}",
                        "type": "invalid_request_error",
                        "param": param,
                        "code": "invalid_request",
                    }
                },
            )
        return await request_validation_exception_handler(request, exc)

    @application.exception_handler(Step4APIError)
    async def _step4_api_error_handler(request: Request, exc: Step4APIError) -> JSONResponse:
        if request.url.path.startswith("/v1/"):
            if exc.status_code == 401:
                oai_type = "authentication_error"
            elif exc.status_code == 403:
                oai_type = "permission_error"
            elif exc.status_code == 429:
                oai_type = "rate_limit_exceeded"
            elif exc.status_code >= 500:
                oai_type = "server_error"
            else:
                oai_type = "invalid_request_error"
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "error": {
                        "message": exc.message,
                        "type": oai_type,
                        "param": None,
                        "code": exc.error_type,
                    }
                },
                headers=exc.headers,
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "type": exc.error_type,
                    "message": exc.message,
                },
                "detail": exc.message,
            },
            headers=exc.headers,
        )

    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(portal_router)
    application.include_router(chat_router)
    application.include_router(openai_v1_router)
    application.include_router(admin_router)
    application.include_router(monitoring_router)
    application.include_router(admin_api_keys_router)
    application.include_router(admin_models_router)
    application.include_router(admin_quotas_router)
    application.include_router(user_api_keys_router)
    application.include_router(usage_router)
    if settings.enable_dev_gateway_route:
        application.include_router(gateway_dev_router)
    return application


app = create_app()
