"""Step 7.4 FastAPI Prometheus instrumentation and atomic textfile metrics writer.

Implements Alternative B from VK_STEP7_MONITORING_IMPLEMENTATION_PLAN.md and
monitoring/metrics_bridge/ATOMIC_METRICS_CONTRACT.md:
- Strict low-cardinality Prometheus labels (never user_id, email, ip, key_id, raw path, or secrets).
- Isolated CollectorRegistry exported to Prometheus text exposition format.
- Atomic temp-file + fsync + chmod 0644 + os.replace writer to /var/lib/vk-metrics/metrics.prom.
- Periodic background collection with graceful degradation and bounded probe timeouts.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import time
from typing import Awaitable, Callable
import uuid
import weakref

import httpx
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.database.session import check_postgres_health, get_db_session
from app.models.quotas import (
    InferenceRequest,
    InferenceRequestState,
    QuotaOutboxEvent,
    QuotaOutboxStatus,
)
from app.redis.client import check_redis_health

logger = logging.getLogger(__name__)

_MAX_METRICS_FILE_BYTES = 5 * 1024 * 1024  # Matches monitoring/metrics_bridge/server.py
_DEFAULT_ALLOWED_HTTP_METHODS = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
)
_KNOWN_AUTH_TYPES = frozenset(
    {
        "login",
        "refresh",
        "logout",
        "logout_all",
        "password_change",
        "api_key",
        "jwt",
        "grafana_proxy",
    }
)
_KNOWN_AUTH_OUTCOMES = frozenset(
    {"success", "failure", "throttled", "blocked", "unavailable"}
)


def normalize_http_method(method: str | None) -> str:
    """Bound HTTP method label values to standard methods or OTHER."""
    clean = (method or "").strip().upper()
    return clean if clean in _DEFAULT_ALLOWED_HTTP_METHODS else "OTHER"


def normalize_status_class(status_code: int) -> str:
    """Map HTTP status code into bounded status_class label."""
    if 200 <= status_code < 300:
        return "2xx"
    if 300 <= status_code < 400:
        return "3xx"
    if 400 <= status_code < 500:
        return "4xx"
    if 500 <= status_code < 600:
        return "5xx"
    return "other"


def normalize_route_template(route_path: str | None) -> str:
    """Normalize FastAPI matched route templates; never expose raw unmatched URLs."""
    if not route_path:
        return "__unmatched__"
    clean = route_path.strip()
    if not clean or len(clean) > 120 or "?" in clean:
        return "__unmatched__"
    return clean


def normalize_model_label(model: str | None, allowed_models: set[str] | frozenset[str] | None) -> str:
    """Keep model label bounded to deployment allowlist or fixed sentinel values."""
    clean = (model or "").strip()
    if not clean:
        return "unknown"
    if allowed_models is not None and clean in allowed_models:
        return clean
    return "unlisted"


def normalize_auth_method_label(auth_method: str | None) -> str:
    """Bound gateway auth_method label values."""
    clean = (auth_method or "").strip().lower()
    if clean in {"jwt", "api_key_tier1", "api_key_tier2"}:
        return clean
    return "unknown"


@dataclass(frozen=True, slots=True)
class MetricsRuntimeSnapshot:
    """Point-in-time dependency and PostgreSQL durable state snapshot."""

    postgres_up: bool
    redis_up: bool
    litellm_up: bool
    outbox_pending: int = 0
    outbox_dead_letter: int = 0
    outbox_oldest_pending_age_seconds: float = 0.0
    inference_unknown: int = 0
    inference_in_flight: int = 0
    inference_stale: int = 0
    collected_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(slots=True)
class MetricsWriterState:
    """In-memory telemetry tracking atomic metrics writer health."""

    last_success_at: datetime | None = None
    last_attempt_at: datetime | None = None
    last_duration_seconds: float | None = None
    last_error: str | None = None
    failure_count: int = 0


class MetricsWriteError(RuntimeError):
    """Raised when Prometheus payload validation or atomic file replacement fails."""


class VkMetricsRegistry:
    """Isolated, low-cardinality Prometheus metric definitions for VK Campus AI."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry(auto_describe=True)

        self.http_requests_total = Counter(
            "vk_http_requests_total",
            "Total FastAPI HTTP requests processed, labeled by method, matched route template, and status class.",
            labelnames=("method", "route_template", "status_class"),
            registry=self.registry,
        )
        self.http_request_duration_seconds = Histogram(
            "vk_http_request_duration_seconds",
            "FastAPI HTTP request latency in seconds by method and matched route template.",
            labelnames=("method", "route_template"),
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
            registry=self.registry,
        )
        self.http_requests_in_progress = Gauge(
            "vk_http_requests_in_progress",
            "Current number of in-flight FastAPI HTTP requests.",
            registry=self.registry,
        )

        self.auth_events_total = Counter(
            "vk_auth_events_total",
            "Total authentication and authorization outcomes by mechanism and outcome.",
            labelnames=("auth_type", "outcome"),
            registry=self.registry,
        )

        self.gateway_requests_total = Counter(
            "vk_gateway_requests_total",
            "Total FastAPI AI gateway chat inference requests by auth method, model, and HTTP status class.",
            labelnames=("auth_method", "model", "status_class"),
            registry=self.registry,
        )
        self.gateway_request_duration_seconds = Histogram(
            "vk_gateway_request_duration_seconds",
            "End-to-end FastAPI AI gateway inference duration in seconds by auth method and model.",
            labelnames=("auth_method", "model"),
            buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0),
            registry=self.registry,
        )
        self.gateway_upstream_errors_total = Counter(
            "vk_gateway_upstream_errors_total",
            "Total LiteLLM/upstream gateway failures by backend and bounded error category.",
            labelnames=("backend", "error_type"),
            registry=self.registry,
        )
        self.gateway_tokens_total = Counter(
            "vk_gateway_tokens_total",
            "Total billed inference tokens recorded by FastAPI gateway by auth method, model, and token type.",
            labelnames=("auth_method", "model", "token_type"),
            registry=self.registry,
        )

        self.quota_decisions_total = Counter(
            "vk_quota_decisions_total",
            "Total Step 6 atomic Redis quota reservation outcomes by auth method and decision outcome.",
            labelnames=("auth_method", "outcome"),
            registry=self.registry,
        )
        self.quota_settlements_total = Counter(
            "vk_quota_settlements_total",
            "Total Step 6 quota settlement and recovery transitions by settlement type and outcome.",
            labelnames=("settlement_type", "outcome"),
            registry=self.registry,
        )
        self.quota_reconciliations_total = Counter(
            "vk_quota_reconciliations_total",
            "Total Step 6 Redis-from-PostgreSQL quota reconciliation runs by result.",
            labelnames=("result",),
            registry=self.registry,
        )

        self.quota_outbox_pending = Gauge(
            "vk_quota_outbox_pending",
            "Current number of pending Step 6 quota outbox events.",
            registry=self.registry,
        )
        self.quota_outbox_dead_letter = Gauge(
            "vk_quota_outbox_dead_letter",
            "Current number of dead-letter Step 6 quota outbox events.",
            registry=self.registry,
        )
        self.quota_outbox_oldest_pending_age_seconds = Gauge(
            "vk_quota_outbox_oldest_pending_age_seconds",
            "Age in seconds of the oldest pending Step 6 quota outbox event (0 if none).",
            registry=self.registry,
        )
        self.inference_requests_unknown = Gauge(
            "vk_inference_requests_unknown",
            "Current count of Step 6 inference requests stuck in ambiguous UNKNOWN state.",
            registry=self.registry,
        )
        self.inference_requests_in_flight = Gauge(
            "vk_inference_requests_in_flight",
            "Current count of Step 6 inference requests in CREATED, RESERVED, or INFERENCE_RUNNING state.",
            registry=self.registry,
        )
        self.inference_requests_stale = Gauge(
            "vk_inference_requests_stale",
            "Current count of Step 6 RESERVED/INFERENCE_RUNNING requests with expired lease_expires_at.",
            registry=self.registry,
        )

        self.dependency_up = Gauge(
            "vk_dependency_up",
            "FastAPI dependency reachability (1 = healthy/up, 0 = down) by dependency name.",
            labelnames=("dependency",),
            registry=self.registry,
        )

        self.quota_worker_last_iteration_timestamp_seconds = Gauge(
            "vk_quota_worker_last_iteration_timestamp_seconds",
            "Unix timestamp of the latest completed QuotaBackgroundWorkers loop iteration.",
            registry=self.registry,
        )
        self.quota_worker_iteration_failures_total = Counter(
            "vk_quota_worker_iteration_failures_total",
            "Total failed QuotaBackgroundWorkers loop iterations.",
            registry=self.registry,
        )

        self.metrics_writer_failures_total = Counter(
            "vk_metrics_writer_failures_total",
            "Total failed FastAPI metrics snapshot collection or atomic write attempts.",
            registry=self.registry,
        )
        self.metrics_writer_last_success_timestamp_seconds = Gauge(
            "vk_metrics_writer_last_success_timestamp_seconds",
            "Unix timestamp of the last successful atomic metrics.prom write.",
            registry=self.registry,
        )
        self.metrics_writer_last_duration_seconds = Gauge(
            "vk_metrics_writer_last_duration_seconds",
            "Duration in seconds of the last atomic metrics collection and write cycle.",
            registry=self.registry,
        )
        self.metrics_writer_up = Gauge(
            "vk_metrics_writer_up",
            "Whether FastAPI atomic textfile metrics writer is healthy (1 = healthy, 0 = failing).",
            registry=self.registry,
        )

        self._seed_initial_series()

    def _seed_initial_series(self) -> None:
        """Pre-initialize essential zero/default series so metrics.prom is valid immediately at boot."""
        self.http_requests_in_progress.set(0)
        self.quota_outbox_pending.set(0)
        self.quota_outbox_dead_letter.set(0)
        self.quota_outbox_oldest_pending_age_seconds.set(0)
        self.inference_requests_unknown.set(0)
        self.inference_requests_in_flight.set(0)
        self.inference_requests_stale.set(0)
        self.metrics_writer_up.set(1)
        self.metrics_writer_last_duration_seconds.set(0)
        self.metrics_writer_last_success_timestamp_seconds.set(0)
        self.quota_worker_last_iteration_timestamp_seconds.set(0)
        for dep in ("postgres", "redis", "litellm"):
            self.dependency_up.labels(dependency=dep).set(0)

    def apply_snapshot(self, snapshot: MetricsRuntimeSnapshot) -> None:
        """Update point-in-time dependency and Step 6 ledger gauges from a snapshot."""
        self.dependency_up.labels(dependency="postgres").set(1 if snapshot.postgres_up else 0)
        self.dependency_up.labels(dependency="redis").set(1 if snapshot.redis_up else 0)
        self.dependency_up.labels(dependency="litellm").set(1 if snapshot.litellm_up else 0)

        self.quota_outbox_pending.set(max(0, int(snapshot.outbox_pending)))
        self.quota_outbox_dead_letter.set(max(0, int(snapshot.outbox_dead_letter)))
        self.quota_outbox_oldest_pending_age_seconds.set(
            max(0.0, float(snapshot.outbox_oldest_pending_age_seconds))
        )
        self.inference_requests_unknown.set(max(0, int(snapshot.inference_unknown)))
        self.inference_requests_in_flight.set(max(0, int(snapshot.inference_in_flight)))
        self.inference_requests_stale.set(max(0, int(snapshot.inference_stale)))

    def render_prometheus_text(self) -> str:
        """Serialize registry to valid Prometheus text exposition format ending with newline."""
        rendered = generate_latest(self.registry).decode("utf-8")
        if not rendered.endswith("\n"):
            rendered += "\n"
        return rendered


_metrics_registry = VkMetricsRegistry()
_writer_state = MetricsWriterState()
_write_locks: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)


def get_metrics_registry() -> VkMetricsRegistry:
    """Return the process-wide FastAPI metrics registry singleton."""
    return _metrics_registry


def get_metrics_writer_state() -> MetricsWriterState:
    """Return a copy/reference to current writer telemetry state."""
    return _writer_state


def _get_write_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _write_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _write_locks[loop] = lock
    return lock


def reset_metrics_state_for_tests() -> None:
    """Reset module-level registry and writer telemetry cleanly inside unit tests."""
    global _metrics_registry, _writer_state
    _metrics_registry = VkMetricsRegistry()
    _writer_state = MetricsWriterState()
    _write_locks.clear()


# ---------------------------------------------------------------------------
# Low-cardinality metric recording helpers
# ---------------------------------------------------------------------------


def record_http_request(
    *,
    method: str | None,
    route_template: str | None,
    status_code: int,
    duration_seconds: float,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    m = normalize_http_method(method)
    route = normalize_route_template(route_template)
    s_class = normalize_status_class(status_code)
    reg.http_requests_total.labels(
        method=m,
        route_template=route,
        status_class=s_class,
    ).inc()
    reg.http_request_duration_seconds.labels(method=m, route_template=route).observe(
        max(0.0, float(duration_seconds))
    )


def route_path_value(route_path: str | None) -> str | None:
    return route_path


def record_auth_event(
    *,
    auth_type: str,
    outcome: str,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    a_type = auth_type.strip().lower()
    if a_type not in _KNOWN_AUTH_TYPES:
        a_type = "other"
    a_outcome = outcome.strip().lower()
    if a_outcome not in _KNOWN_AUTH_OUTCOMES:
        a_outcome = "other"
    reg.auth_events_total.labels(auth_type=a_type, outcome=a_outcome).inc()


def record_gateway_request(
    *,
    auth_method: str | None,
    model: str | None,
    status_code: int,
    duration_seconds: float,
    allowed_models: set[str] | frozenset[str] | None = None,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    a_method = normalize_auth_method_label(auth_method)
    model_lbl = normalize_model_label(model, allowed_models)
    s_class = normalize_status_class(status_code)
    reg.gateway_requests_total.labels(
        auth_method=a_method,
        model=model_lbl,
        status_class=s_class,
    ).inc()
    reg.gateway_request_duration_seconds.labels(
        auth_method=a_method,
        model=model_lbl,
    ).observe(max(0.0, float(duration_seconds)))


def record_gateway_upstream_error(
    *,
    backend: str,
    error_type: str,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    clean_backend = backend.strip().lower()[:32] or "litellm"
    if clean_backend not in {"litellm", "mock_llm", "ollama", "gateway"}:
        clean_backend = "gateway"
    clean_err = error_type.strip().lower()[:48] or "unknown_error"
    reg.gateway_upstream_errors_total.labels(
        backend=clean_backend,
        error_type=clean_err,
    ).inc()


def record_billed_tokens(
    *,
    auth_method: str | None,
    model: str | None,
    input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int = 0,
    total_tokens: int | None = None,
    allowed_models: set[str] | frozenset[str] | None = None,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    a_method = normalize_auth_method_label(auth_method)
    model_lbl = normalize_model_label(model, allowed_models)
    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    reason_tok = max(0, int(reasoning_tokens))
    tot_tok = max(0, int(total_tokens)) if total_tokens is not None else (in_tok + out_tok)
    for tok_type, amount in (
        ("input", in_tok),
        ("output", out_tok),
        ("reasoning", reason_tok),
        ("total", tot_tok),
    ):
        if amount > 0:
            reg.gateway_tokens_total.labels(
                auth_method=a_method,
                model=model_lbl,
                token_type=tok_type,
            ).inc(amount)


def record_quota_decision(
    *,
    auth_method: str | None,
    outcome: str,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    a_method = normalize_auth_method_label(auth_method)
    clean_outcome = outcome.strip().lower()[:48] or "error"
    reg.quota_decisions_total.labels(auth_method=a_method, outcome=clean_outcome).inc()


def record_quota_settlement(
    *,
    settlement_type: str,
    outcome: str,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    s_type = settlement_type.strip().lower()[:48] or "unknown"
    s_outcome = outcome.strip().lower()[:32] or "error"
    reg.quota_settlements_total.labels(settlement_type=s_type, outcome=s_outcome).inc()


def record_quota_reconciliation(
    *,
    result: str,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    clean_res = result.strip().lower()[:48] or "error"
    reg.quota_reconciliations_total.labels(result=clean_res).inc()


def record_quota_worker_iteration(
    *,
    succeeded: bool,
    when: datetime | None = None,
    registry: VkMetricsRegistry | None = None,
) -> None:
    reg = registry or _metrics_registry
    if succeeded:
        ts = (when or datetime.now(timezone.utc)).timestamp()
        reg.quota_worker_last_iteration_timestamp_seconds.set(ts)
    else:
        reg.quota_worker_iteration_failures_total.inc()


# ---------------------------------------------------------------------------
# Runtime snapshot collection (dependencies + PostgreSQL durable queues)
# ---------------------------------------------------------------------------


async def _probe_litellm_liveliness(settings: Settings, timeout_seconds: float) -> bool:
    url = f"{settings.litellm_base_url.rstrip('/')}/health/liveliness"
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.get(url)
        return resp.status_code == 200
    except Exception:
        return False


async def _collect_db_quota_gauges(
    db: AsyncSession,
    *,
    now: datetime,
) -> dict[str, int | float]:
    outbox_pending = int(
        (
            await db.execute(
                select(func.count(QuotaOutboxEvent.id)).where(
                    QuotaOutboxEvent.status == QuotaOutboxStatus.PENDING.value
                )
            )
        ).scalar_one()
        or 0
    )
    outbox_dead_letter = int(
        (
            await db.execute(
                select(func.count(QuotaOutboxEvent.id)).where(
                    QuotaOutboxEvent.status == QuotaOutboxStatus.DEAD_LETTER.value
                )
            )
        ).scalar_one()
        or 0
    )
    oldest_pending_created_at = (
        await db.execute(
            select(func.min(QuotaOutboxEvent.created_at)).where(
                QuotaOutboxEvent.status == QuotaOutboxStatus.PENDING.value
            )
        )
    ).scalar_one_or_none()
    oldest_age = 0.0
    if oldest_pending_created_at is not None:
        oldest_dt = oldest_pending_created_at.astimezone(timezone.utc)
        oldest_age = max(0.0, (now - oldest_dt).total_seconds())

    inference_unknown = int(
        (
            await db.execute(
                select(func.count(InferenceRequest.id)).where(
                    InferenceRequest.status == InferenceRequestState.UNKNOWN.value
                )
            )
        ).scalar_one()
        or 0
    )
    inference_in_flight = int(
        (
            await db.execute(
                select(func.count(InferenceRequest.id)).where(
                    InferenceRequest.status.in_(
                        [
                            InferenceRequestState.CREATED.value,
                            InferenceRequestState.RESERVED.value,
                            InferenceRequestState.INFERENCE_RUNNING.value,
                        ]
                    )
                )
            )
        ).scalar_one()
        or 0
    )
    inference_stale = int(
        (
            await db.execute(
                select(func.count(InferenceRequest.id)).where(
                    InferenceRequest.status.in_(
                        [
                            InferenceRequestState.RESERVED.value,
                            InferenceRequestState.INFERENCE_RUNNING.value,
                        ]
                    ),
                    InferenceRequest.lease_expires_at.is_not(None),
                    InferenceRequest.lease_expires_at < now,
                )
            )
        ).scalar_one()
        or 0
    )
    return {
        "outbox_pending": outbox_pending,
        "outbox_dead_letter": outbox_dead_letter,
        "outbox_oldest_pending_age_seconds": round(oldest_age, 3),
        "inference_unknown": inference_unknown,
        "inference_in_flight": inference_in_flight,
        "inference_stale": inference_stale,
    }


async def collect_runtime_metrics_snapshot(
    settings: Settings,
    *,
    db: AsyncSession | None = None,
    now: datetime | None = None,
) -> MetricsRuntimeSnapshot:
    """Collect dependency health and Step 6 ledger/outbox queue gauges safely."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    timeout = min(2.0, max(0.5, float(settings.health_check_timeout_seconds)))

    pg_up, redis_up, litellm_up = await asyncio.gather(
        check_postgres_health(timeout),
        check_redis_health(timeout),
        _probe_litellm_liveliness(settings, timeout),
    )

    counts: dict[str, int | float] = {
        "outbox_pending": 0,
        "outbox_dead_letter": 0,
        "outbox_oldest_pending_age_seconds": 0.0,
        "inference_unknown": 0,
        "inference_in_flight": 0,
        "inference_stale": 0,
    }

    if db is not None:
        try:
            # Verify passed test/override session works even if global _engine isn't used in unit tests
            if not pg_up:
                pg_up = (await db.execute(text("SELECT 1"))).scalar_one() == 1
            counts = await _collect_db_quota_gauges(db, now=ts)
        except SQLAlchemyError as exc:
            pg_up = False
            logger.warning("Metrics DB gauge query degraded (%s).", type(exc).__name__)
    elif pg_up:
        try:
            db_gen = get_db_session()
            session = await anext(db_gen)
            try:
                counts = await _collect_db_quota_gauges(session, now=ts)
            finally:
                await db_gen.aclose()
        except Exception as exc:
            logger.warning("Metrics snapshot session collection skipped (%s).", type(exc).__name__)

    return MetricsRuntimeSnapshot(
        postgres_up=pg_up,
        redis_up=redis_up,
        litellm_up=litellm_up,
        outbox_pending=int(counts["outbox_pending"]),
        outbox_dead_letter=int(counts["outbox_dead_letter"]),
        outbox_oldest_pending_age_seconds=float(counts["outbox_oldest_pending_age_seconds"]),
        inference_unknown=int(counts["inference_unknown"]),
        inference_in_flight=int(counts["inference_in_flight"]),
        inference_stale=int(counts["inference_stale"]),
        collected_at=ts,
    )


# ---------------------------------------------------------------------------
# Atomic textfile writer (matches ATOMIC_METRICS_CONTRACT.md)
# ---------------------------------------------------------------------------


def validate_prometheus_text_payload(payload: str) -> bytes:
    """Validate text exposition payload before atomic temp-file replacement."""
    if not payload or not payload.strip():
        raise MetricsWriteError("Refusing to write empty Prometheus metrics payload.")
    if not payload.endswith("\n"):
        raise MetricsWriteError("Prometheus metrics payload must end with a newline.")
    encoded = payload.encode("utf-8")
    if len(encoded) > _MAX_METRICS_FILE_BYTES:
        raise MetricsWriteError(
            f"Metrics payload exceeds {_MAX_METRICS_FILE_BYTES} bytes ({len(encoded)})."
        )
    has_sample = False
    for raw_line in payload.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        has_sample = True
        break
    if not has_sample:
        raise MetricsWriteError("Prometheus metrics payload contains zero metric samples.")
    return encoded


class MetricsAtomicWriter:
    """Atomically write validated Prometheus text exposition payloads to metrics.prom."""

    def __init__(self, target_path: str | Path) -> None:
        self.target_path = Path(target_path)

    def write_text(self, payload: str) -> int:
        """Write payload via same-directory temp file, fsync, chmod 0644, and os.replace."""
        data = validate_prometheus_text_payload(payload)
        parent = self.target_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        tmp_name = f".{self.target_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        tmp_path = parent / tmp_name

        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            try:
                view = memoryview(data)
                written = 0
                while written < len(data):
                    written += os.write(fd, view[written:])
                os.fsync(fd)
            finally:
                os.close(fd)

            with suppress(OSError):
                os.chmod(tmp_path, 0o644)

            os.replace(tmp_path, self.target_path)
            return len(data)
        except Exception as exc:
            raise MetricsWriteError(
                f"Atomic metrics write failed ({type(exc).__name__}): {exc}"
            ) from exc
        finally:
            if tmp_path.exists():
                with suppress(OSError):
                    tmp_path.unlink()

    async def collect_and_write_once(
        self,
        settings: Settings,
        *,
        registry: VkMetricsRegistry | None = None,
        state: MetricsWriterState | None = None,
        collector: Callable[[Settings], Awaitable[MetricsRuntimeSnapshot]] | None = None,
    ) -> bool:
        """Collect runtime snapshot, render textfile, and atomically replace target_path.

        Fail-closed guarantee: if snapshot collection or payload validation raises, the
        previously valid metrics.prom file is NEVER overwritten.
        """
        reg = registry or _metrics_registry
        writer_state = state or _writer_state
        collect_fn = collector or collect_runtime_metrics_snapshot
        started = time.perf_counter()
        attempt_ts = datetime.now(timezone.utc)
        writer_state.last_attempt_at = attempt_ts

        try:
            snapshot = await collect_fn(settings)
            reg.apply_snapshot(snapshot)
            elapsed = max(0.0, time.perf_counter() - started)
            reg.metrics_writer_last_duration_seconds.set(elapsed)
            reg.metrics_writer_last_success_timestamp_seconds.set(attempt_ts.timestamp())
            reg.metrics_writer_up.set(1)

            payload = reg.render_prometheus_text()
            self.write_text(payload)

            writer_state.last_success_at = attempt_ts
            writer_state.last_duration_seconds = elapsed
            writer_state.last_error = None
            return True
        except Exception as exc:
            elapsed = max(0.0, time.perf_counter() - started)
            writer_state.last_duration_seconds = elapsed
            writer_state.failure_count += 1
            writer_state.last_error = type(exc).__name__
            reg.metrics_writer_failures_total.inc()
            reg.metrics_writer_up.set(0)
            logger.warning("Atomic metrics collection/write failed (%s).", type(exc).__name__)
            return False


async def collect_and_write_metrics_once(
    settings: Settings | None = None,
    *,
    db: AsyncSession | None = None,
    registry: VkMetricsRegistry | None = None,
    state: MetricsWriterState | None = None,
) -> bool:
    """Serialized helper to run one atomic metrics collection + file replacement."""
    cfg = settings or get_settings()
    if not cfg.metrics_enabled:
        return False

    async def _collector(s: Settings) -> MetricsRuntimeSnapshot:
        return await collect_runtime_metrics_snapshot(s, db=db)

    writer = MetricsAtomicWriter(cfg.metrics_file_path)
    async with _get_write_lock():
        return await writer.collect_and_write_once(
            cfg,
            registry=registry,
            state=state,
            collector=_collector,
        )


def compute_metrics_writer_interval_seconds(settings: Settings) -> float:
    """Refresh interval well inside metrics_freshness_seconds (e.g., max 2s, min 5s, default ~10s)."""
    freshness = max(5, int(settings.metrics_freshness_seconds))
    return float(max(2, min(15, freshness // 3)))


class MetricsBackgroundWriter:
    """Periodic non-blocking FastAPI background writer for Alternative B metrics.prom."""

    def __init__(self) -> None:
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self, settings: Settings | None = None) -> None:
        cfg = settings or get_settings()
        if not cfg.metrics_enabled:
            logger.info("FastAPI metrics writer disabled via METRICS_ENABLED=false.")
            return
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="vk_metrics_writer")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run_loop(self) -> None:
        settings = get_settings()
        interval = compute_metrics_writer_interval_seconds(settings)
        while not self._stop_event.is_set():
            try:
                await collect_and_write_metrics_once(settings)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Metrics writer loop error (%s).", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
