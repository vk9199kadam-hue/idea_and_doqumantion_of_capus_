"""Step 7.5 failure, interruption, and recovery tests for atomic metrics writer & stale detection."""

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path

import pytest

from app.api.admin import _inspect_metrics_collection
from app.core.config import Settings
from app.services.metrics import (
    MetricsAtomicWriter,
    MetricsBackgroundWriter,
    MetricsRuntimeSnapshot,
    MetricsWriteError,
    MetricsWriterState,
    VkMetricsRegistry,
    get_metrics_registry,
    get_metrics_writer_state,
    reset_metrics_state_for_tests,
)


@pytest.fixture(autouse=True)
def _clean_metrics_state():
    reset_metrics_state_for_tests()
    yield
    reset_metrics_state_for_tests()


def test_interrupted_temp_write_preserves_target_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "metrics.prom"
    writer = MetricsAtomicWriter(target)
    original = 'vk_metrics_writer_up 1.0\n'
    writer.write_text(original)

    real_write = os.write

    def _partial_fail(fd: int, data: bytes | memoryview) -> int:
        # Simulate disk write failure during temp file write
        if len(data) > 0:
            raise OSError("simulated interrupted temp write")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", _partial_fail)
    with pytest.raises(MetricsWriteError, match="Atomic metrics write failed"):
        writer.write_text('vk_metrics_writer_up 0.0\n')

    assert target.read_text(encoding="utf-8") == original
    assert [p.name for p in tmp_path.iterdir()] == ["metrics.prom"]


def test_fsync_failure_preserves_target_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "metrics.prom"
    writer = MetricsAtomicWriter(target)
    original = 'vk_metrics_writer_up 1.0\n'
    writer.write_text(original)

    def _boom_fsync(_fd: int) -> None:
        raise OSError("simulated fsync EIO")

    monkeypatch.setattr(os, "fsync", _boom_fsync)
    with pytest.raises(MetricsWriteError, match="Atomic metrics write failed"):
        writer.write_text('vk_metrics_writer_up 0.0\n')

    assert target.read_text(encoding="utf-8") == original
    assert [p.name for p in tmp_path.iterdir()] == ["metrics.prom"]


@pytest.mark.asyncio
async def test_writer_recovers_after_temporary_filesystem_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "metrics.prom"
    writer = MetricsAtomicWriter(target)
    reg = VkMetricsRegistry()
    state = MetricsWriterState()
    settings = Settings(metrics_file_path=str(target), metrics_freshness_seconds=30)

    async def _good_collector(_cfg: Settings) -> MetricsRuntimeSnapshot:
        return MetricsRuntimeSnapshot(postgres_up=True, redis_up=True, litellm_up=True)

    assert await writer.collect_and_write_once(
        settings, registry=reg, state=state, collector=_good_collector
    )
    baseline = target.read_bytes()

    real_open = os.open

    def _deny_open(*args, **kwargs):
        raise PermissionError("simulated read-only volume failure")

    monkeypatch.setattr(os, "open", _deny_open)
    ok_during_outage = await writer.collect_and_write_once(
        settings, registry=reg, state=state, collector=_good_collector
    )
    assert not ok_during_outage
    assert state.failure_count == 1
    assert state.last_error == "MetricsWriteError"
    assert reg.metrics_writer_up._value.get() == 0.0
    assert target.read_bytes() == baseline

    monkeypatch.setattr(os, "open", real_open)
    ok_recovered = await writer.collect_and_write_once(
        settings, registry=reg, state=state, collector=_good_collector
    )
    assert ok_recovered
    assert state.last_error is None
    assert reg.metrics_writer_up._value.get() == 1.0
    assert [p.name for p in tmp_path.iterdir()] == ["metrics.prom"]


def test_stale_and_missing_metrics_never_reported_healthy(tmp_path: Path) -> None:
    target = tmp_path / "metrics.prom"
    settings = Settings(metrics_file_path=str(target), metrics_freshness_seconds=30)
    now = datetime.now(timezone.utc)

    missing_overview = _inspect_metrics_collection(settings, now)
    assert missing_overview.file_exists is False
    assert missing_overview.status == "unavailable"

    MetricsAtomicWriter(target).write_text("vk_metrics_writer_up 1.0\n")
    stale_ts = now.timestamp() - 120.0
    os.utime(target, (stale_ts, stale_ts))

    stale_overview = _inspect_metrics_collection(settings, now)
    assert stale_overview.file_exists is True
    assert stale_overview.status == "degraded"
    assert (stale_overview.file_age_seconds or 0.0) >= 119.0


@pytest.mark.asyncio
async def test_background_writer_restart_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "metrics.prom"
    settings = Settings(metrics_file_path=str(target), metrics_freshness_seconds=10)

    async def _snap(_cfg: Settings, **_kw) -> MetricsRuntimeSnapshot:
        return MetricsRuntimeSnapshot(postgres_up=True, redis_up=True, litellm_up=True)

    monkeypatch.setattr("app.services.metrics.get_settings", lambda: settings)
    monkeypatch.setattr("app.services.metrics.collect_runtime_metrics_snapshot", _snap)

    bg = MetricsBackgroundWriter()
    bg.start(settings)
    await asyncio.sleep(0.15)
    await bg.stop()
    assert target.exists()
    first_bytes = target.read_bytes()

    target.unlink()
    bg.start(settings)
    await asyncio.sleep(0.15)
    await bg.stop()
    assert target.exists()
    assert len(first_bytes) > 0
    assert get_metrics_writer_state().last_error is None
    assert get_metrics_registry().metrics_writer_up._value.get() == 1.0
