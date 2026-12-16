"""Step 7.4 unit and contract tests for MetricsAtomicWriter and Alternative B guarantees."""

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest
from prometheus_client.parser import text_string_to_metric_families

from app.core.config import Settings
from app.main import app
from app.services.metrics import (
    MetricsAtomicWriter,
    MetricsRuntimeSnapshot,
    MetricsWriteError,
    MetricsWriterState,
    VkMetricsRegistry,
    collect_and_write_metrics_once,
    compute_metrics_writer_interval_seconds,
    reset_metrics_state_for_tests,
    validate_prometheus_text_payload,
)


@pytest.fixture(autouse=True)
def _clean_metrics_state():
    reset_metrics_state_for_tests()
    yield
    reset_metrics_state_for_tests()


def test_validate_prometheus_payload_rejects_broken_inputs() -> None:
    with pytest.raises(MetricsWriteError, match="empty"):
        validate_prometheus_text_payload("")
    with pytest.raises(MetricsWriteError, match="newline"):
        validate_prometheus_text_payload("vk_up 1")
    with pytest.raises(MetricsWriteError, match="zero metric samples"):
        validate_prometheus_text_payload("# HELP vk_up demo\n# TYPE vk_up gauge\n")
    oversized = "vk_test_metric 1\n" * 400_000  # > 5 MiB
    with pytest.raises(MetricsWriteError, match="exceeds"):
        validate_prometheus_text_payload(oversized)


def test_atomic_writer_writes_valid_file_without_leftover_temps(tmp_path: Path) -> None:
    target = tmp_path / "metrics.prom"
    writer = MetricsAtomicWriter(target)

    payload = (
        "# HELP vk_dependency_up Dependency health\n"
        "# TYPE vk_dependency_up gauge\n"
        'vk_dependency_up{dependency="postgres"} 1.0\n'
    )
    written = writer.write_text(payload)
    assert written == len(payload.encode("utf-8"))
    assert target.read_text(encoding="utf-8") == payload

    siblings = [p.name for p in tmp_path.iterdir()]
    assert siblings == ["metrics.prom"]


def test_atomic_writer_preserves_previous_file_if_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "metrics.prom"
    writer = MetricsAtomicWriter(target)
    original = 'vk_metrics_writer_up 1.0\n'
    writer.write_text(original)

    def _boom(_src, _dst):
        raise OSError("simulated atomic rename failure")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(MetricsWriteError, match="Atomic metrics write failed"):
        writer.write_text('vk_metrics_writer_up 0.0\n')

    assert target.read_text(encoding="utf-8") == original
    assert [p.name for p in tmp_path.iterdir()] == ["metrics.prom"]


@pytest.mark.asyncio
async def test_collection_failure_never_overwrites_valid_metrics_file(tmp_path: Path) -> None:
    target = tmp_path / "metrics.prom"
    writer = MetricsAtomicWriter(target)
    reg = VkMetricsRegistry()
    state = MetricsWriterState()
    settings = Settings(metrics_file_path=str(target), metrics_freshness_seconds=30)

    async def _good_collector(_cfg: Settings) -> MetricsRuntimeSnapshot:
        return MetricsRuntimeSnapshot(
            postgres_up=True,
            redis_up=True,
            litellm_up=True,
            outbox_pending=2,
            inference_unknown=0,
            collected_at=datetime.now(timezone.utc),
        )

    assert await writer.collect_and_write_once(
        settings, registry=reg, state=state, collector=_good_collector
    )
    valid_bytes = target.read_bytes()
    assert state.failure_count == 0
    assert state.last_error is None

    async def _failing_collector(_cfg: Settings) -> MetricsRuntimeSnapshot:
        raise RuntimeError("simulated collection outage")

    assert not await writer.collect_and_write_once(
        settings, registry=reg, state=state, collector=_failing_collector
    )
    assert target.read_bytes() == valid_bytes
    assert state.failure_count == 1
    assert state.last_error == "RuntimeError"
    assert reg.metrics_writer_failures_total._value.get() == 1.0
    assert reg.metrics_writer_up._value.get() == 0.0

    assert await writer.collect_and_write_once(
        settings, registry=reg, state=state, collector=_good_collector
    )
    assert state.last_error is None
    assert reg.metrics_writer_up._value.get() == 1.0
    families = {f.name: f for f in text_string_to_metric_families(target.read_text("utf-8"))}
    assert "vk_quota_outbox_pending" in families


@pytest.mark.asyncio
async def test_concurrent_collect_and_write_calls_serialize_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "metrics.prom"
    settings = Settings(metrics_file_path=str(target), metrics_freshness_seconds=30)

    async def _fast_snapshot(_cfg: Settings, **_kwargs) -> MetricsRuntimeSnapshot:
        await asyncio.sleep(0.005)
        return MetricsRuntimeSnapshot(postgres_up=True, redis_up=True, litellm_up=True)

    monkeypatch.setattr(
        "app.services.metrics.collect_runtime_metrics_snapshot",
        _fast_snapshot,
    )

    results = await asyncio.gather(
        *[collect_and_write_metrics_once(settings) for _ in range(8)]
    )
    assert all(results)
    rendered = target.read_text(encoding="utf-8")
    families = {f.name: f for f in text_string_to_metric_families(rendered)}
    assert "vk_metrics_writer_up" in families
    assert [p.name for p in tmp_path.iterdir()] == ["metrics.prom"]


def test_metrics_writer_interval_stays_inside_freshness_window() -> None:
    assert compute_metrics_writer_interval_seconds(Settings(metrics_freshness_seconds=30)) == 10.0
    assert compute_metrics_writer_interval_seconds(Settings(metrics_freshness_seconds=5)) == 2.0
    assert compute_metrics_writer_interval_seconds(Settings(metrics_freshness_seconds=120)) == 15.0


@pytest.mark.asyncio
async def test_fastapi_does_not_expose_public_http_metrics_route() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/metrics")
    assert resp.status_code == 404
