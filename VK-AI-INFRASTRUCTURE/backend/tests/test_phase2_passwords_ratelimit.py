"""Phase 2 tests for Argon2id password policy, trusted proxy resolution, throttling, and audit hygiene."""

from types import SimpleNamespace
import uuid
from pydantic import ValidationError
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
    _hash_key_part,
    check_login_rate_limit,
    clear_failed_login_attempts,
    record_failed_login_attempt,
    resolve_client_ip,
)
from app.core.config import Settings, get_settings, parse_trusted_proxy_cidrs
from app.redis.client import close_redis, get_redis_client, init_redis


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
            self.ttls: dict[str, int] = {}

        async def eval(self, _script: str, numkeys: int, key: str, window_seconds: int) -> list[int]:
            assert numkeys == 1
            current = self.counts.get(key, 0) + 1
            self.counts[key] = current
            if current == 1 or self.ttls.get(key, -1) < 0:
                self.ttls[key] = int(window_seconds)
            return [current, self.ttls[key]]

        async def get(self, k: str) -> str | None:
            v = self.counts.get(k)
            return str(v) if v is not None else None

        async def ttl(self, k: str) -> int:
            return self.ttls.get(k, -1)

    fake_redis = _FakeRedis()
    for _ in range(3):
        dec = await check_login_rate_limit(
            fake_redis, client_ip="198.51.100.9", normalized_email="stu@vk.edu", settings=settings
        )
        assert dec.allowed is True
        recorded = await record_failed_login_attempt(
            fake_redis, client_ip="198.51.100.9", normalized_email="stu@vk.edu", settings=settings
        )
        assert recorded is True

    # Missing TTL (simulated legacy/interrupted key with ttl=-1) self-repairs on next call
    orphan_key = f"auth:rl:ip:{_hash_key_part('203.0.113.77')}"
    fake_redis.counts[orphan_key] = 4
    fake_redis.ttls[orphan_key] = -1
    repaired = await check_login_rate_limit(
        fake_redis, client_ip="203.0.113.77", normalized_email="stu@vk.edu", settings=settings
    )
    assert repaired.allowed is True
    assert fake_redis.ttls[orphan_key] == settings.auth_ip_rate_limit_window_seconds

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
        async def eval(self, *_args) -> list[int]:
            raise RedisConnectionError("redis unreachable")

    degraded = await check_login_rate_limit(
        _BrokenRedis(), client_ip="198.51.100.9", normalized_email="stu@vk.edu", settings=settings
    )
    assert degraded.allowed is True
    assert degraded.degraded is True
    assert (
        await record_failed_login_attempt(
            _BrokenRedis(),
            client_ip="198.51.100.9",
            normalized_email="stu@vk.edu",
            settings=settings,
        )
        is False
    )


@pytest.mark.asyncio
async def test_real_redis_atomic_rate_limit_sets_and_repairs_positive_ttl() -> None:
    """Verify against real Redis that Lua rate limits always maintain TTL > 0 (and repair missing TTL)."""
    get_settings.cache_clear()
    base = get_settings()
    settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        auth_ip_rate_limit_max=10,
        auth_ip_rate_limit_window_seconds=60,
        auth_ip_email_fail_max=5,
        auth_ip_email_fail_window_seconds=300,
    )
    init_redis(settings)
    redis = get_redis_client()
    unique_ip = f"198.51.100.{uuid.uuid4().int % 200 + 20}"
    unique_email = f"ttl-{uuid.uuid4().hex[:8]}@vk.edu"
    ip_key = f"auth:rl:ip:{_hash_key_part(unique_ip)}"
    pair_key = f"auth:rl:pair:{_hash_key_part(f'{unique_ip}|{unique_email}')}"

    try:
        # 1. Normal atomic Lua execution sets positive TTL on both keys
        dec = await check_login_rate_limit(
            redis, client_ip=unique_ip, normalized_email=unique_email, settings=settings
        )
        assert dec.allowed is True
        ip_ttl = await redis.ttl(ip_key)
        assert 0 < ip_ttl <= settings.auth_ip_rate_limit_window_seconds

        recorded = await record_failed_login_attempt(
            redis, client_ip=unique_ip, normalized_email=unique_email, settings=settings
        )
        assert recorded is True
        pair_ttl = await redis.ttl(pair_key)
        assert 0 < pair_ttl <= settings.auth_ip_email_fail_window_seconds

        # 2. Simulate missing TTL (ttl == -1) on existing counters and verify Lua self-repair
        await redis.persist(ip_key)
        await redis.persist(pair_key)
        assert await redis.ttl(ip_key) == -1
        assert await redis.ttl(pair_key) == -1

        dec2 = await check_login_rate_limit(
            redis, client_ip=unique_ip, normalized_email=unique_email, settings=settings
        )
        assert dec2.allowed is True
        assert 0 < await redis.ttl(ip_key) <= settings.auth_ip_rate_limit_window_seconds

        recorded2 = await record_failed_login_attempt(
            redis, client_ip=unique_ip, normalized_email=unique_email, settings=settings
        )
        assert recorded2 is True
        assert 0 < await redis.ttl(pair_key) <= settings.auth_ip_email_fail_window_seconds
    finally:
        await clear_failed_login_attempts(
            redis, client_ip=unique_ip, normalized_email=unique_email
        )
        await redis.delete(ip_key, pair_key)
        await close_redis()


def test_trusted_proxy_cidr_validation_rejects_malformed_and_allows_empty() -> None:
    base = get_settings()
    # Empty / comma-whitespace entries remain valid
    for empty_val in ("", "   ", " , ", "172.25.0.0/16, "):
        valid_settings = Settings(
            _env_file=None,
            database_url=base.database_url.get_secret_value(),
            redis_url=base.redis_url.get_secret_value(),
            trusted_proxy_cidrs=empty_val,
        )
        _ = valid_settings.parsed_trusted_proxy_networks

    # Invalid non-empty CIDR entries must fail startup validation immediately
    for bad_val in ("not-a-cidr", "172.25.0.999/16", "172.25.0.0/16, bad_entry", "10.0.0.1/33"):
        with pytest.raises(ValidationError):
            Settings(
                _env_file=None,
                database_url=base.database_url.get_secret_value(),
                redis_url=base.redis_url.get_secret_value(),
                trusted_proxy_cidrs=bad_val,
            )
        with pytest.raises(ValueError):
            parse_trusted_proxy_cidrs(bad_val)


def test_production_auth_cookie_secure_validation() -> None:
    base = get_settings()

    # Case 1: APP_ENV=production with AUTH_COOKIE_SECURE=false must fail startup
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url=base.database_url.get_secret_value(),
            redis_url=base.redis_url.get_secret_value(),
            app_env="production",
            auth_cookie_secure=False,
        )

    # Also enforce for 'prod' shorthand
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            database_url=base.database_url.get_secret_value(),
            redis_url=base.redis_url.get_secret_value(),
            app_env="prod",
            auth_cookie_secure=False,
        )

    # Case 2: APP_ENV=production with AUTH_COOKIE_SECURE=true succeeds
    prod_ok = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        app_env="production",
        auth_cookie_secure=True,
    )
    assert prod_ok.auth_cookie_secure is True

    # Case 3: APP_ENV=development with AUTH_COOKIE_SECURE=false continues to succeed
    dev_ok = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        app_env="development",
        auth_cookie_secure=False,
    )
    assert dev_ok.auth_cookie_secure is False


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
