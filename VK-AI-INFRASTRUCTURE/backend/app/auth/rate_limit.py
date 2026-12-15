"""Trusted proxy IP extraction and Redis login rate-limiting with safe fallback."""

from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import logging
from fastapi import Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimitDecision:
    """Outcome of pre-login throttling checks."""

    allowed: bool
    retry_after_seconds: int = 0
    reason: str = ""
    degraded: bool = False


def _is_trusted_ip(
    ip_str: str,
    trusted_networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network],
) -> bool:
    if not trusted_networks:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    return any(addr in net for net in trusted_networks)


def resolve_client_ip(request: Request, settings: Settings) -> str:
    """Resolve real client IP, trusting X-Forwarded-For / X-Real-IP only from trusted proxies."""
    peer_host = request.client.host if request.client and request.client.host else ""
    try:
        peer_ip = str(ipaddress.ip_address(peer_host)) if peer_host else "unknown"
    except ValueError:
        return "unknown"

    trusted_nets = settings.parsed_trusted_proxy_networks
    if not trusted_nets or not _is_trusted_ip(peer_ip, trusted_nets):
        return peer_ip

    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        # Walk right-to-left skipping known trusted proxy hops so prepended client headers cannot spoof IP.
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        for hop in reversed(hops):
            try:
                parsed_hop = str(ipaddress.ip_address(hop))
            except ValueError:
                return peer_ip
            if not _is_trusted_ip(parsed_hop, trusted_nets):
                return parsed_hop

    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        try:
            return str(ipaddress.ip_address(real_ip))
        except ValueError:
            return peer_ip

    return peer_ip


_ATOMIC_INCR_WITH_TTL_LUA = """
local current = redis.call("INCR", KEYS[1])
if current == 1 then
    redis.call("EXPIRE", KEYS[1], tonumber(ARGV[1]))
else
    local ttl = redis.call("TTL", KEYS[1])
    if ttl < 0 then
        redis.call("EXPIRE", KEYS[1], tonumber(ARGV[1]))
    end
end
local rem = redis.call("TTL", KEYS[1])
return {current, rem}
"""


def _hash_key_part(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


async def _atomic_incr_with_ttl(
    redis_client: Redis,
    *,
    key: str,
    window_seconds: int,
) -> tuple[int, int]:
    """Atomically increment key and ensure positive TTL via single Redis Lua script."""
    window = max(1, int(window_seconds))
    raw_res = await redis_client.eval(_ATOMIC_INCR_WITH_TTL_LUA, 1, key, window)
    if not isinstance(raw_res, (list, tuple)) or len(raw_res) < 2:
        raise RedisError("Unexpected Lua rate-limit response.")
    return int(raw_res[0]), int(raw_res[1])


async def check_login_rate_limit(
    redis_client: Redis | None,
    *,
    client_ip: str,
    normalized_email: str,
    settings: Settings,
) -> RateLimitDecision:
    """Check per-IP request ceiling and per-(IP, email) failed-attempt throttle."""
    if redis_client is None:
        logger.warning("Redis client uninitialized during login rate-limit check; degrading cleanly.")
        return RateLimitDecision(allowed=True, degraded=True)

    ip_key = f"auth:rl:ip:{_hash_key_part(client_ip)}"
    pair_key = f"auth:rl:pair:{_hash_key_part(f'{client_ip}|{normalized_email}')}"

    try:
        ip_count, ip_ttl = await _atomic_incr_with_ttl(
            redis_client,
            key=ip_key,
            window_seconds=settings.auth_ip_rate_limit_window_seconds,
        )

        if ip_count > settings.auth_ip_rate_limit_max:
            return RateLimitDecision(
                allowed=False,
                retry_after_seconds=max(
                    1, ip_ttl if ip_ttl > 0 else settings.auth_ip_rate_limit_window_seconds
                ),
                reason="ip_rate_limit",
            )

        pair_fails = await redis_client.get(pair_key)
        if pair_fails is not None and int(pair_fails) >= settings.auth_ip_email_fail_max:
            ttl = await redis_client.ttl(pair_key)
            return RateLimitDecision(
                allowed=False,
                retry_after_seconds=max(
                    1,
                    int(ttl)
                    if ttl and ttl > 0
                    else settings.auth_ip_email_fail_window_seconds,
                ),
                reason="ip_email_throttle",
            )

        return RateLimitDecision(allowed=True)
    except RedisError as exc:
        logger.warning(
            "Redis login throttle unavailable (%s); continuing without Redis blocking.",
            type(exc).__name__,
        )
        return RateLimitDecision(allowed=True, degraded=True)


async def record_failed_login_attempt(
    redis_client: Redis | None,
    *,
    client_ip: str,
    normalized_email: str,
    settings: Settings,
) -> bool:
    """Atomically increment per-(IP, email) failure window in Redis; False if unavailable."""
    if redis_client is None:
        return False

    pair_key = f"auth:rl:pair:{_hash_key_part(f'{client_ip}|{normalized_email}')}"
    try:
        await _atomic_incr_with_ttl(
            redis_client,
            key=pair_key,
            window_seconds=settings.auth_ip_email_fail_window_seconds,
        )
        return True
    except RedisError as exc:
        logger.warning("Redis failure increment failed (%s)", type(exc).__name__)
        return False


async def clear_failed_login_attempts(
    redis_client: Redis | None,
    *,
    client_ip: str,
    normalized_email: str,
) -> None:
    """Reset per-(IP, email) failure throttle on successful login."""
    if redis_client is None:
        return
    pair_key = f"auth:rl:pair:{_hash_key_part(f'{client_ip}|{normalized_email}')}"
    try:
        await redis_client.delete(pair_key)
    except RedisError:
        pass


def _api_key_fail_redis_key(client_ip: str, settings: Settings) -> str:
    """Return a bounded keyed fingerprint key for per-IP invalid API-key throttling."""
    secret = settings.api_key_hmac_secret.get_secret_value().strip()
    payload = f"apikey-rl|{client_ip}".encode("utf-8")
    if secret:
        digest = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()[:24]
    else:
        digest = hashlib.sha256(payload).hexdigest()[:24]
    return f"auth:rl:apikey:ip:{digest}"


async def check_api_key_rate_limit(
    redis_client: Redis | None,
    *,
    client_ip: str,
    settings: Settings,
) -> RateLimitDecision:
    """Check whether client_ip is currently blocked by the invalid API-key throttle."""
    if redis_client is None:
        logger.warning("Redis client uninitialized during API-key throttle check.")
        if settings.api_key_throttle_fail_closed:
            return RateLimitDecision(
                allowed=False,
                reason="redis_throttle_unavailable",
                degraded=True,
            )
        return RateLimitDecision(allowed=True, degraded=True)

    rl_key = _api_key_fail_redis_key(client_ip, settings)
    try:
        raw_count = await redis_client.get(rl_key)
        if raw_count is not None and int(raw_count) >= int(settings.api_key_fail_limit_max):
            ttl = await redis_client.ttl(rl_key)
            retry_after = max(
                1,
                int(ttl) if ttl and int(ttl) > 0 else int(settings.api_key_fail_window_seconds),
            )
            return RateLimitDecision(
                allowed=False,
                retry_after_seconds=retry_after,
                reason="ip_api_key_fail_throttle",
            )
        return RateLimitDecision(allowed=True)
    except (RedisError, ValueError) as exc:
        logger.warning("Redis API-key throttle check failed (%s).", type(exc).__name__)
        if settings.api_key_throttle_fail_closed:
            return RateLimitDecision(
                allowed=False,
                reason="redis_throttle_unavailable",
                degraded=True,
            )
        return RateLimitDecision(allowed=True, degraded=True)


async def record_failed_api_key_attempt(
    redis_client: Redis | None,
    *,
    client_ip: str,
    settings: Settings,
) -> RateLimitDecision:
    """Atomically increment per-IP invalid API-key failure count with positive TTL."""
    if redis_client is None:
        logger.warning("Redis client uninitialized while recording failed API-key attempt.")
        if settings.api_key_throttle_fail_closed:
            return RateLimitDecision(
                allowed=False,
                reason="redis_throttle_unavailable",
                degraded=True,
            )
        return RateLimitDecision(allowed=True, degraded=True)

    rl_key = _api_key_fail_redis_key(client_ip, settings)
    try:
        count, ttl = await _atomic_incr_with_ttl(
            redis_client,
            key=rl_key,
            window_seconds=settings.api_key_fail_window_seconds,
        )
        if count > int(settings.api_key_fail_limit_max):
            return RateLimitDecision(
                allowed=False,
                retry_after_seconds=max(
                    1,
                    int(ttl) if ttl > 0 else int(settings.api_key_fail_window_seconds),
                ),
                reason="ip_api_key_fail_throttle",
            )
        return RateLimitDecision(allowed=True)
    except (RedisError, ValueError) as exc:
        logger.warning("Redis API-key failure increment failed (%s).", type(exc).__name__)
        if settings.api_key_throttle_fail_closed:
            return RateLimitDecision(
                allowed=False,
                reason="redis_throttle_unavailable",
                degraded=True,
            )
        return RateLimitDecision(allowed=True, degraded=True)
