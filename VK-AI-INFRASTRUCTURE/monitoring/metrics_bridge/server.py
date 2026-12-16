"""Stateless read-only HTTP bridge serving Prometheus text metrics from an atomic file.

Enforces the Step 7.2 Alternative B contract:
- Serves strictly GET /metrics and HEAD /metrics (404 on all other paths, 405 on other methods).
- Never proxies to FastAPI and never exposes directory listings or filesystem paths.
- Returns HTTP 200 only when the metrics file exists, is a regular non-empty file,
  passes Prometheus text exposition validation, and its mtime is within the
  configured freshness window. Otherwise returns HTTP 503.
"""

from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import math
import os
import re
import stat
import sys
import time
from urllib.parse import urlsplit

_METRIC_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")
_LABEL_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_ALLOWED_TYPES = frozenset({"counter", "gauge", "histogram", "summary", "untyped"})
_PROM_SPECIAL_FLOATS = frozenset({"nan", "+inf", "-inf", "inf"})


@dataclass(frozen=True)
class BridgeConfig:
    metrics_file_path: str
    freshness_seconds: int
    bind_host: str
    port: int
    max_file_bytes: int = 5 * 1024 * 1024


def _parse_labels(label_block: str) -> bool:
    """Validate Prometheus label set content inside {...}."""
    idx = 0
    n = len(label_block)
    while idx < n:
        while idx < n and label_block[idx] in " \t":
            idx += 1
        if idx >= n:
            return True

        name_start = idx
        while idx < n and (label_block[idx].isalnum() or label_block[idx] == "_"):
            idx += 1
        label_name = label_block[name_start:idx]
        if not _LABEL_NAME_RE.fullmatch(label_name):
            return False

        while idx < n and label_block[idx] in " \t":
            idx += 1
        if idx >= n or label_block[idx] != "=":
            return False
        idx += 1

        while idx < n and label_block[idx] in " \t":
            idx += 1
        if idx >= n or label_block[idx] != '"':
            return False
        idx += 1

        closed = False
        while idx < n:
            ch = label_block[idx]
            if ch == "\\":
                idx += 2
                if idx > n:
                    return False
                continue
            if ch == '"':
                closed = True
                idx += 1
                break
            idx += 1
        if not closed:
            return False

        while idx < n and label_block[idx] in " \t":
            idx += 1
        if idx < n:
            if label_block[idx] != ",":
                return False
            idx += 1
    return True


def _parse_prom_float(token: str) -> bool:
    lowered = token.lower()
    if lowered in _PROM_SPECIAL_FLOATS:
        return True
    try:
        val = float(token)
    except ValueError:
        return False
    return math.isfinite(val)


def _is_valid_sample_line(line: str) -> bool:
    idx = 0
    n = len(line)
    while idx < n and line[idx] not in " \t{":
        idx += 1
    metric_name = line[:idx]
    if not _METRIC_NAME_RE.fullmatch(metric_name):
        return False

    if idx < n and line[idx] == "{":
        idx += 1
        lbl_start = idx
        in_quotes = False
        escaped = False
        found_close = False
        while idx < n:
            ch = line[idx]
            if escaped:
                escaped = False
            elif in_quotes:
                if ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_quotes = False
            else:
                if ch == '"':
                    in_quotes = True
                elif ch == "}":
                    found_close = True
                    break
            idx += 1
        if not found_close or not _parse_labels(line[lbl_start:idx]):
            return False
        idx += 1

    rest = line[idx:].strip()
    if not rest:
        return False
    parts = rest.split()
    if len(parts) not in (1, 2):
        return False
    if not _parse_prom_float(parts[0]):
        return False
    if len(parts) == 2:
        try:
            ts = float(parts[1])
        except ValueError:
            return False
        if not math.isfinite(ts):
            return False
    return True


def validate_prometheus_exposition(content: str) -> bool:
    """Return True iff content is complete, well-formed Prometheus text exposition."""
    if not content or not content.endswith("\n"):
        return False

    saw_eof = False
    sample_count = 0
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if saw_eof:
            return False
        if line == "# EOF":
            saw_eof = True
            continue
        if line.startswith("# HELP "):
            parts = line[7:].strip().split(None, 1)
            if not parts or not _METRIC_NAME_RE.fullmatch(parts[0]):
                return False
            continue
        if line.startswith("# TYPE "):
            parts = line[7:].strip().split()
            if (
                len(parts) != 2
                or not _METRIC_NAME_RE.fullmatch(parts[0])
                or parts[1] not in _ALLOWED_TYPES
            ):
                return False
            continue
        if line.startswith("#"):
            # Generic comment lines are valid in Prometheus text format before EOF
            continue
        if not _is_valid_sample_line(line):
            return False
        sample_count += 1

    return sample_count >= 1


def load_valid_fresh_metrics(
    config: BridgeConfig, *, now_ts: float | None = None
) -> tuple[bool, bytes, str]:
    """Read, freshness-check, and validate the metrics file without TOCTOU races."""
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(config.metrics_file_path, os.O_RDONLY | no_follow)
    except OSError:
        return False, b"metrics unavailable\n", "missing_or_unreadable"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, b"metrics unavailable\n", "not_regular_file"
        if st.st_size <= 0 or st.st_size > config.max_file_bytes:
            return False, b"metrics unavailable\n", "invalid_size"

        current_time = time.time() if now_ts is None else now_ts
        age = current_time - st.st_mtime
        if age > config.freshness_seconds or age < -60.0:
            return False, b"metrics unavailable\n", "stale"

        chunks: list[bytes] = []
        remaining = config.max_file_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
        if len(raw_bytes) == 0 or len(raw_bytes) > config.max_file_bytes:
            return False, b"metrics unavailable\n", "invalid_size"
    finally:
        os.close(fd)

    try:
        text = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return False, b"metrics unavailable\n", "invalid_utf8"

    if not validate_prometheus_exposition(text):
        return False, b"metrics unavailable\n", "malformed"

    return True, raw_bytes, "ok"


class MetricsBridgeHandler(BaseHTTPRequestHandler):
    server_version = "vk-metrics-bridge"
    sys_version = ""
    bridge_config: BridgeConfig

    def _send_response_bytes(
        self,
        status: HTTPStatus,
        content_type: str,
        body: bytes,
        *,
        include_body: bool = True,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if include_body and body:
            self.wfile.write(body)

    def _handle_read(self, *, include_body: bool) -> None:
        req_path = urlsplit(self.path).path
        if req_path != "/metrics":
            self._send_response_bytes(
                HTTPStatus.NOT_FOUND,
                "text/plain; charset=utf-8",
                b"not found\n",
                include_body=include_body,
            )
            return

        ok, payload, _reason = load_valid_fresh_metrics(self.bridge_config)
        if ok:
            self._send_response_bytes(
                HTTPStatus.OK,
                "text/plain; version=0.0.4; charset=utf-8",
                payload,
                include_body=include_body,
            )
        else:
            self._send_response_bytes(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "text/plain; charset=utf-8",
                payload,
                include_body=include_body,
            )

    def do_GET(self) -> None:
        self._handle_read(include_body=True)

    def do_HEAD(self) -> None:
        self._handle_read(include_body=False)

    def _method_not_allowed(self) -> None:
        self._send_response_bytes(
            HTTPStatus.METHOD_NOT_ALLOWED,
            "text/plain; charset=utf-8",
            b"method not allowed\n",
            include_body=True,
            extra_headers={"Allow": "GET, HEAD"},
        )

    def do_POST(self) -> None:
        self._method_not_allowed()

    def do_PUT(self) -> None:
        self._method_not_allowed()

    def do_DELETE(self) -> None:
        self._method_not_allowed()

    def do_PATCH(self) -> None:
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:
        self._method_not_allowed()

    def log_message(self, format: str, *args: object) -> None:
        # Suppress default noisy access logs; emit only critical startup/runtime errors.
        return


def load_config_from_env() -> BridgeConfig:
    metrics_file = os.environ.get("METRICS_FILE_PATH", "/var/lib/vk-metrics/metrics.prom").strip()
    freshness_raw = os.environ.get("METRICS_FRESHNESS_SECONDS", "30").strip()
    bind_host = os.environ.get("METRICS_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port_raw = os.environ.get("METRICS_INTERNAL_PORT", "9101").strip()

    freshness = int(freshness_raw)
    port = int(port_raw)
    if freshness < 1:
        raise ValueError("METRICS_FRESHNESS_SECONDS must be >= 1")
    if port < 1024 or port > 65535:
        raise ValueError("METRICS_INTERNAL_PORT must be between 1024 and 65535")

    return BridgeConfig(
        metrics_file_path=metrics_file,
        freshness_seconds=freshness,
        bind_host=bind_host,
        port=port,
    )


def main() -> int:
    config = load_config_from_env()

    class ConfiguredHandler(MetricsBridgeHandler):
        bridge_config = config

    server = ThreadingHTTPServer((config.bind_host, config.port), ConfiguredHandler)
    sys.stdout.write(
        f"vk-metrics-bridge listening on {config.bind_host}:{config.port} "
        f"(freshness={config.freshness_seconds}s)\n"
    )
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
