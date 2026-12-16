"""Atomic Redis Lua reservation, settlement, and concurrency-safe epoch rebuild engine (Phases 6.3–6.4)."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
import logging
import math
import re
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.models.quotas import calculate_billed_total_tokens, utc_quota_period
from app.services.quota_policy import EffectiveQuotaScopePolicy
from app.services.token_estimator import OutputTokenLimitExceededError, TokenEstimate

logger = logging.getLogger(__name__)

_SAFE_KEY_PART_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
_RPM_TPM_WINDOW_TTL_SECONDS = 120
_DAILY_TTL_SECONDS = 48 * 3600
_MONTHLY_TTL_SECONDS = 35 * 24 * 3600


class QuotaDecisionStatus(str, Enum):
    """Clear internal result outcomes for quota reservation, settlement, and rebuild."""

    RESERVED = "RESERVED"
    RECONCILED = "RECONCILED"
    ALREADY_RECONCILED = "ALREADY_RECONCILED"
    MARKED_UNKNOWN = "MARKED_UNKNOWN"
    ALREADY_UNKNOWN = "ALREADY_UNKNOWN"
    RPM_EXCEEDED = "RPM_EXCEEDED"
    TPM_EXCEEDED = "TPM_EXCEEDED"
    DAILY_BUDGET_EXCEEDED = "DAILY_BUDGET_EXCEEDED"
    MONTHLY_BUDGET_EXCEEDED = "MONTHLY_BUDGET_EXCEEDED"
    OUTPUT_LIMIT_EXCEEDED = "OUTPUT_LIMIT_EXCEEDED"
    DUPLICATE_REQUEST = "DUPLICATE_REQUEST"
    RESERVATION_STATE_CONFLICT = "RESERVATION_STATE_CONFLICT"
    REDIS_UNAVAILABLE = "REDIS_UNAVAILABLE"


class QuotaAccountingError(ValueError):
    """Raised when reservation or settlement accounting inputs violate non-negative/consistency invariants."""


@dataclass(frozen=True)
class QuotaReservationResult:
    """Structured outcome returned by atomic Redis quota reservation."""

    allowed: bool
    status: QuotaDecisionStatus
    request_id: str
    epoch: int = 0
    reserved_input_tokens: int = 0
    reserved_output_tokens: int = 0
    reserved_total_tokens: int = 0
    quota_day: str = ""
    quota_month: str = ""
    rejected_scope: str = ""
    rejected_dimension: str = ""
    limit: int = 0
    used: int = 0
    remaining: int = 0
    retry_after_seconds: int = 0
    reset_at: datetime | None = None


@dataclass(frozen=True)
class QuotaSettlementInput:
    """Validated post-inference accounting payload for Lua settlement."""

    request_id: str
    outcome: str  # "completed" | "failed_refund" | "unknown"
    actual_input_tokens: int = 0
    actual_output_tokens: int = 0
    actual_reasoning_tokens: int = 0
    actual_billed_total_tokens: int = 0
    expected_epoch: int = 0
    allow_expired_recovery: bool = False

    def __post_init__(self) -> None:
        _validate_safe_id(self.request_id, "request_id")
        if self.outcome not in {"completed", "failed_refund", "unknown"}:
            raise QuotaAccountingError(f"Invalid settlement outcome '{self.outcome}'.")
        for field_name, val in (
            ("actual_input_tokens", self.actual_input_tokens),
            ("actual_output_tokens", self.actual_output_tokens),
            ("actual_reasoning_tokens", self.actual_reasoning_tokens),
            ("actual_billed_total_tokens", self.actual_billed_total_tokens),
        ):
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise QuotaAccountingError(f"{field_name} must be a non-negative integer.")
        if self.expected_epoch < 0:
            raise QuotaAccountingError("expected_epoch must be non-negative.")

        if self.outcome == "completed":
            expected_total = calculate_billed_total_tokens(
                self.actual_input_tokens, self.actual_output_tokens
            )
            if self.actual_billed_total_tokens != expected_total:
                raise QuotaAccountingError(
                    "actual_billed_total_tokens must equal actual_input_tokens + actual_output_tokens "
                    "(never double-counting reasoning_tokens)."
                )
        elif self.outcome == "failed_refund":
            if (
                self.actual_input_tokens != 0
                or self.actual_output_tokens != 0
                or self.actual_reasoning_tokens != 0
                or self.actual_billed_total_tokens != 0
            ):
                raise QuotaAccountingError(
                    "Confirmed failed_refund settlement requires zero token counts."
                )


@dataclass(frozen=True)
class QuotaSettlementResult:
    """Structured outcome returned by atomic Redis quota settlement."""

    success: bool
    status: QuotaDecisionStatus
    request_id: str
    settled_outcome: str = ""
    actual_billed_total_tokens: int = 0
    epoch: int = 0
    idempotent_replay: bool = False
    conflict_reason: str = ""


def _validate_safe_id(value: str, label: str) -> str:
    if not isinstance(value, str) or _SAFE_KEY_PART_RE.fullmatch(value) is None:
        raise QuotaAccountingError(f"Invalid {label} identifier format.")
    return value


def _ns_prefix(namespace: str) -> str:
    cleaned = namespace.strip().strip(":")
    if not cleaned or _SAFE_KEY_PART_RE.fullmatch(cleaned) is None:
        raise QuotaAccountingError("Invalid Redis quota namespace.")
    return cleaned


def quota_epoch_key(namespace: str = "quota") -> str:
    return f"{_ns_prefix(namespace)}:epoch"


def quota_rebuild_active_key(namespace: str = "quota") -> str:
    return f"{_ns_prefix(namespace)}:rebuild:active"


def quota_rebuild_id_key(namespace: str = "quota") -> str:
    return f"{_ns_prefix(namespace)}:rebuild:id"


def quota_rebuild_seq_key(namespace: str = "quota") -> str:
    return f"{_ns_prefix(namespace)}:rebuild:seq"


def quota_rebuild_lock_key(namespace: str = "quota") -> str:
    return f"{_ns_prefix(namespace)}:reconcile:lock"


def quota_rebuild_journal_key(epoch: int, namespace: str = "quota") -> str:
    return f"{_ns_prefix(namespace)}:rebuild:journal:{int(epoch)}"


def quota_reservation_key(request_id: str, namespace: str = "quota") -> str:
    _validate_safe_id(request_id, "request_id")
    return f"{_ns_prefix(namespace)}:res:{request_id}"


def quota_rpm_key(scope_id: str, namespace: str = "quota") -> str:
    _validate_safe_id(scope_id, "scope_id")
    return f"{_ns_prefix(namespace)}:rpm:{scope_id}"


def quota_tpm_key(scope_id: str, namespace: str = "quota") -> str:
    _validate_safe_id(scope_id, "scope_id")
    return f"{_ns_prefix(namespace)}:tpm:{scope_id}"


def quota_tpm_tokens_key(scope_id: str, namespace: str = "quota") -> str:
    _validate_safe_id(scope_id, "scope_id")
    return f"{_ns_prefix(namespace)}:tpm_tokens:{scope_id}"


def quota_tpm_sum_key(scope_id: str, namespace: str = "quota") -> str:
    _validate_safe_id(scope_id, "scope_id")
    return f"{_ns_prefix(namespace)}:tpm_sum:{scope_id}"


def quota_daily_key(scope_id: str, quota_day: str, namespace: str = "quota") -> str:
    _validate_safe_id(scope_id, "scope_id")
    return f"{_ns_prefix(namespace)}:daily:{scope_id}:{quota_day}"


def quota_monthly_key(scope_id: str, quota_month: str, namespace: str = "quota") -> str:
    _validate_safe_id(scope_id, "scope_id")
    return f"{_ns_prefix(namespace)}:monthly:{scope_id}:{quota_month}"


def _next_utc_day_reset(now_utc: datetime) -> datetime:
    next_day = now_utc.date() + timedelta(days=1)
    return datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, tzinfo=timezone.utc)


def _next_utc_month_reset(now_utc: datetime) -> datetime:
    if now_utc.month == 12:
        return datetime(now_utc.year + 1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    return datetime(now_utc.year, now_utc.month + 1, 1, 0, 0, 0, tzinfo=timezone.utc)


# Atomic all-scopes-all-dimensions check before ANY mutation; duplicate check first;
# appends concurrent delta journal entries when a Redis rebuild epoch is active.
_RESERVE_QUOTA_LUA = """
local epoch_key = KEYS[1]
local res_key = KEYS[2]
local rebuild_active_key = KEYS[3]
local rebuild_id_key = KEYS[4]

redis.call("SETNX", epoch_key, "1")
local current_epoch = tonumber(redis.call("GET", epoch_key) or "1")

local request_id = ARGV[1]
local now_ms = tonumber(ARGV[2])
local lease_seconds = tonumber(ARGV[3])
local reserved_input = tonumber(ARGV[4])
local reserved_output = tonumber(ARGV[5])
local reserved_total = tonumber(ARGV[6])
local quota_day = ARGV[7]
local quota_month = ARGV[8]
local res_ttl_seconds = tonumber(ARGV[9])
local ns = ARGV[10]
local num_scopes = tonumber(ARGV[11])

if redis.call("EXISTS", res_key) == 1 then
    return {"DUPLICATE", "", "", 0, 0, 0, current_epoch}
end

local cutoff_ms = now_ms - 60000
local active_min_score = "(" .. tostring(cutoff_ms)

-- Pass 1: Read-only verification across all scopes and dimensions (zero writes on rejection).
local computed_expired = {}
for i = 0, num_scopes - 1 do
    local k_base = 5 + i * 6
    local a_base = 12 + i * 5
    local rpm_z = KEYS[k_base]
    local tpm_z = KEYS[k_base + 1]
    local tpm_tokens = KEYS[k_base + 2]
    local tpm_sum_k = KEYS[k_base + 3]
    local daily_k = KEYS[k_base + 4]
    local monthly_k = KEYS[k_base + 5]

    local scope_id = ARGV[a_base]
    local rpm_limit = tonumber(ARGV[a_base + 1])
    local tpm_limit = tonumber(ARGV[a_base + 2])
    local daily_limit = tonumber(ARGV[a_base + 3])
    local monthly_limit = tonumber(ARGV[a_base + 4])

    local rpm_used = tonumber(redis.call("ZCOUNT", rpm_z, active_min_score, "+inf"))
    if (rpm_used + 1) > rpm_limit then
        local retry_ms = 60000
        local oldest = redis.call("ZRANGEBYSCORE", rpm_z, active_min_score, "+inf", "WITHSCORES", "LIMIT", 0, 1)
        if oldest and #oldest >= 2 then
            retry_ms = math.max(1000, tonumber(oldest[2]) + 60000 - now_ms)
        end
        return {"REJECTED", scope_id, "rpm", rpm_limit, rpm_used, retry_ms, current_epoch}
    end

    local expired_members = redis.call("ZRANGEBYSCORE", tpm_z, "-inf", cutoff_ms)
    local expired_weight = 0
    if #expired_members > 0 then
        for start_idx = 1, #expired_members, 500 do
            local stop_idx = math.min(#expired_members, start_idx + 499)
            local batch = {}
            for idx = start_idx, stop_idx do
                batch[#batch + 1] = expired_members[idx]
            end
            local vals = redis.call("HMGET", tpm_tokens, unpack(batch))
            for idx = 1, #vals do
                if vals[idx] then
                    expired_weight = expired_weight + tonumber(vals[idx])
                end
            end
        end
    end
    computed_expired[i] = {expired_members, expired_weight}

    local raw_tpm_sum = tonumber(redis.call("GET", tpm_sum_k) or "0")
    local tpm_used = raw_tpm_sum - expired_weight
    if tpm_used < 0 then
        tpm_used = 0
    end
    if (tpm_used + reserved_total) > tpm_limit then
        local retry_ms = 60000
        local oldest = redis.call("ZRANGEBYSCORE", tpm_z, active_min_score, "+inf", "WITHSCORES", "LIMIT", 0, 1)
        if oldest and #oldest >= 2 then
            retry_ms = math.max(1000, tonumber(oldest[2]) + 60000 - now_ms)
        end
        return {"REJECTED", scope_id, "tpm", tpm_limit, tpm_used, retry_ms, current_epoch}
    end

    local daily_used = tonumber(redis.call("GET", daily_k) or "0")
    if (daily_used + reserved_total) > daily_limit then
        return {"REJECTED", scope_id, "daily_tokens", daily_limit, daily_used, 0, current_epoch}
    end

    local monthly_used = tonumber(redis.call("GET", monthly_k) or "0")
    if (monthly_used + reserved_total) > monthly_limit then
        return {"REJECTED", scope_id, "monthly_tokens", monthly_limit, monthly_used, 0, current_epoch}
    end
end

-- Pass 2: All checks passed; prune stale window entries and commit reservation atomically.
local rebuild_active = redis.call("GET", rebuild_active_key)
local rebuild_id = redis.call("GET", rebuild_id_key)
local journal_key = nil
if rebuild_active == "1" and rebuild_id and rebuild_id ~= "" then
    journal_key = ns .. ":rebuild:journal:" .. rebuild_id
end

local lease_expires_ms = now_ms + (lease_seconds * 1000)
local scope_names = {}
for i = 0, num_scopes - 1 do
    local k_base = 5 + i * 6
    local a_base = 12 + i * 5
    local rpm_z = KEYS[k_base]
    local tpm_z = KEYS[k_base + 1]
    local tpm_tokens = KEYS[k_base + 2]
    local tpm_sum_k = KEYS[k_base + 3]
    local daily_k = KEYS[k_base + 4]
    local monthly_k = KEYS[k_base + 5]

    local scope_id = ARGV[a_base]
    scope_names[#scope_names + 1] = scope_id

    redis.call("ZREMRANGEBYSCORE", rpm_z, "-inf", cutoff_ms)
    redis.call("ZADD", rpm_z, now_ms, request_id)
    redis.call("EXPIRE", rpm_z, 120)

    local exp_info = computed_expired[i]
    local exp_members = exp_info[1]
    local exp_weight = exp_info[2]
    if #exp_members > 0 then
        redis.call("ZREMRANGEBYSCORE", tpm_z, "-inf", cutoff_ms)
        for start_idx = 1, #exp_members, 500 do
            local stop_idx = math.min(#exp_members, start_idx + 499)
            local batch = {}
            for idx = start_idx, stop_idx do
                batch[#batch + 1] = exp_members[idx]
            end
            redis.call("HDEL", tpm_tokens, unpack(batch))
        end
    end

    local cur_tpm = tonumber(redis.call("GET", tpm_sum_k) or "0") - exp_weight
    if cur_tpm < 0 then
        cur_tpm = 0
    end
    redis.call("SET", tpm_sum_k, cur_tpm + reserved_total)
    redis.call("ZADD", tpm_z, now_ms, request_id)
    redis.call("HSET", tpm_tokens, request_id, reserved_total)
    redis.call("EXPIRE", tpm_z, 120)
    redis.call("EXPIRE", tpm_tokens, 120)
    redis.call("EXPIRE", tpm_sum_k, 120)

    redis.call("INCRBY", daily_k, reserved_total)
    redis.call("EXPIRE", daily_k, 172800)

    redis.call("INCRBY", monthly_k, reserved_total)
    redis.call("EXPIRE", monthly_k, 3024000)

    if journal_key ~= nil then
        redis.call(
            "RPUSH",
            journal_key,
            table.concat({
                "reserve",
                request_id,
                scope_id,
                quota_day,
                quota_month,
                tostring(reserved_total),
                tostring(now_ms),
                tostring(lease_expires_ms),
                tostring(reserved_input),
                tostring(reserved_output)
            }, "|")
        )
        redis.call("EXPIRE", journal_key, 300)
    end
end

redis.call(
    "HSET",
    res_key,
    "status", "RESERVED",
    "epoch", tostring(current_epoch),
    "orig_epoch", tostring(current_epoch),
    "reserved_input", tostring(reserved_input),
    "reserved_output", tostring(reserved_output),
    "reserved_total", tostring(reserved_total),
    "quota_day", quota_day,
    "quota_month", quota_month,
    "reserved_ms", tostring(now_ms),
    "lease_expires_ms", tostring(lease_expires_ms),
    "scopes", table.concat(scope_names, "|"),
    "settled_outcome", "",
    "actual_total", "0"
)
redis.call("EXPIRE", res_key, res_ttl_seconds)

return {"RESERVED", "", "", 0, 0, 0, current_epoch}
"""


_SETTLE_QUOTA_LUA = """
local epoch_key = KEYS[1]
local res_key = KEYS[2]
local rebuild_active_key = KEYS[3]
local rebuild_id_key = KEYS[4]

local current_epoch = tonumber(redis.call("GET", epoch_key) or "1")
if redis.call("EXISTS", res_key) == 0 then
    return {"NOT_FOUND", "", 0, current_epoch}
end

local request_id = ARGV[1]
local outcome = ARGV[2]
local actual_total = tonumber(ARGV[3])
local expected_epoch = tonumber(ARGV[4])
local now_ms = tonumber(ARGV[5])
local allow_expired_recovery = ARGV[6] == "1"
local quota_day = ARGV[7]
local quota_month = ARGV[8]
local ns = ARGV[9]
local num_scopes = tonumber(ARGV[10])

local status = redis.call("HGET", res_key, "status") or ""
local res_epoch = tonumber(redis.call("HGET", res_key, "epoch") or "0")
local orig_epoch = tonumber(redis.call("HGET", res_key, "orig_epoch") or tostring(res_epoch))
local reserved_total = tonumber(redis.call("HGET", res_key, "reserved_total") or "0")
local lease_expires_ms = tonumber(redis.call("HGET", res_key, "lease_expires_ms") or "0")
local stored_scopes = redis.call("HGET", res_key, "scopes") or ""

local incoming_scopes = {}
for i = 0, num_scopes - 1 do
    incoming_scopes[#incoming_scopes + 1] = ARGV[11 + i]
end
local scope_list_csv = table.concat(incoming_scopes, "|")

if status == "RECONCILED" then
    local settled_out = redis.call("HGET", res_key, "settled_outcome") or ""
    local settled_actual = tonumber(redis.call("HGET", res_key, "actual_total") or "0")
    return {"ALREADY_RECONCILED", settled_out, settled_actual, res_epoch}
end

if stored_scopes ~= "" and scope_list_csv ~= "" and stored_scopes ~= scope_list_csv then
    return {"STATE_CONFLICT", "scope_mismatch", 0, res_epoch}
end

if outcome == "unknown" then
    if status == "UNKNOWN" then
        return {"ALREADY_UNKNOWN", "unknown", reserved_total, res_epoch}
    end
    if status ~= "RESERVED" then
        return {"STATE_CONFLICT", status, 0, res_epoch}
    end
    redis.call(
        "HSET",
        res_key,
        "status", "UNKNOWN",
        "settled_outcome", "unknown",
        "actual_total", tostring(reserved_total),
        "updated_ms", tostring(now_ms)
    )
    return {"MARKED_UNKNOWN", "unknown", reserved_total, res_epoch}
end

if not (status == "RESERVED" or (status == "UNKNOWN" and allow_expired_recovery)) then
    return {"STATE_CONFLICT", status, 0, res_epoch}
end

if res_epoch ~= current_epoch then
    return {"EPOCH_MISMATCH", "epoch_mismatch", 0, current_epoch}
end
if expected_epoch > 0 and expected_epoch ~= res_epoch and expected_epoch ~= orig_epoch then
    return {"EPOCH_MISMATCH", "epoch_mismatch", 0, res_epoch}
end

if (not allow_expired_recovery) and lease_expires_ms > 0 and now_ms > lease_expires_ms then
    return {"LEASE_EXPIRED", "lease_expired", 0, res_epoch}
end

if outcome == "failed_refund" and actual_total ~= 0 then
    return {"INVALID_SETTLEMENT", "invalid_settlement", 0, res_epoch}
end
if actual_total < 0 then
    return {"INVALID_SETTLEMENT", "invalid_settlement", 0, res_epoch}
end

local delta = actual_total - reserved_total

local rebuild_active = redis.call("GET", rebuild_active_key)
local rebuild_id = redis.call("GET", rebuild_id_key)
local journal_key = nil
if rebuild_active == "1" and rebuild_id and rebuild_id ~= "" then
    journal_key = ns .. ":rebuild:journal:" .. rebuild_id
end

for i = 0, num_scopes - 1 do
    local k_base = 5 + i * 5
    local tpm_z = KEYS[k_base]
    local tpm_tokens = KEYS[k_base + 1]
    local tpm_sum_k = KEYS[k_base + 2]
    local daily_k = KEYS[k_base + 3]
    local monthly_k = KEYS[k_base + 4]
    local scope_id = ARGV[11 + i]

    if redis.call("ZSCORE", tpm_z, request_id) then
        local prev_weight = tonumber(redis.call("HGET", tpm_tokens, request_id) or tostring(reserved_total))
        local tpm_delta = actual_total - prev_weight
        local cur_sum = tonumber(redis.call("GET", tpm_sum_k) or "0")
        local new_sum = cur_sum + tpm_delta
        if new_sum < 0 then
            new_sum = 0
        end
        redis.call("SET", tpm_sum_k, new_sum)
        redis.call("EXPIRE", tpm_sum_k, 120)

        if outcome == "failed_refund" then
            redis.call("ZREM", tpm_z, request_id)
            redis.call("HDEL", tpm_tokens, request_id)
        else
            redis.call("HSET", tpm_tokens, request_id, actual_total)
            redis.call("EXPIRE", tpm_tokens, 120)
        end
    end

    local cur_daily = tonumber(redis.call("GET", daily_k) or "0")
    local new_daily = cur_daily + delta
    if new_daily < 0 then
        new_daily = 0
    end
    redis.call("SET", daily_k, new_daily)
    if redis.call("TTL", daily_k) < 0 then
        redis.call("EXPIRE", daily_k, 172800)
    end

    local cur_monthly = tonumber(redis.call("GET", monthly_k) or "0")
    local new_monthly = cur_monthly + delta
    if new_monthly < 0 then
        new_monthly = 0
    end
    redis.call("SET", monthly_k, new_monthly)
    if redis.call("TTL", monthly_k) < 0 then
        redis.call("EXPIRE", monthly_k, 3024000)
    end

    if journal_key ~= nil then
        redis.call(
            "RPUSH",
            journal_key,
            table.concat({
                "settle",
                request_id,
                scope_id,
                quota_day,
                quota_month,
                tostring(delta),
                tostring(actual_total),
                tostring(now_ms),
                outcome
            }, "|")
        )
        redis.call("EXPIRE", journal_key, 300)
    end
end

redis.call(
    "HSET",
    res_key,
    "status", "RECONCILED",
    "settled_outcome", outcome,
    "actual_total", tostring(actual_total),
    "reconciled_ms", tostring(now_ms)
)

return {"RECONCILED", outcome, actual_total, res_epoch}
"""


_EXTEND_LEASE_LUA = """
local epoch_key = KEYS[1]
local res_key = KEYS[2]

local current_epoch = tonumber(redis.call("GET", epoch_key) or "1")
if redis.call("EXISTS", res_key) == 0 then
    return {"NOT_FOUND", 0, current_epoch}
end

local now_ms = tonumber(ARGV[1])
local lease_seconds = tonumber(ARGV[2])
local expected_epoch = tonumber(ARGV[3])
local res_ttl_seconds = tonumber(ARGV[4])

local status = redis.call("HGET", res_key, "status") or ""
local res_epoch = tonumber(redis.call("HGET", res_key, "epoch") or "0")
local orig_epoch = tonumber(redis.call("HGET", res_key, "orig_epoch") or tostring(res_epoch))

if status ~= "RESERVED" then
    return {"STATE_CONFLICT", 0, res_epoch}
end
if res_epoch ~= current_epoch then
    return {"EPOCH_MISMATCH", 0, current_epoch}
end
if expected_epoch > 0 and expected_epoch ~= res_epoch and expected_epoch ~= orig_epoch then
    return {"EPOCH_MISMATCH", 0, res_epoch}
end

local new_lease_ms = now_ms + (lease_seconds * 1000)
local existing_lease_ms = tonumber(redis.call("HGET", res_key, "lease_expires_ms") or "0")
if existing_lease_ms > new_lease_ms then
    new_lease_ms = existing_lease_ms
end

redis.call("HSET", res_key, "lease_expires_ms", tostring(new_lease_ms), "updated_ms", tostring(now_ms))
redis.call("EXPIRE", res_key, res_ttl_seconds)
return {"EXTENDED", new_lease_ms, res_epoch}
"""


async def reserve_quota(
    redis_client: Redis | None,
    *,
    request_id: str,
    scopes: list[EffectiveQuotaScopePolicy],
    estimate: TokenEstimate,
    settings: Settings,
    requested_output_tokens: int | None = None,
    clamp_output_tokens: bool = True,
    now: datetime | None = None,
    namespace: str = "quota",
) -> QuotaReservationResult:
    """Atomically check and reserve RPM, TPM, daily, and monthly quotas across all scopes."""
    _validate_safe_id(request_id, "request_id")
    if not scopes:
        raise QuotaAccountingError("At least one resolved quota scope is required.")

    settings.validate_step6_quota_settings()
    if estimate.estimated_input_tokens < 0 or estimate.effective_max_output_tokens < 1:
        raise QuotaAccountingError("Invalid negative or zero token estimate.")

    min_scope_output = min(s.max_output_tokens for s in scopes)
    effective_output_cap = min(min_scope_output, settings.step6_ceiling_max_output_tokens)

    if requested_output_tokens is not None:
        if (
            isinstance(requested_output_tokens, bool)
            or not isinstance(requested_output_tokens, int)
            or requested_output_tokens < 1
        ):
            raise OutputTokenLimitExceededError("requested_output_tokens must be >= 1.")
        if not clamp_output_tokens and requested_output_tokens > effective_output_cap:
            return QuotaReservationResult(
                allowed=False,
                status=QuotaDecisionStatus.OUTPUT_LIMIT_EXCEEDED,
                request_id=request_id,
                rejected_scope=scopes[0].scope_id,
                rejected_dimension="max_output_tokens",
                limit=effective_output_cap,
                used=requested_output_tokens,
                remaining=0,
            )

    if estimate.effective_max_output_tokens > effective_output_cap:
        if not clamp_output_tokens:
            return QuotaReservationResult(
                allowed=False,
                status=QuotaDecisionStatus.OUTPUT_LIMIT_EXCEEDED,
                request_id=request_id,
                rejected_scope=scopes[0].scope_id,
                rejected_dimension="max_output_tokens",
                limit=effective_output_cap,
                used=estimate.effective_max_output_tokens,
                remaining=0,
            )

    clamped_output = min(estimate.effective_max_output_tokens, effective_output_cap)
    reserved_total = estimate.estimated_input_tokens + clamped_output

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    q_day_date, q_month = utc_quota_period(now_utc)
    q_day = q_day_date.isoformat()

    lease_seconds = settings.quota_reservation_lease_seconds
    res_ttl_seconds = max(lease_seconds + 3600, 86400)
    clean_ns = _ns_prefix(namespace)

    keys: list[str] = [
        quota_epoch_key(clean_ns),
        quota_reservation_key(request_id, clean_ns),
        quota_rebuild_active_key(clean_ns),
        quota_rebuild_id_key(clean_ns),
    ]
    args: list[object] = [
        request_id,
        now_ms,
        lease_seconds,
        estimate.estimated_input_tokens,
        clamped_output,
        reserved_total,
        q_day,
        q_month,
        res_ttl_seconds,
        clean_ns,
        len(scopes),
    ]
    for scope in scopes:
        _validate_safe_id(scope.scope_id, "scope_id")
        keys.extend(
            [
                quota_rpm_key(scope.scope_id, clean_ns),
                quota_tpm_key(scope.scope_id, clean_ns),
                quota_tpm_tokens_key(scope.scope_id, clean_ns),
                quota_tpm_sum_key(scope.scope_id, clean_ns),
                quota_daily_key(scope.scope_id, q_day, clean_ns),
                quota_monthly_key(scope.scope_id, q_month, clean_ns),
            ]
        )
        args.extend(
            [
                scope.scope_id,
                scope.rpm_limit,
                scope.tpm_limit,
                scope.daily_token_limit,
                scope.monthly_token_limit,
            ]
        )

    if redis_client is None:
        logger.warning("Redis client uninitialized during quota reservation; failing closed.")
        return QuotaReservationResult(
            allowed=False,
            status=QuotaDecisionStatus.REDIS_UNAVAILABLE,
            request_id=request_id,
        )

    try:
        raw = await redis_client.eval(_RESERVE_QUOTA_LUA, len(keys), *keys, *args)
    except RedisError as exc:
        logger.warning("Redis quota reservation failed (%s); failing closed.", type(exc).__name__)
        return QuotaReservationResult(
            allowed=False,
            status=QuotaDecisionStatus.REDIS_UNAVAILABLE,
            request_id=request_id,
        )

    if not isinstance(raw, (list, tuple)) or len(raw) < 7:
        logger.warning("Unexpected Lua quota reservation payload; failing closed.")
        return QuotaReservationResult(
            allowed=False,
            status=QuotaDecisionStatus.REDIS_UNAVAILABLE,
            request_id=request_id,
        )

    code = str(raw[0])
    rej_scope = str(raw[1])
    rej_dim = str(raw[2])
    lim = int(raw[3])
    used = int(raw[4])
    retry_ms = int(raw[5])
    epoch = int(raw[6])

    if code == "RESERVED":
        return QuotaReservationResult(
            allowed=True,
            status=QuotaDecisionStatus.RESERVED,
            request_id=request_id,
            epoch=epoch,
            reserved_input_tokens=estimate.estimated_input_tokens,
            reserved_output_tokens=clamped_output,
            reserved_total_tokens=reserved_total,
            quota_day=q_day,
            quota_month=q_month,
        )

    if code == "DUPLICATE":
        return QuotaReservationResult(
            allowed=False,
            status=QuotaDecisionStatus.DUPLICATE_REQUEST,
            request_id=request_id,
            epoch=epoch,
        )

    dim_to_status = {
        "rpm": QuotaDecisionStatus.RPM_EXCEEDED,
        "tpm": QuotaDecisionStatus.TPM_EXCEEDED,
        "daily_tokens": QuotaDecisionStatus.DAILY_BUDGET_EXCEEDED,
        "monthly_tokens": QuotaDecisionStatus.MONTHLY_BUDGET_EXCEEDED,
    }
    decision_status = dim_to_status.get(rej_dim, QuotaDecisionStatus.RESERVATION_STATE_CONFLICT)

    if rej_dim == "daily_tokens":
        reset_at = _next_utc_day_reset(now_utc)
        retry_after_seconds = max(1, math.ceil((reset_at - now_utc).total_seconds()))
    elif rej_dim == "monthly_tokens":
        reset_at = _next_utc_month_reset(now_utc)
        retry_after_seconds = max(1, math.ceil((reset_at - now_utc).total_seconds()))
    else:
        retry_after_seconds = max(1, math.ceil(max(1000, retry_ms) / 1000))
        reset_at = now_utc + timedelta(seconds=retry_after_seconds)

    return QuotaReservationResult(
        allowed=False,
        status=decision_status,
        request_id=request_id,
        epoch=epoch,
        quota_day=q_day,
        quota_month=q_month,
        rejected_scope=rej_scope,
        rejected_dimension=rej_dim,
        limit=lim,
        used=used,
        remaining=max(0, lim - used),
        retry_after_seconds=retry_after_seconds,
        reset_at=reset_at,
    )


async def settle_quota(
    redis_client: Redis | None,
    *,
    settlement: QuotaSettlementInput,
    scopes: list[EffectiveQuotaScopePolicy],
    quota_day: str | None = None,
    quota_month: str | None = None,
    now: datetime | None = None,
    namespace: str = "quota",
) -> QuotaSettlementResult:
    """Atomically and idempotently reconcile a reservation against actual billed usage."""
    if not scopes:
        raise QuotaAccountingError("At least one resolved quota scope is required.")

    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    default_day, default_month = utc_quota_period(now_utc)
    clean_ns = _ns_prefix(namespace)

    res_key = quota_reservation_key(settlement.request_id, clean_ns)
    epoch_key = quota_epoch_key(clean_ns)

    if redis_client is None:
        logger.warning("Redis client uninitialized during quota settlement.")
        return QuotaSettlementResult(
            success=False,
            status=QuotaDecisionStatus.REDIS_UNAVAILABLE,
            request_id=settlement.request_id,
        )

    try:
        if quota_day is None or quota_month is None:
            res_meta = await redis_client.hmget(res_key, "quota_day", "quota_month")
            resolved_day = (res_meta[0] if res_meta and res_meta[0] else None) or default_day.isoformat()
            resolved_month = (res_meta[1] if res_meta and res_meta[1] else None) or default_month
        else:
            resolved_day = quota_day
            resolved_month = quota_month

        keys: list[str] = [
            epoch_key,
            res_key,
            quota_rebuild_active_key(clean_ns),
            quota_rebuild_id_key(clean_ns),
        ]
        scope_names: list[str] = []
        for scope in scopes:
            _validate_safe_id(scope.scope_id, "scope_id")
            scope_names.append(scope.scope_id)
            keys.extend(
                [
                    quota_tpm_key(scope.scope_id, clean_ns),
                    quota_tpm_tokens_key(scope.scope_id, clean_ns),
                    quota_tpm_sum_key(scope.scope_id, clean_ns),
                    quota_daily_key(scope.scope_id, resolved_day, clean_ns),
                    quota_monthly_key(scope.scope_id, resolved_month, clean_ns),
                ]
            )

        args: list[object] = [
            settlement.request_id,
            settlement.outcome,
            settlement.actual_billed_total_tokens,
            settlement.expected_epoch,
            now_ms,
            "1" if settlement.allow_expired_recovery else "0",
            resolved_day,
            resolved_month,
            clean_ns,
            len(scopes),
            *scope_names,
        ]
        raw = await redis_client.eval(_SETTLE_QUOTA_LUA, len(keys), *keys, *args)
    except RedisError as exc:
        logger.warning("Redis quota settlement failed (%s).", type(exc).__name__)
        return QuotaSettlementResult(
            success=False,
            status=QuotaDecisionStatus.REDIS_UNAVAILABLE,
            request_id=settlement.request_id,
        )

    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return QuotaSettlementResult(
            success=False,
            status=QuotaDecisionStatus.REDIS_UNAVAILABLE,
            request_id=settlement.request_id,
        )

    code = str(raw[0])
    settled_out = str(raw[1])
    actual_total = int(raw[2])
    epoch = int(raw[3])

    if code == "RECONCILED":
        return QuotaSettlementResult(
            success=True,
            status=QuotaDecisionStatus.RECONCILED,
            request_id=settlement.request_id,
            settled_outcome=settled_out,
            actual_billed_total_tokens=actual_total,
            epoch=epoch,
            idempotent_replay=False,
        )
    if code == "ALREADY_RECONCILED":
        return QuotaSettlementResult(
            success=True,
            status=QuotaDecisionStatus.ALREADY_RECONCILED,
            request_id=settlement.request_id,
            settled_outcome=settled_out,
            actual_billed_total_tokens=actual_total,
            epoch=epoch,
            idempotent_replay=True,
        )
    if code == "MARKED_UNKNOWN":
        return QuotaSettlementResult(
            success=True,
            status=QuotaDecisionStatus.MARKED_UNKNOWN,
            request_id=settlement.request_id,
            settled_outcome="unknown",
            actual_billed_total_tokens=actual_total,
            epoch=epoch,
            idempotent_replay=False,
        )
    if code == "ALREADY_UNKNOWN":
        return QuotaSettlementResult(
            success=True,
            status=QuotaDecisionStatus.ALREADY_UNKNOWN,
            request_id=settlement.request_id,
            settled_outcome="unknown",
            actual_billed_total_tokens=actual_total,
            epoch=epoch,
            idempotent_replay=True,
        )

    return QuotaSettlementResult(
        success=False,
        status=QuotaDecisionStatus.RESERVATION_STATE_CONFLICT,
        request_id=settlement.request_id,
        settled_outcome=settled_out,
        epoch=epoch,
        conflict_reason=code,
    )


async def extend_quota_lease(
    redis_client: Redis | None,
    *,
    request_id: str,
    lease_seconds: int,
    expected_epoch: int = 0,
    now: datetime | None = None,
    namespace: str = "quota",
) -> bool:
    """Extend an active Redis reservation lease while inference/streaming continues."""
    if redis_client is None or lease_seconds < 1:
        return False

    _validate_safe_id(request_id, "request_id")
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    clean_ns = _ns_prefix(namespace)
    res_ttl_seconds = max(int(lease_seconds) + 3600, 86400)
    try:
        raw = await redis_client.eval(
            _EXTEND_LEASE_LUA,
            2,
            quota_epoch_key(clean_ns),
            quota_reservation_key(request_id, clean_ns),
            now_ms,
            int(lease_seconds),
            int(expected_epoch),
            res_ttl_seconds,
        )
    except RedisError as exc:
        logger.warning("Failed extending Redis quota lease for %s (%s).", request_id, type(exc).__name__)
        return False

    return isinstance(raw, (list, tuple)) and len(raw) >= 1 and str(raw[0]) == "EXTENDED"


@dataclass(frozen=True)
class ScopeQuotaSnapshot:
    """Live Redis + policy snapshot for telemetry headers and usage endpoints."""

    scope_id: str
    scope_kind: str
    policy_source: str
    rpm_limit: int
    rpm_used: int
    rpm_remaining: int
    tpm_limit: int
    tpm_used: int
    tpm_remaining: int
    daily_limit: int
    daily_used: int
    daily_remaining: int
    monthly_limit: int
    monthly_used: int
    monthly_remaining: int
    max_output_tokens: int
    quota_day: str
    quota_month: str
    rpm_reset_at: datetime
    tpm_reset_at: datetime
    daily_reset_at: datetime
    monthly_reset_at: datetime
    redis_available: bool = True


async def read_scope_quota_snapshot(
    redis_client: Redis | None,
    *,
    scope: EffectiveQuotaScopePolicy,
    now: datetime | None = None,
    namespace: str = "quota",
) -> ScopeQuotaSnapshot:
    """Read current live RPM/TPM/daily/monthly usage from Redis without mutating counters."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    cutoff_ms = now_ms - 60_000
    q_day_date, q_month = utc_quota_period(now_utc)
    q_day = q_day_date.isoformat()
    clean_ns = _ns_prefix(namespace)
    daily_reset_at = _next_utc_day_reset(now_utc)
    monthly_reset_at = _next_utc_month_reset(now_utc)
    default_window_reset = now_utc + timedelta(seconds=60)

    if redis_client is None:
        return ScopeQuotaSnapshot(
            scope_id=scope.scope_id,
            scope_kind=scope.scope_kind,
            policy_source=scope.policy_source,
            rpm_limit=scope.rpm_limit,
            rpm_used=0,
            rpm_remaining=scope.rpm_limit,
            tpm_limit=scope.tpm_limit,
            tpm_used=0,
            tpm_remaining=scope.tpm_limit,
            daily_limit=scope.daily_token_limit,
            daily_used=0,
            daily_remaining=scope.daily_token_limit,
            monthly_limit=scope.monthly_token_limit,
            monthly_used=0,
            monthly_remaining=scope.monthly_token_limit,
            max_output_tokens=scope.max_output_tokens,
            quota_day=q_day,
            quota_month=q_month,
            rpm_reset_at=default_window_reset,
            tpm_reset_at=default_window_reset,
            daily_reset_at=daily_reset_at,
            monthly_reset_at=monthly_reset_at,
            redis_available=False,
        )

    rpm_k = quota_rpm_key(scope.scope_id, clean_ns)
    tpm_k = quota_tpm_key(scope.scope_id, clean_ns)
    tpm_tok_k = quota_tpm_tokens_key(scope.scope_id, clean_ns)
    daily_k = quota_daily_key(scope.scope_id, q_day, clean_ns)
    monthly_k = quota_monthly_key(scope.scope_id, q_month, clean_ns)

    try:
        active_min = f"({cutoff_ms}"
        async with redis_client.pipeline(transaction=False) as pipe:
            pipe.zrangebyscore(rpm_k, active_min, "+inf", withscores=True)
            pipe.zrangebyscore(tpm_k, active_min, "+inf", withscores=True)
            pipe.hgetall(tpm_tok_k)
            pipe.get(daily_k)
            pipe.get(monthly_k)
            rpm_entries, tpm_entries, tpm_tok_map, daily_raw, monthly_raw = await pipe.execute()

        rpm_used = len(rpm_entries)
        tpm_used = 0
        for member, _score in tpm_entries:
            mem_str = member.decode("utf-8") if isinstance(member, bytes) else str(member)
            tok_val = tpm_tok_map.get(mem_str)
            if tok_val is None and isinstance(member, bytes):
                tok_val = tpm_tok_map.get(member)
            if tok_val is not None:
                tpm_used += max(0, int(tok_val))

        daily_used = max(0, int(daily_raw or 0))
        monthly_used = max(0, int(monthly_raw or 0))

        rpm_reset_at = (
            datetime.fromtimestamp((float(rpm_entries[0][1]) + 60_000) / 1000.0, tz=timezone.utc)
            if rpm_entries
            else default_window_reset
        )
        tpm_reset_at = (
            datetime.fromtimestamp((float(tpm_entries[0][1]) + 60_000) / 1000.0, tz=timezone.utc)
            if tpm_entries
            else default_window_reset
        )
    except RedisError as exc:
        logger.warning("Failed reading Redis quota snapshot for %s (%s).", scope.scope_id, type(exc).__name__)
        return ScopeQuotaSnapshot(
            scope_id=scope.scope_id,
            scope_kind=scope.scope_kind,
            policy_source=scope.policy_source,
            rpm_limit=scope.rpm_limit,
            rpm_used=0,
            rpm_remaining=scope.rpm_limit,
            tpm_limit=scope.tpm_limit,
            tpm_used=0,
            tpm_remaining=scope.tpm_limit,
            daily_limit=scope.daily_token_limit,
            daily_used=0,
            daily_remaining=scope.daily_token_limit,
            monthly_limit=scope.monthly_token_limit,
            monthly_used=0,
            monthly_remaining=scope.monthly_token_limit,
            max_output_tokens=scope.max_output_tokens,
            quota_day=q_day,
            quota_month=q_month,
            rpm_reset_at=default_window_reset,
            tpm_reset_at=default_window_reset,
            daily_reset_at=daily_reset_at,
            monthly_reset_at=monthly_reset_at,
            redis_available=False,
        )

    return ScopeQuotaSnapshot(
        scope_id=scope.scope_id,
        scope_kind=scope.scope_kind,
        policy_source=scope.policy_source,
        rpm_limit=scope.rpm_limit,
        rpm_used=rpm_used,
        rpm_remaining=max(0, scope.rpm_limit - rpm_used),
        tpm_limit=scope.tpm_limit,
        tpm_used=tpm_used,
        tpm_remaining=max(0, scope.tpm_limit - tpm_used),
        daily_limit=scope.daily_token_limit,
        daily_used=daily_used,
        daily_remaining=max(0, scope.daily_token_limit - daily_used),
        monthly_limit=scope.monthly_token_limit,
        monthly_used=monthly_used,
        monthly_remaining=max(0, scope.monthly_token_limit - monthly_used),
        max_output_tokens=scope.max_output_tokens,
        quota_day=q_day,
        quota_month=q_month,
        rpm_reset_at=rpm_reset_at,
        tpm_reset_at=tpm_reset_at,
        daily_reset_at=daily_reset_at,
        monthly_reset_at=monthly_reset_at,
        redis_available=True,
    )


def build_quota_headers_from_snapshots(
    snapshots: list[ScopeQuotaSnapshot],
    *,
    rejected_scope_id: str | None = None,
    retry_after_seconds: int | None = None,
    request_id: str | None = None,
) -> dict[str, str]:
    """Build X-RateLimit-* and X-Quota-* headers using the primary/tightest effective scope."""
    if not snapshots:
        return {}
    chosen = snapshots[0]
    if rejected_scope_id:
        for snap in snapshots:
            if snap.scope_id == rejected_scope_id:
                chosen = snap
                break
    else:
        chosen = min(
            snapshots,
            key=lambda s: (
                s.daily_remaining,
                s.monthly_remaining,
                s.tpm_remaining,
                s.rpm_remaining,
            ),
        )

    headers: dict[str, str] = {
        "X-RateLimit-Scope": chosen.scope_id,
        "X-RateLimit-Limit-RPM": str(chosen.rpm_limit),
        "X-RateLimit-Remaining-RPM": str(chosen.rpm_remaining),
        "X-RateLimit-Limit-TPM": str(chosen.tpm_limit),
        "X-RateLimit-Remaining-TPM": str(chosen.tpm_remaining),
        "X-Quota-Daily-Limit": str(chosen.daily_limit),
        "X-Quota-Daily-Remaining": str(chosen.daily_remaining),
        "X-Quota-Monthly-Limit": str(chosen.monthly_limit),
        "X-Quota-Monthly-Remaining": str(chosen.monthly_remaining),
    }
    if retry_after_seconds is not None:
        headers["Retry-After"] = str(max(1, retry_after_seconds))
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers
