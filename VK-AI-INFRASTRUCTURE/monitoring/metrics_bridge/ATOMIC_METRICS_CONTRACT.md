# VK Campus AI — Phase 7.5 Atomic Metrics Writer Contract (Alternative B)

`metrics_bridge` serves `/var/lib/vk-metrics/metrics.prom` read-only from the shared `vk_metrics_data` Docker named volume (`FastAPI :rw -> vk_metrics_data -> metrics_bridge :ro`) so zero monitoring containers share a network or TCP path with `fastapi:8000`.

## Required Writer Behavior (to implement in Phase 7.5)

1. Generate the full Prometheus text exposition payload in memory (`prometheus_client.generate_latest(...)`) only after a complete, successful collection pass.
2. Create a temporary file in the **same directory and filesystem** (`/var/lib/vk-metrics/.metrics.prom.tmp.<pid>` or `tempfile.NamedTemporaryFile(dir="/var/lib/vk-metrics", delete=False)`).
3. Write the complete payload (ending with a trailing `\n` or `# EOF\n`) and `flush()` the Python file buffer.
4. Call `os.fsync(fd)` before closing the temporary file descriptor.
5. Set file permissions to `0644` (`os.chmod(tmp_path, 0o644)`) so non-root `vkbridge` can read it through `:ro` mount while only `vkapp` (`UID 999`) owns/modifies it.
6. Atomically replace `/var/lib/vk-metrics/metrics.prom` using `os.replace(tmp_path, "/var/lib/vk-metrics/metrics.prom")`, cleaning up any leftover temp file on failure.
7. Update the file on a schedule shorter than `METRICS_FRESHNESS_SECONDS` (e.g., every `10s–15s` when default freshness is `30s`) so `st_mtime` remains fresh only while FastAPI's collector is healthy.

## Bridge Enforcement (`metrics_bridge`)

- Allows only `GET /metrics` and `HEAD /metrics` (`404` on all other paths, `405` on all other methods).
- Opens `/var/lib/vk-metrics/metrics.prom` with `O_NOFOLLOW` and checks `fstat` (`S_ISREG`, `0 < st_size <= 5 MiB`, `0 <= now - mtime <= METRICS_FRESHNESS_SECONDS`).
- Validates complete UTF-8 Prometheus text exposition format with at least one valid sample line and trailing newline.
- Returns **HTTP 503** whenever the file is missing (expected before Phase 7.5), unreadable, stale, empty, malformed, or truncated.
- Returns **HTTP 200** (`text/plain; version=0.0.4; charset=utf-8`, `Cache-Control: no-store`) only when valid and fresh.
