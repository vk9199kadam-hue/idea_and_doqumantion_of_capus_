"""Phase 2 tests for Argon2id password policy, trusted proxy resolution, throttling, and audit hygiene."""

from types import SimpleNamespace
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request

from app.auth.audit import sanitize_audit_details
from app.auth.passwords import (
    PasswordPolicyError,
    PasswordService,
    normalize_email,
    validate_password_policy,
)
from app.auth.rate_limit import (
    check_login_rate_limit,
    record_failed_login_attempt,
    resolve_client_ip,
)
from app.core.config import Settings, get_settings


def _fake_request(peer_ip: str, headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/auth/login",
        "headers": raw_headers,
        "client": (peer_ip, 12345),
    }
    return Request(scope)


def test_argon2id_hashing_parameters_and_dummy_verification() -> None:
    svc = PasswordService(time_cost=3, memory_cost_kib=65536, parallelism=1)
    hashed = svc.hash_password("VK_Campus#2026!")
    assert hashed.startswith("$argon2id$v=19$m=65536,t=3,p=1$")
    assert svc.verify_password("VK_Campus#2026!", hashed) is True
    assert svc.verify_password("WrongPass!99", hashed) is False
    # Dummy check executes cleanly without raising
    svc.verify_dummy("WrongPass!99")


def test_email_normalization_and_password_policy() -> None:
    assert normalize_email("  Alice.Student@VK.Edu ") == "alice.student@vk.edu"
    validate_password_policy("Strong#Campus99", "alice.student@vk.edu")

    for bad_pw in (
        "Short1!",            # < 10 chars
        "A" * 129,            # > 128 chars
        "alllowercaseonly",   # < 3 classes
        "Alice12345!",        # contains local part 'alice'
    ):
        with pytest.raises(PasswordPolicyError):
            validate_password_policy(bad_pw, "alice@vk.edu")


def test_trusted_proxy_ip_resolution_ignores_untrusted_spoofing() -> None:
    base = get_settings()
    settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        trusted_proxy_cidrs="172.25.0.0/16",
    )

    # Direct client trying to spoof X-Forwarded-For must be ignored
    direct_req = _fake_request("203.0.113.5", {"X-Forwarded-For": "1.2.3.4", "X-Real-IP": "1.2.3.4"})
    assert resolve_client_ip(direct_req, settings) == "203.0.113.5"

    # Trusted proxy forwarding spoofed + real client IP picks right-most non-proxy hop
    proxied_req = _fake_request("172.25.0.10", {"X-Forwarded-For": "9.9.9.9, 198.51.100.42"})
    assert resolve_client_ip(proxied_req, settings) == "198.51.100.42"

    # Empty trusted_proxy_cidrs always falls back safely to connection peer IP
    no_proxy_settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        trusted_proxy_cidrs="",
    )
    assert resolve_client_ip(proxied_req, no_proxy_settings) == "172.25.0.10"


@pytest.mark.asyncio
async def test_redis_login_throttling_and_graceful_redis_outage_degradation() -> None:
    base = get_settings()
    settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        auth_ip_rate_limit_max=10,
        auth_ip_email_fail_max=3,
    )

    class _FakeRedis:
        def __init__(self) -> None:
            self.counts: dict[str, int] = {}

        async def incr(self, k: str) -> int:
            self.counts[k] = self.counts.get(k, 0) + 1
            return self.counts[k]

        async def expire(self, _k: str, _ttl: int) -> bool:
            return True

        async def get(self, k: str) -> str | None:
            v = self.counts.get(k)
            return str(v) if v is not None else None

        async def ttl(self, _k: str) -> int:
            return 120

    fake_redis = _FakeRedis()
    for _ in range(3):
        dec = await check_login_rate_limit(
            fake_redis, client_ip="198.51.100.9", normalized_email="stu@vk.edu", settings=settings
        )
        assert dec.allowed is True
        await record_failed_login_attempt(
            fake_redis, client_ip="198.51.100.9", normalized_email="stu@vk.edu", settings=settings
        )

    blocked = await check_login_rate_limit(
        fake_redis, client_ip="198.51.100.9", normalized_email="stu@vk.edu", settings=settings
    )
    assert blocked.allowed is False
    assert blocked.reason == "ip_email_throttle"
    assert blocked.retry_after_seconds > 0

    # Different IP for the same student must NOT be locked out by attacker
    other_ip = await check_login_rate_limit(
        fake_redis, client_ip="203.0.113.88", normalized_email="stu@vk.edu", settings=settings
    )
    assert other_ip.allowed is True

    # Redis outage must degrade gracefully instead of raising 500
    class _BrokenRedis:
        async def incr(self, _k: str) -> int:
            raise RedisConnectionError("redis unreachable")

    degraded = await check_login_rate_limit(
        _BrokenRedis(), client_ip="198.51.100.9", normalized_email="stu@vk.edu", settings=settings
    )
    assert degraded.allowed is True
    assert degraded.degraded is True


def test_audit_detail_sanitization_redacts_secrets() -> None:
    cleaned = sanitize_audit_details(
        {
            "email": "user@vk.edu",
            "password": "my_secret_password",
            "refresh_token": "tok_123",
            "nested": {"api_key": "sk-123", "reason": "ok"},
        }
    )
    assert cleaned["email"] == "user@vk.edu"
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["refresh_token"] == "[REDACTED]"
    assert cleaned["nested"]["api_key"] == "[REDACTED]"
    assert cleaned["nested"]["reason"] == "ok"
