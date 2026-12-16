"""Connection-time SSRF protection, DNS-rebinding prevention, and bounded health checks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
import ipaddress
import logging
import os
import socket
import ssl
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx
from httpx._config import create_ssl_context

from app.core.config import Settings

logger = logging.getLogger(__name__)

_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
_METADATA_V4_NET = ipaddress.ip_network("169.254.0.0/16")
_METADATA_V6_NET = ipaddress.ip_network("fe80::/10")
_MAX_HEALTH_CHECK_TIMEOUT_SECONDS = 3.0
_MAX_HEALTH_RESPONSE_BYTES = 16 * 1024

ResolverFn = Callable[[str, int], Awaitable[Sequence[str]]]


class SsrfValidationError(ValueError):
    """Raised when a URL, hostname resolution, or destination IP violates SSRF policy."""


@dataclass(frozen=True)
class ValidatedUrl:
    """Validated HTTP(S) target URL components."""

    normalized_url: str
    scheme: str
    hostname: str
    port: int
    base_path: str


@dataclass(frozen=True)
class EndpointHealthResult:
    """Bounded sanitized health-check result."""

    health_status: str
    status_code: int | None = None
    error_message: str | None = None


def is_forbidden_ip_address(ip_obj: _IPAddress) -> str | None:
    """Return reason string if an IP is loopback, link-local, metadata, multicast, or unspecified."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return is_forbidden_ip_address(ip_obj.ipv4_mapped)
    if ip_obj.is_loopback:
        return "loopback address is prohibited"
    if ip_obj.is_link_local or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _METADATA_V4_NET):
        return "link-local / cloud metadata address is prohibited"
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in _METADATA_V6_NET:
        return "IPv6 link-local address is prohibited"
    if ip_obj.is_multicast:
        return "multicast address is prohibited"
    if ip_obj.is_unspecified:
        return "unspecified address is prohibited"
    if ip_obj.is_reserved:
        return "reserved IP range is prohibited"
    return None


def validate_ip_against_allowed_cidrs(
    raw_ip: str,
    allowed_networks: Sequence[_IPNetwork],
) -> _IPAddress:
    """Verify an IP literal against forbidden ranges AND explicit approved CIDR allowlists."""
    try:
        ip_obj = ipaddress.ip_address(raw_ip.strip())
    except ValueError as exc:
        raise SsrfValidationError(f"Invalid IP address '{raw_ip}'.") from exc

    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    reason = is_forbidden_ip_address(ip_obj)
    if reason is not None:
        raise SsrfValidationError(f"Destination IP '{ip_obj}' rejected: {reason}.")

    if not allowed_networks:
        raise SsrfValidationError(
            "External vLLM egress is disabled (EXTERNAL_VLLM_ALLOWED_CIDRS is empty)."
        )

    if not any(ip_obj in net for net in allowed_networks):
        raise SsrfValidationError(
            f"Destination IP '{ip_obj}' is outside EXTERNAL_VLLM_ALLOWED_CIDRS."
        )
    return ip_obj


def validate_external_vllm_url(
    raw_url: str,
    *,
    allowed_networks: Sequence[_IPNetwork],
    allowed_ports: set[int],
    allow_http: bool = True,
) -> ValidatedUrl:
    """Validate URL syntax, port allowlist, and literal-IP constraints prior to registration."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise SsrfValidationError("api_base must not be empty.")
    if len(cleaned) > 512:
        raise SsrfValidationError("api_base must not exceed 512 characters.")
    if any(ch.isspace() for ch in cleaned):
        raise SsrfValidationError("api_base must not contain whitespace.")

    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise SsrfValidationError("External vLLM api_base scheme must be http or https.")
    if scheme == "http" and not allow_http:
        raise SsrfValidationError("Plain HTTP external vLLM URLs are disabled; use https.")
    if parts.username is not None or parts.password is not None:
        raise SsrfValidationError("api_base must not embed userinfo credentials.")
    if parts.query or parts.fragment:
        raise SsrfValidationError("api_base must not contain query strings or fragments.")

    hostname = (parts.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SsrfValidationError("api_base must contain a valid host.")
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
        raise SsrfValidationError("Loopback hostname 'localhost' is prohibited.")

    try:
        port = parts.port
    except ValueError as exc:
        raise SsrfValidationError("api_base contains an invalid TCP port.") from exc
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    if allowed_ports and effective_port not in allowed_ports:
        raise SsrfValidationError(
            f"Destination port {effective_port} is not in EXTERNAL_VLLM_ALLOWED_PORTS."
        )

    # Validate literal IPs immediately; hostnames are also re-verified at connect time.
    try:
        ipaddress.ip_address(hostname)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False

    if is_literal_ip:
        validate_ip_against_allowed_cidrs(hostname, allowed_networks)
    elif not allowed_networks:
        raise SsrfValidationError(
            "External vLLM egress is disabled (EXTERNAL_VLLM_ALLOWED_CIDRS is empty)."
        )

    path = parts.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None:
        netloc = f"{netloc}:{port}"
    normalized = f"{scheme}://{netloc}{path}"
    return ValidatedUrl(
        normalized_url=normalized,
        scheme=scheme,
        hostname=hostname,
        port=effective_port,
        base_path=path,
    )


async def default_async_dns_resolver(host: str, port: int) -> list[str]:
    """Resolve host via OS resolver and return unique IP strings in lookup order."""
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
        return [str(ip_obj)]
    except ValueError:
        pass

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host,
        port,
        family=socket.AF_UNSPEC,
        type=socket.SOCK_STREAM,
    )
    ips: list[str] = []
    for _fam, _kind, _proto, _canon, sockaddr in infos:
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip not in ips:
            ips.append(raw_ip)
    if not ips:
        raise SsrfValidationError(f"DNS resolution returned no addresses for '{host}'.")
    return ips


class PinnedSsrfNetworkBackend(httpcore.AsyncNetworkBackend):
    """Custom httpcore backend that validates DNS and connects directly to the verified IP."""

    def __init__(
        self,
        *,
        allowed_networks: Sequence[_IPNetwork],
        allowed_ports: set[int],
        resolver: ResolverFn | None = None,
    ) -> None:
        self._inner = httpcore.AnyIOBackend()
        self._allowed_networks = tuple(allowed_networks)
        self._allowed_ports = set(allowed_ports)
        self._resolver = resolver or default_async_dns_resolver

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if self._allowed_ports and port not in self._allowed_ports:
            raise SsrfValidationError(f"Port {port} rejected at connection time.")

        resolved_ips = await self._resolver(host, port)
        if not resolved_ips:
            raise SsrfValidationError(f"No IP addresses resolved for '{host}'.")

        # Validate ALL returned addresses before connecting; connect strictly to verified IP[0].
        verified_ips = [
            str(validate_ip_against_allowed_cidrs(ip_str, self._allowed_networks))
            for ip_str in resolved_ips
        ]
        target_ip = verified_ips[0]
        return await self._inner.connect_tcp(
            target_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise SsrfValidationError("Unix domain socket egress is prohibited.")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class PinnedSsrfAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """HTTPX AsyncTransport wired strictly to PinnedSsrfNetworkBackend with zero redirects/env-proxy."""

    def __init__(
        self,
        *,
        allowed_networks: Sequence[_IPNetwork],
        allowed_ports: set[int],
        resolver: ResolverFn | None = None,
        verify: ssl.SSLContext | str | bool = True,
    ) -> None:
        super().__init__(verify=verify, trust_env=False, http1=True, http2=False, retries=0)
        ssl_context = create_ssl_context(verify=verify, cert=None, trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            http1=True,
            http2=False,
            retries=0,
            network_backend=PinnedSsrfNetworkBackend(
                allowed_networks=allowed_networks,
                allowed_ports=allowed_ports,
                resolver=resolver,
            ),
        )


def _sanitized_internal_url_check(api_base: str) -> ValidatedUrl:
    """Validate internal Docker service URLs (mock_llm, ollama, vllm) without external CIDRs."""
    cleaned = (api_base or "").strip()
    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise SsrfValidationError("Internal api_base scheme must be http or https.")
    if parts.username is not None or parts.password is not None:
        raise SsrfValidationError("api_base must not embed userinfo credentials.")
    if parts.query or parts.fragment:
        raise SsrfValidationError("api_base must not contain query strings or fragments.")
    hostname = (parts.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SsrfValidationError("api_base must contain a valid hostname.")
    if hostname in {"127.0.0.1", "::1", "localhost", "169.254.169.254"}:
        raise SsrfValidationError(f"Host '{hostname}' is prohibited.")
    effective_port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    path = parts.path.rstrip("/")
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return ValidatedUrl(
        normalized_url=f"{scheme}://{netloc}{path}",
        scheme=scheme,
        hostname=hostname,
        port=effective_port,
        base_path=path,
    )


def validate_model_endpoint_for_provider(
    *,
    provider_type: str,
    api_base: str,
    settings: Settings,
) -> ValidatedUrl:
    """Validate api_base cleanly according to provider_type boundaries."""
    if provider_type == "external_vllm":
        return validate_external_vllm_url(
            api_base,
            allowed_networks=settings.parsed_external_vllm_networks,
            allowed_ports=settings.parsed_external_vllm_ports,
            allow_http=settings.external_vllm_allow_http,
        )
    return _sanitized_internal_url_check(api_base)


async def check_model_endpoint_health(
    *,
    provider_type: str,
    api_base: str,
    secret_ref: str | None,
    settings: Settings,
    resolver: ResolverFn | None = None,
    verify: ssl.SSLContext | str | bool = True,
    transport_override: httpx.AsyncBaseTransport | None = None,
) -> EndpointHealthResult:
    """Execute a bounded read-only health/models GET probe (<=3s) with SSRF/redirect guards."""
    timeout_s = min(
        float(settings.model_health_check_timeout_seconds),
        _MAX_HEALTH_CHECK_TIMEOUT_SECONDS,
    )

    try:
        if provider_type == "external_vllm":
            validated = validate_external_vllm_url(
                api_base,
                allowed_networks=settings.parsed_external_vllm_networks,
                allowed_ports=settings.parsed_external_vllm_ports,
                allow_http=settings.external_vllm_allow_http,
            )
            transport: httpx.AsyncBaseTransport = (
                transport_override
                or PinnedSsrfAsyncHTTPTransport(
                    allowed_networks=settings.parsed_external_vllm_networks,
                    allowed_ports=settings.parsed_external_vllm_ports,
                    resolver=resolver,
                    verify=verify,
                )
            )
        else:
            validated = _sanitized_internal_url_check(api_base)
            transport = transport_override or httpx.AsyncHTTPTransport(
                trust_env=False, retries=0, verify=verify
            )
    except SsrfValidationError as exc:
        return EndpointHealthResult(
            health_status="unavailable",
            error_message=str(exc)[:500],
        )

    probe_paths = ["/models"] if validated.base_path.endswith("/v1") else ["/v1/models", "/health"]
    if provider_type == "ollama":
        probe_paths = ["/api/tags", "/"]
    elif provider_type == "mock_llm":
        probe_paths = ["/health", "/v1/models"]

    headers: dict[str, str] = {"Accept": "application/json"}
    if secret_ref:
        resolved_secret = os.environ.get(secret_ref, "").strip()
        if resolved_secret:
            headers["Authorization"] = f"Bearer {resolved_secret}"

    client_timeout = httpx.Timeout(
        connect=min(2.0, timeout_s),
        read=timeout_s,
        write=min(2.0, timeout_s),
        pool=min(2.0, timeout_s),
    )

    try:
        async with httpx.AsyncClient(
            transport=transport,
            timeout=client_timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            last_status: int | None = None
            for path in probe_paths:
                probe_url = f"{validated.normalized_url}{path}"
                resp = await client.get(probe_url, headers=headers)
                last_status = resp.status_code
                _ = resp.content[:_MAX_HEALTH_RESPONSE_BYTES]
                if 300 <= resp.status_code < 400:
                    return EndpointHealthResult(
                        health_status="unavailable",
                        status_code=resp.status_code,
                        error_message="HTTP redirects are prohibited on model health checks.",
                    )
                if resp.status_code == 200:
                    return EndpointHealthResult(
                        health_status="healthy",
                        status_code=200,
                    )
                if resp.status_code in {401, 403}:
                    return EndpointHealthResult(
                        health_status="degraded",
                        status_code=resp.status_code,
                        error_message=f"Endpoint reachable but returned auth status HTTP {resp.status_code}.",
                    )
            return EndpointHealthResult(
                health_status="unavailable",
                status_code=last_status,
                error_message=f"Health probe returned unexpected HTTP {last_status}.",
            )
    except SsrfValidationError as exc:
        return EndpointHealthResult(
            health_status="unavailable",
            error_message=str(exc)[:500],
        )
    except httpx.TimeoutException:
        return EndpointHealthResult(
            health_status="unavailable",
            error_message="Model health check timed out (<= 3.0s limit).",
        )
    except httpx.HTTPError as exc:
        return EndpointHealthResult(
            health_status="unavailable",
            error_message=f"Health probe connection error ({type(exc).__name__}).",
        )
