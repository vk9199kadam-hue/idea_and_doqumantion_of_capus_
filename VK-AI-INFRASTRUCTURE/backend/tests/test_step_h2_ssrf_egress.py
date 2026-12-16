"""Phase H2 SSRF, DNS-rebinding connection pinning, redirect-blocking, and egress proxy tests."""

from __future__ import annotations

import ipaddress

from httpx import MockTransport, Response
import pytest

from app.core.config import get_settings
from app.services.ssrf_guard import (
    PinnedSsrfNetworkBackend,
    SsrfValidationError,
    check_model_endpoint_health,
    validate_external_vllm_url,
)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://10.240.1.5:8443/v1",  # http rejected when allow_http=False
        "https://user:pass@10.240.1.5:8443/v1",  # credentials rejected
        "https://127.0.0.1:8443/v1",  # loopback
        "https://[::1]:8443/v1",  # IPv6 loopback
        "https://[::ffff:127.0.0.1]:8443/v1",  # IPv4-mapped loopback
        "https://169.254.169.254:8443/latest/meta-data",  # cloud metadata
        "https://[fe80::1]:8443/v1",  # IPv6 link-local
        "https://224.0.0.1:8443/v1",  # multicast
        "https://8.8.8.8:443/v1",  # unapproved public IP outside allowlist
        "https://10.240.1.5:22/v1",  # disallowed port
        "https://10.240.1.5:8443/v1?x=1",  # query string forbidden
    ],
)
def test_validate_external_vllm_url_blocks_forbidden_targets(bad_url: str) -> None:
    nets = (ipaddress.ip_network("10.240.0.0/16"),)
    with pytest.raises(SsrfValidationError):
        validate_external_vllm_url(
            bad_url,
            allowed_networks=nets,
            allowed_ports=(443, 8443),
            allow_http=False,
        )


def test_validate_external_vllm_default_deny_when_allowlist_empty() -> None:
    with pytest.raises(SsrfValidationError):
        validate_external_vllm_url(
            "https://10.240.1.5:8443/v1",
            allowed_networks=(),
            allowed_ports=(443, 8443),
            allow_http=False,
        )


@pytest.mark.asyncio
async def test_pinned_network_backend_blocks_dns_rebinding_at_connect_time() -> None:
    """Even if pre-validation passed, connect-time DNS rebinding to metadata/loopback is blocked."""
    nets = (ipaddress.ip_network("10.240.0.0/16"),)

    async def _rebinding_resolver(_host: str, _port: int) -> list[str]:
        return ["169.254.169.254"]

    class _NeverCalledInner:
        called = False

        async def connect_tcp(self, **_kwargs):
            self.called = True
            raise AssertionError("connect_tcp must not reach socket open on rebind!")

    inner = _NeverCalledInner()
    backend = PinnedSsrfNetworkBackend(
        allowed_networks=nets,
        allowed_ports=(8443,),
        resolver=_rebinding_resolver,
    )
    backend._inner = inner
    with pytest.raises(SsrfValidationError):
        await backend.connect_tcp(host="gpu.campus.example", port=8443, timeout=1.0)
    assert inner.called is False


@pytest.mark.asyncio
async def test_pinned_network_backend_pins_verified_ip_and_preserves_sni() -> None:
    nets = (ipaddress.ip_network("10.240.0.0/16"),)
    captured: dict = {}

    async def _good_resolver(_host: str, _port: int) -> list[str]:
        return ["10.240.9.42"]

    class _FakeInner:
        async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            captured["host"] = host
            captured["port"] = port
            return "fake-stream"

    backend = PinnedSsrfNetworkBackend(
        allowed_networks=nets,
        allowed_ports=(8443,),
        resolver=_good_resolver,
    )
    backend._inner = _FakeInner()
    res = await backend.connect_tcp(host="gpu.campus.example", port=8443, timeout=1.5)
    assert res == "fake-stream"
    assert captured["host"] == "10.240.9.42"
    assert captured["port"] == 8443


@pytest.mark.asyncio
async def test_health_check_rejects_http_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOWED_CIDRS", "10.240.0.0/16")
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOWED_PORTS", "8443")
    monkeypatch.setenv("EXTERNAL_VLLM_ALLOW_HTTP", "false")
    get_settings.cache_clear()
    settings = get_settings()

    def _redirect_handler(_request):
        return Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})

    res = await check_model_endpoint_health(
        provider_type="external_vllm",
        api_base="https://10.240.1.5:8443/v1",
        secret_ref=None,
        settings=settings,
        transport_override=MockTransport(_redirect_handler),
    )
    assert res.health_status == "unavailable"
    assert res.status_code == 302
    assert "redirect" in (res.error_message or "").lower()
    get_settings.cache_clear()
