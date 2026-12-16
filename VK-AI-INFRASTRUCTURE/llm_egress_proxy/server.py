"""Hardened SSRF-enforcing outbound egress proxy for LiteLLM external_vllm connections.

Enforces at exact socket connection time:
- Default-deny when EXTERNAL_VLLM_ALLOWED_CIDRS is empty
- Explicit allowed CIDR networks & destination port allowlist
- Strict rejection of loopback, link-local / metadata (169.254.0.0/16), multicast, unspecified, reserved IPs
- Single-lookup DNS resolution inside connect path -> direct IP socket connect (zero DNS rebinding TOCTOU)
- Zero HTTP redirect following, zero local environment secret leakage, /_egress_health loopback endpoint
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import ipaddress
import logging
import os
import signal
import socket
from urllib.parse import urlsplit

logger = logging.getLogger("vk.llm_egress_proxy")

_METADATA_V4 = ipaddress.ip_network("169.254.0.0/16")
_METADATA_V6 = ipaddress.ip_network("fe80::/10")
_MAX_HEADER_BYTES = 64 * 1024
_DEFAULT_CONNECT_TIMEOUT = 5.0
_DEFAULT_READ_TIMEOUT = 240.0

_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class EgressPolicyError(ValueError):
    """Raised when a target destination fails SSRF/egress policy."""


@dataclass(frozen=True)
class EgressPolicy:
    """Validated immutable outbound egress rules."""

    allowed_networks: tuple[_IPNetwork, ...]
    allowed_ports: frozenset[int]
    allow_http: bool
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT
    io_timeout: float = _DEFAULT_READ_TIMEOUT

    @classmethod
    def from_env(cls) -> "EgressPolicy":
        raw_cidrs = os.getenv("EXTERNAL_VLLM_ALLOWED_CIDRS", "")
        allowed_nets: list[_IPNetwork] = []
        for item in raw_cidrs.split(","):
            entry = item.strip()
            if not entry:
                continue
            net = ipaddress.ip_network(entry, strict=False)
            if (
                net.prefixlen == 0
                or net.is_loopback
                or net.is_link_local
                or net.is_multicast
                or net.is_unspecified
            ):
                raise ValueError(f"Prohibited EXTERNAL_VLLM_ALLOWED_CIDRS entry: {entry}")
            if isinstance(net, ipaddress.IPv4Network) and net.overlaps(_METADATA_V4):
                raise ValueError(f"Prohibited metadata overlap in CIDR: {entry}")
            allowed_nets.append(net)

        raw_ports = os.getenv("EXTERNAL_VLLM_ALLOWED_PORTS", "443,8000,8080,8443")
        ports: set[int] = set()
        for item in raw_ports.split(","):
            s = item.strip()
            if s:
                p = int(s)
                if 1 <= p <= 65535:
                    ports.add(p)

        allow_http = os.getenv("EXTERNAL_VLLM_ALLOW_HTTP", "true").strip().lower() in {
            "true",
            "1",
            "yes",
        }
        return cls(
            allowed_networks=tuple(allowed_nets),
            allowed_ports=frozenset(ports),
            allow_http=allow_http,
        )


def check_forbidden_ip(ip_obj: _IPAddress) -> str | None:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return check_forbidden_ip(ip_obj.ipv4_mapped)
    if ip_obj.is_loopback:
        return "loopback address rejected"
    if ip_obj.is_link_local or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _METADATA_V4):
        return "link-local/metadata address rejected"
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in _METADATA_V6:
        return "IPv6 link-local address rejected"
    if ip_obj.is_multicast:
        return "multicast address rejected"
    if ip_obj.is_unspecified:
        return "unspecified address rejected"
    if ip_obj.is_reserved:
        return "reserved address rejected"
    return None


async def resolve_and_verify_target(
    host: str,
    port: int,
    policy: EgressPolicy,
) -> str:
    """Resolve host once and verify ALL IPs against forbidden ranges and allowed CIDRs."""
    if not policy.allowed_networks:
        raise EgressPolicyError("External egress blocked: EXTERNAL_VLLM_ALLOWED_CIDRS is empty.")
    if policy.allowed_ports and port not in policy.allowed_ports:
        raise EgressPolicyError(f"Port {port} is outside EXTERNAL_VLLM_ALLOWED_PORTS.")

    clean_host = host.strip().strip("[]").lower().rstrip(".")
    if not clean_host or clean_host in {"localhost", "localhost.localdomain"} or clean_host.endswith(".localhost"):
        raise EgressPolicyError("Prohibited localhost target.")

    ips: list[str] = []
    try:
        literal = ipaddress.ip_address(clean_host)
        ips.append(str(literal))
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(
                clean_host,
                port,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror as exc:
            raise EgressPolicyError(f"DNS lookup failed for target '{clean_host}'.") from exc
        for _f, _t, _p, _c, sockaddr in infos:
            ip_s = str(sockaddr[0]).split("%", 1)[0]
            if ip_s not in ips:
                ips.append(ip_s)

    if not ips:
        raise EgressPolicyError("No IP addresses resolved for destination.")

    verified: list[str] = []
    for raw_ip in ips:
        ip_obj = ipaddress.ip_address(raw_ip)
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        reason = check_forbidden_ip(ip_obj)
        if reason is not None:
            raise EgressPolicyError(f"Target IP {ip_obj} denied ({reason}).")
        if not any(ip_obj in net for net in policy.allowed_networks):
            raise EgressPolicyError(f"Target IP {ip_obj} outside allowed CIDRs.")
        verified.append(str(ip_obj))
    return verified[0]


async def _send_error(writer: asyncio.StreamWriter, status_code: int, reason: str, detail: str) -> None:
    body = f'{{"error":{{"type":"egress_blocked","message":"{detail}"}}}}\n'.encode("utf-8")
    head = (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii")
    writer.write(head + body)
    await writer.drain()


async def _pipe_stream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, timeout: float) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(reader.read(65536), timeout=timeout)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (asyncio.CancelledError, asyncio.TimeoutError, ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    policy: EgressPolicy,
) -> None:
    try:
        raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
    except Exception:
        writer.close()
        return

    if len(raw_head) > _MAX_HEADER_BYTES:
        await _send_error(writer, 431, "Request Header Fields Too Large", "Header limit exceeded.")
        writer.close()
        return

    lines = raw_head.decode("latin-1").split("\r\n")
    request_line = lines[0].strip()
    parts = request_line.split(" ")
    if len(parts) != 3:
        await _send_error(writer, 400, "Bad Request", "Malformed proxy request.")
        writer.close()
        return

    method, target, version = parts
    method_upper = method.upper()

    if method_upper == "GET" and target == "/_egress_health":
        body = b'{"status":"ok"}\n'
        resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + body
        )
        writer.write(resp)
        await writer.drain()
        writer.close()
        return

    if method_upper == "CONNECT":
        host_port = target.strip()
        if ":" not in host_port:
            await _send_error(writer, 400, "Bad Request", "CONNECT target missing port.")
            writer.close()
            return
        host, port_s = host_port.rsplit(":", 1)
        try:
            port = int(port_s)
        except ValueError:
            await _send_error(writer, 400, "Bad Request", "Invalid CONNECT port.")
            writer.close()
            return
        try:
            verified_ip = await resolve_and_verify_target(host, port, policy)
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(verified_ip, port),
                timeout=policy.connect_timeout,
            )
        except EgressPolicyError as exc:
            await _send_error(writer, 403, "Forbidden", str(exc))
            writer.close()
            return
        except Exception as exc:
            await _send_error(writer, 502, "Bad Gateway", f"Upstream connect error: {type(exc).__name__}")
            writer.close()
            return

        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(
            _pipe_stream(reader, up_writer, policy.io_timeout),
            _pipe_stream(up_reader, writer, policy.io_timeout),
        )
        return

    # Plain HTTP proxy request (absolute-form URI required: http://host[:port]/path)
    split = urlsplit(target)
    scheme = split.scheme.lower()
    if scheme != "http" or not split.hostname:
        await _send_error(writer, 403, "Forbidden", "Only approved absolute http:// proxy URLs or CONNECT are allowed.")
        writer.close()
        return
    if not policy.allow_http:
        await _send_error(writer, 403, "Forbidden", "Plain HTTP external egress is disabled.")
        writer.close()
        return
    if split.username or split.password:
        await _send_error(writer, 400, "Bad Request", "Userinfo credentials in URL are prohibited.")
        writer.close()
        return

    port = split.port or 80
    try:
        verified_ip = await resolve_and_verify_target(split.hostname, port, policy)
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(verified_ip, port),
            timeout=policy.connect_timeout,
        )
    except EgressPolicyError as exc:
        await _send_error(writer, 403, "Forbidden", str(exc))
        writer.close()
        return
    except Exception as exc:
        await _send_error(writer, 502, "Bad Gateway", f"Upstream connect error: {type(exc).__name__}")
        writer.close()
        return

    origin_path = split.path or "/"
    if split.query:
        origin_path = f"{origin_path}?{split.query}"

    rebuilt_headers: list[str] = [f"{method_upper} {origin_path} {version}"]
    has_host = False
    for hline in lines[1:]:
        if not hline:
            continue
        name = hline.split(":", 1)[0].strip().lower()
        if name in {"proxy-connection", "proxy-authorization"}:
            continue
        if name == "host":
            has_host = True
        rebuilt_headers.append(hline)
    if not has_host:
        netloc = split.hostname if split.port is None else f"{split.hostname}:{split.port}"
        rebuilt_headers.append(f"Host: {netloc}")

    up_writer.write(("\r\n".join(rebuilt_headers) + "\r\n\r\n").encode("latin-1"))
    await up_writer.drain()

    # Forward any POST/PUT request body concurrently while inspecting upstream response status line.
    upload_task = asyncio.create_task(_pipe_stream(reader, up_writer, policy.io_timeout))
    try:
        up_head = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), timeout=policy.io_timeout)
    except Exception:
        upload_task.cancel()
        up_writer.close()
        writer.close()
        return

    first_line = up_head.split(b"\r\n", 1)[0].decode("latin-1", errors="ignore")
    status_parts = first_line.split(" ")
    if len(status_parts) >= 2 and status_parts[1].startswith("3"):
        upload_task.cancel()
        up_writer.close()
        await _send_error(writer, 403, "Forbidden", "Upstream HTTP redirects are prohibited by egress policy.")
        writer.close()
        return

    writer.write(up_head)
    await writer.drain()
    await asyncio.gather(
        upload_task,
        _pipe_stream(up_reader, writer, policy.io_timeout),
        return_exceptions=True,
    )


async def run_proxy_server(host: str, port: int, policy: EgressPolicy) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, policy),
        host=host,
        port=port,
    )
    logger.info(
        "llm_egress_proxy listening on %s:%s (allowed_cidrs=%s, allowed_ports=%s)",
        host,
        port,
        len(policy.allowed_networks),
        sorted(policy.allowed_ports),
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    async with server:
        await stop_event.wait()


if __name__ == "__main__":
    bind_host = os.getenv("EGRESS_PROXY_BIND_HOST", "0.0.0.0")
    bind_port = int(os.getenv("EGRESS_PROXY_PORT", "8098"))
    loaded_policy = EgressPolicy.from_env()
    asyncio.run(run_proxy_server(bind_host, bind_port, loaded_policy))
