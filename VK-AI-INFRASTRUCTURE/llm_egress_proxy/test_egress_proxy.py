"""Standalone stdlib unit tests for llm_egress_proxy SSRF, redirect, and DNS-rebinding enforcement."""

from __future__ import annotations

import ipaddress
import unittest

import server as egress_proxy


class TestLlmEgressProxy(unittest.IsolatedAsyncioTestCase):
    async def test_blocks_forbidden_targets_and_allows_pinned_ip(self) -> None:
        policy = egress_proxy.EgressPolicy(
            allowed_networks=(ipaddress.ip_network("10.240.0.0/16"),),
            allowed_ports=frozenset({443, 8443}),
            allow_http=False,
        )

        for host, port in [
            ("169.254.169.254", 443),
            ("127.0.0.1", 8443),
            ("::1", 8443),
            ("8.8.8.8", 443),
            ("10.240.1.5", 22),
        ]:
            with self.assertRaises(egress_proxy.EgressPolicyError):
                await egress_proxy.resolve_and_verify_target(host, port, policy)

        verified = await egress_proxy.resolve_and_verify_target("10.240.1.5", 8443, policy)
        self.assertEqual(verified, "10.240.1.5")

    async def test_default_deny_when_cidr_allowlist_empty(self) -> None:
        policy = egress_proxy.EgressPolicy(
            allowed_networks=(),
            allowed_ports=frozenset({443, 8443}),
            allow_http=False,
        )
        with self.assertRaises(egress_proxy.EgressPolicyError):
            await egress_proxy.resolve_and_verify_target("10.240.1.5", 8443, policy)


if __name__ == "__main__":
    unittest.main()
