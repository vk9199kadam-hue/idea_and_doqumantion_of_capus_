"""Phase 6.4 durable request lifecycle, transactional outbox, stale lease sweeper, and concurrency-safe Redis rebuild."""

import asyncio
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import uuid
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import write_audit_log
from app.auth.gateway_auth import GatewayCallerContext
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.quotas import (
    InferenceRequest,
    InferenceRequestState,
    QuotaOutboxEvent,
    QuotaOutboxStatus,
    UsageLedgerEvent,
    UsageLedgerOutcome,
    calculate_billed_total_tokens,
    utc_quota_period,
)
from app.redis.client import get_redis_client
from app.services.quota_engine import (
    QuotaDecisionStatus,
    QuotaSettlementInput,
    _ns_prefix,
    quota_daily_key,
    quota_epoch_key,
    quota_monthly_key,
    quota_rebuild_active_key,
    quota_rebuild_id_key,
    quota_rebuild_journal_key,
    quota_rebuild_lock_key,
    quota_rebuild_seq_key,
    quota_reservation_key,
    quota_rpm_key,
    quota_tpm_key,
    quota_tpm_sum_key,
    quota_tpm_tokens_key,
    extend_quota_lease,
    settle_quota,
)
from app.services.quota_policy import EffectiveQuotaScopePolicy
from app.services.metrics import (
    record_quota_reconciliation,
    record_quota_settlement,
    record_quota_worker_iteration,
)

logger = logging.getLogger(__name__)


class DuplicateInferenceRequestError(RuntimeError):
    """Raised when a caller reuses an existing request_id."""


class InferenceLifecycleError(RuntimeError):
    """Raised on invalid inference request lifecycle state transitions or missing records."""


@dataclass(frozen=True)
class RebuildReport:
    """Summary returned by concurrency-safe Redis rebuild from PostgreSQL."""

    executed: bool
    reason: str
    epoch: int
    quota_day: str
    quota_month: str
    scopes_rebuilt: int
    journal_entries_replayed: int
    superseded_outbox_count: int


_BEGIN_REBUILD_LUA = """
local seq_key = KEYS[1]
local active_key = KEYS[2]
local id_key = KEYS[3]
local epoch_key = KEYS[4]

redis.call("SETNX", epoch_key, "1")
local current_epoch = tonumber(redis.call("GET", epoch_key) or "1")
local current_seq = tonumber(redis.call("GET", seq_key) or tostring(current_epoch))
if current_seq < current_epoch then
    current_seq = current_epoch
end
local next_epoch = current_seq + 1
redis.call("SET", seq_key, tostring(next_epoch))
redis.call("SET", id_key, tostring(next_epoch))
redis.call("SET", active_key, "1")
redis.call("EXPIRE", active_key, 300)
redis.call("EXPIRE", id_key, 300)
return {current_epoch, next_epoch}
"""

_RELEASE_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""

# Atomic single-threaded Redis merge of PostgreSQL snapshot shadow keys + concurrent journal + epoch switch.
_FINALIZE_REBUILD_LUA = """
local epoch_key = KEYS[1]
local active_key = KEYS[2]
local id_key = KEYS[3]
local journal_key = KEYS[4]
local snap_all_set = KEYS[5]
local snap_settled_set = KEYS[6]

local target_epoch = tonumber(ARGV[1])
local ns = ARGV[2]
local q_day = ARGV[3]
local q_month = ARGV[4]
local now_ms = tonumber(ARGV[5])
local shadow_prefix = ns .. ":shadow:" .. tostring(target_epoch)
local res_ttl = tonumber(ARGV[6])

local function split_pipe(line)
    local parts = {}
    local start = 1
    while true do
        local pos = string.find(line, "|", start, true)
        if not pos then
            parts[#parts + 1] = string.sub(line, start)
            break
        end
        parts[#parts + 1] = string.sub(line, start, pos - 1)
        start = pos + 1
    end
    return parts
end

-- Helper to touch tracked live/shadow scope set
local tracked_scopes = {}
local scope_map_key = shadow_prefix .. ":scopes"
local existing_scopes = redis.call("SMEMBERS", scope_map_key)
for _, s in ipairs(existing_scopes) do
    tracked_scopes[s] = true
end

local entries = redis.call("LRANGE", journal_key, 0, -1)
local replayed = 0
local cutoff_ms = now_ms - 60000

for _, raw_line in ipairs(entries) do
    replayed = replayed + 1
    local p = split_pipe(raw_line)
    local op = p[1]
    local req_id = p[2]
    local scope_id = p[3]
    local ev_day = p[4]
    local ev_month = p[5]
    tracked_scopes[scope_id] = true

    if op == "reserve" then
        local reserved_total = tonumber(p[6] or "0")
        local ev_ms = tonumber(p[7] or tostring(now_ms))
        local lease_ms = tonumber(p[8] or tostring(now_ms + 300000))
        local res_in = tonumber(p[9] or "0")
        local res_out = tonumber(p[10] or "0")
        local res_k = ns .. ":res:" .. req_id

        if redis.call("SISMEMBER", snap_all_set, req_id) == 0 then
            if ev_day == q_day then
                local sd_k = shadow_prefix .. ":daily:" .. scope_id .. ":" .. q_day
                redis.call("INCRBY", sd_k, reserved_total)
            end
            if ev_month == q_month then
                local sm_k = shadow_prefix .. ":monthly:" .. scope_id .. ":" .. q_month
                redis.call("INCRBY", sm_k, reserved_total)
            end
            if ev_ms > cutoff_ms then
                local s_rpm = shadow_prefix .. ":rpm:" .. scope_id
                local s_tpm = shadow_prefix .. ":tpm:" .. scope_id
                local s_tpm_t = shadow_prefix .. ":tpm_tokens:" .. scope_id
                local s_tpm_s = shadow_prefix .. ":tpm_sum:" .. scope_id
                redis.call("ZADD", s_rpm, ev_ms, req_id)
                redis.call("ZADD", s_tpm, ev_ms, req_id)
                redis.call("HSET", s_tpm_t, req_id, tostring(reserved_total))
                redis.call("INCRBY", s_tpm_s, reserved_total)
            end
            if redis.call("EXISTS", res_k) == 0 then
                redis.call(
                    "HSET", res_k,
                    "status", "RESERVED",
                    "epoch", tostring(target_epoch),
                    "orig_epoch", tostring(target_epoch),
                    "reserved_input", tostring(res_in),
                    "reserved_output", tostring(res_out),
                    "reserved_total", tostring(reserved_total),
                    "quota_day", ev_day,
                    "quota_month", ev_month,
                    "reserved_ms", tostring(ev_ms),
                    "lease_expires_ms", tostring(lease_ms),
                    "settled_outcome", "",
                    "actual_total", "0"
                )
                redis.call("EXPIRE", res_k, res_ttl)
            end
        end
        if redis.call("EXISTS", res_k) == 1 then
            redis.call("HSETNX", res_k, "orig_epoch", tostring(redis.call("HGET", res_k, "epoch") or tostring(target_epoch)))
            redis.call("HSET", res_k, "epoch", tostring(target_epoch))
        end

    elseif op == "settle" then
        local delta = tonumber(p[6] or "0")
        local actual_total = tonumber(p[7] or "0")
        local outcome = p[9] or "completed"

        if redis.call("SISMEMBER", snap_settled_set, req_id) == 0 then
            if ev_day == q_day then
                local sd_k = shadow_prefix .. ":daily:" .. scope_id .. ":" .. q_day
                local cur_d = tonumber(redis.call("GET", sd_k) or "0")
                local new_d = cur_d + delta
                if new_d < 0 then new_d = 0 end
                redis.call("SET", sd_k, tostring(new_d))
            end
            if ev_month == q_month then
                local sm_k = shadow_prefix .. ":monthly:" .. scope_id .. ":" .. q_month
                local cur_m = tonumber(redis.call("GET", sm_k) or "0")
                local new_m = cur_m + delta
                if new_m < 0 then new_m = 0 end
                redis.call("SET", sm_k, tostring(new_m))
            end
            local s_tpm = shadow_prefix .. ":tpm:" .. scope_id
            local s_tpm_t = shadow_prefix .. ":tpm_tokens:" .. scope_id
            local s_tpm_s = shadow_prefix .. ":tpm_sum:" .. scope_id
            if redis.call("ZSCORE", s_tpm, req_id) then
                local prev_w = tonumber(redis.call("HGET", s_tpm_t, req_id) or "0")
                local tpm_d = actual_total - prev_w
                local cur_ts = tonumber(redis.call("GET", s_tpm_s) or "0") + tpm_d
                if cur_ts < 0 then cur_ts = 0 end
                redis.call("SET", s_tpm_s, tostring(cur_ts))
                if outcome == "failed_refund" then
                    redis.call("ZREM", s_tpm, req_id)
                    redis.call("HDEL", s_tpm_t, req_id)
                else
                    redis.call("HSET", s_tpm_t, req_id, tostring(actual_total))
                end
            end
        end
    end
end

-- Update epoch on all tracked live in-flight reservation keys from snapshot
local snap_res_keys = redis.call("SMEMBERS", shadow_prefix .. ":res_ids")
for _, rid in ipairs(snap_res_keys) do
    local rk = ns .. ":res:" .. rid
    if redis.call("EXISTS", rk) == 1 then
        redis.call("HSETNX", rk, "orig_epoch", tostring(redis.call("HGET", rk, "epoch") or tostring(target_epoch)))
        redis.call("HSET", rk, "epoch", tostring(target_epoch))
    end
end

-- Atomically replace live counters for all tracked scopes
local activated = 0
for scope_id, _ in pairs(tracked_scopes) do
    activated = activated + 1
    local sd_k = shadow_prefix .. ":daily:" .. scope_id .. ":" .. q_day
    local ld_k = ns .. ":daily:" .. scope_id .. ":" .. q_day
    local d_val = tonumber(redis.call("GET", sd_k) or "0")
    redis.call("SET", ld_k, tostring(d_val))
    redis.call("EXPIRE", ld_k, 172800)

    local sm_k = shadow_prefix .. ":monthly:" .. scope_id .. ":" .. q_month
    local lm_k = ns .. ":monthly:" .. scope_id .. ":" .. q_month
    local m_val = tonumber(redis.call("GET", sm_k) or "0")
    redis.call("SET", lm_k, tostring(m_val))
    redis.call("EXPIRE", lm_k, 3024000)

    local s_rpm = shadow_prefix .. ":rpm:" .. scope_id
    local l_rpm = ns .. ":rpm:" .. scope_id
    redis.call("DEL", l_rpm)
    local rpm_pairs = redis.call("ZRANGE", s_rpm, 0, -1, "WITHSCORES")
    for idx = 1, #rpm_pairs, 2 do
        redis.call("ZADD", l_rpm, rpm_pairs[idx + 1], rpm_pairs[idx])
    end
    if #rpm_pairs > 0 then
        redis.call("EXPIRE", l_rpm, 120)
    end

    local s_tpm = shadow_prefix .. ":tpm:" .. scope_id
    local l_tpm = ns .. ":tpm:" .. scope_id
    local s_tpm_t = shadow_prefix .. ":tpm_tokens:" .. scope_id
    local l_tpm_t = ns .. ":tpm_tokens:" .. scope_id
    local s_tpm_s = shadow_prefix .. ":tpm_sum:" .. scope_id
    local l_tpm_s = ns .. ":tpm_sum:" .. scope_id
    redis.call("DEL", l_tpm, l_tpm_t)
    local tpm_pairs = redis.call("ZRANGE", s_tpm, 0, -1, "WITHSCORES")
    for idx = 1, #tpm_pairs, 2 do
        redis.call("ZADD", l_tpm, tpm_pairs[idx + 1], tpm_pairs[idx])
    end
    local tok_pairs = redis.call("HGETALL", s_tpm_t)
    for idx = 1, #tok_pairs, 2 do
        redis.call("HSET", l_tpm_t, tok_pairs[idx], tok_pairs[idx + 1])
    end
    local t_sum = tonumber(redis.call("GET", s_tpm_s) or "0")
    redis.call("SET", l_tpm_s, tostring(t_sum))
    redis.call("EXPIRE", l_tpm, 120)
    redis.call("EXPIRE", l_tpm_t, 120)
    redis.call("EXPIRE", l_tpm_s, 120)
end

-- Activate versioned epoch and close rebuild journal window atomically
redis.call("SET", epoch_key, tostring(target_epoch))
redis.call("SET", active_key, "0")
redis.call("DEL", id_key, journal_key, snap_all_set, snap_settled_set, scope_map_key, shadow_prefix .. ":res_ids")

-- Clean shadow keys
for scope_id, _ in pairs(tracked_scopes) do
    redis.call(
        "DEL",
        shadow_prefix .. ":daily:" .. scope_id .. ":" .. q_day,
        shadow_prefix .. ":monthly:" .. scope_id .. ":" .. q_month,
        shadow_prefix .. ":rpm:" .. scope_id,
        shadow_prefix .. ":tpm:" .. scope_id,
        shadow_prefix .. ":tpm_tokens:" .. scope_id,
        shadow_prefix .. ":tpm_sum:" .. scope_id
    )
end

local final_epoch = tonumber(redis.call("GET", epoch_key) or "0")
return {final_epoch, replayed, activated}
"""


def _scope_ids_for_attribution(
    *,
    auth_method: str,
    user_id: uuid.UUID | None,
    api_key_id: uuid.UUID | None,
) -> list[str]:
    if auth_method == "api_key_tier1" and api_key_id is not None:
        return [f"key:{api_key_id}"]
    if auth_method == "api_key_tier2" and api_key_id is not None and user_id is not None:
        return [f"key:{api_key_id}", f"user:{user_id}"]
    if auth_method == "jwt" and user_id is not None:
        return [f"user:{user_id}"]
    return []


def _scopes_from_payload(payload: dict) -> list[EffectiveQuotaScopePolicy]:
    raw_scopes = payload.get("scopes") or []
    scopes: list[EffectiveQuotaScopePolicy] = []
    for item in raw_scopes:
        if isinstance(item, dict) and item.get("scope_id"):
            scopes.append(
                EffectiveQuotaScopePolicy(
                    scope_id=str(item["scope_id"]),
                    scope_kind=str(item.get("scope_kind") or "user"),
                    policy_source="outbox_payload",
                    rpm_limit=int(item.get("rpm_limit") or 1),
                    tpm_limit=int(item.get("tpm_limit") or 1),
                    daily_token_limit=int(item.get("daily_token_limit") or 1),
                    monthly_token_limit=int(item.get("monthly_token_limit") or 1),
                    max_output_tokens=int(item.get("max_output_tokens") or 1),
                )
            )
    return scopes


async def create_inference_request(
    db: AsyncSession,
    *,
    request_id: str,
    caller: GatewayCallerContext,
    model: str,
    reserved_input_tokens: int,
    reserved_output_tokens: int,
) -> InferenceRequest:
    """Create initial durable CREATED inference_requests row; raise DuplicateInferenceRequestError on conflict."""
    row = InferenceRequest(
        request_id=request_id,
        caller_kind=caller.caller_kind,
        auth_method=caller.auth_method,
        user_id=caller.user.id if caller.user is not None and caller.auth_method in {"jwt", "api_key_tier2"} else None,
        api_key_id=caller.api_key.id if caller.api_key is not None else None,
        service_name=caller.service_name if caller.auth_method == "api_key_tier1" else None,
        model=model,
        status=InferenceRequestState.CREATED.value,
        reserved_input_tokens=reserved_input_tokens,
        reserved_output_tokens=reserved_output_tokens,
        reserved_total_tokens=reserved_input_tokens + reserved_output_tokens,
    )
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError as exc:
        raise DuplicateInferenceRequestError(
            f"Duplicate request_id '{request_id}' is not permitted."
        ) from exc
    await db.commit()
    await db.refresh(row)
    return row


async def mark_request_rejected_quota(
    db: AsyncSession,
    *,
    request_id: str,
    error_type: str,
    now: datetime | None = None,
) -> None:
    """Transition CREATED -> REJECTED_QUOTA cleanly in PostgreSQL."""
    ts = now or datetime.now(timezone.utc)
    row = (
        await db.execute(
            select(InferenceRequest)
            .where(InferenceRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise InferenceLifecycleError(f"InferenceRequest '{request_id}' not found.")
    row.status = InferenceRequestState.REJECTED_QUOTA.value
    row.error_type = error_type[:64]
    row.completed_at = ts
    await db.commit()


async def mark_request_reserved(
    db: AsyncSession,
    *,
    request_id: str,
    lease_seconds: int,
    now: datetime | None = None,
) -> InferenceRequest:
    """Transition CREATED -> RESERVED and stamp lease expiration timestamp."""
    ts = now or datetime.now(timezone.utc)
    row = (
        await db.execute(
            select(InferenceRequest)
            .where(InferenceRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise InferenceLifecycleError(f"InferenceRequest '{request_id}' not found.")
    row.status = InferenceRequestState.RESERVED.value
    row.reserved_at = ts
    row.lease_expires_at = ts + timedelta(seconds=lease_seconds)
    await db.commit()
    await db.refresh(row)
    return row


async def mark_request_inference_running(
    db: AsyncSession,
    *,
    request_id: str,
    lease_seconds: int,
    now: datetime | None = None,
) -> InferenceRequest:
    """Transition RESERVED -> INFERENCE_RUNNING immediately before upstream call."""
    ts = now or datetime.now(timezone.utc)
    row = (
        await db.execute(
            select(InferenceRequest)
            .where(InferenceRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise InferenceLifecycleError(f"InferenceRequest '{request_id}' not found.")
    row.status = InferenceRequestState.INFERENCE_RUNNING.value
    row.inference_started_at = ts
    row.lease_expires_at = ts + timedelta(seconds=lease_seconds)
    await db.commit()
    await db.refresh(row)
    return row


async def extend_reservation_lease(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    request_id: str,
    lease_seconds: int,
    expected_epoch: int = 0,
    namespace: str = "quota",
    now: datetime | None = None,
) -> bool:
    """Atomically extend DB + Redis reservation lease only while request remains active."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    new_expires = ts + timedelta(seconds=lease_seconds)
    row = (
        await db.execute(
            select(InferenceRequest)
            .where(InferenceRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or row.status not in {
        InferenceRequestState.CREATED.value,
        InferenceRequestState.RESERVED.value,
        InferenceRequestState.INFERENCE_RUNNING.value,
    }:
        await db.rollback()
        return False

    if row.lease_expires_at is None or row.lease_expires_at < new_expires:
        row.lease_expires_at = new_expires
    await db.commit()

    if redis_client is not None:
        return await extend_quota_lease(
            redis_client,
            request_id=request_id,
            lease_seconds=lease_seconds,
            expected_epoch=expected_epoch,
            now=ts,
            namespace=namespace,
        )
    return True


async def settle_completed_request_transactionally(
    db: AsyncSession,
    *,
    request_id: str,
    actual_input_tokens: int,
    actual_output_tokens: int,
    actual_reasoning_tokens: int,
    reservation_epoch: int,
    scopes: list[EffectiveQuotaScopePolicy],
    quota_day: str,
    quota_month: str,
    allow_expired_recovery: bool = True,
    now: datetime | None = None,
) -> tuple[InferenceRequest, UsageLedgerEvent, QuotaOutboxEvent, bool]:
    """Commit COMPLETED state, append-only usage_ledger_events, and quota_outbox_events in one transaction."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    billed_total = calculate_billed_total_tokens(actual_input_tokens, actual_output_tokens)

    row = (
        await db.execute(
            select(InferenceRequest)
            .where(InferenceRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise InferenceLifecycleError(f"InferenceRequest '{request_id}' not found.")

    existing_ledger = (
        await db.execute(
            select(UsageLedgerEvent).where(UsageLedgerEvent.request_id == request_id)
        )
    ).scalar_one_or_none()
    if existing_ledger is not None:
        existing_outbox = (
            await db.execute(
                select(QuotaOutboxEvent)
                .where(QuotaOutboxEvent.request_id == request_id)
                .order_by(QuotaOutboxEvent.created_at.asc())
                .limit(1)
            )
        ).scalars().first()
        if existing_outbox is None:
            raise InferenceLifecycleError(
                f"UsageLedgerEvent exists for request '{request_id}' without a QuotaOutboxEvent."
            )
        return row, existing_ledger, existing_outbox, True

    previous_status = row.status
    effective_allow_expired_recovery = bool(
        allow_expired_recovery or previous_status == InferenceRequestState.UNKNOWN.value
    )
    row.status = InferenceRequestState.COMPLETED.value
    row.actual_input_tokens = actual_input_tokens
    row.actual_output_tokens = actual_output_tokens
    row.actual_reasoning_tokens = actual_reasoning_tokens
    row.actual_total_tokens = billed_total
    row.completed_at = ts

    q_day_date = datetime.strptime(quota_day, "%Y-%m-%d").date()
    ledger = UsageLedgerEvent(
        request_id=row.request_id,
        inference_request_id=row.id,
        caller_kind=row.caller_kind,
        auth_method=row.auth_method,
        user_id=row.user_id,
        api_key_id=row.api_key_id,
        service_name=row.service_name,
        model=row.model,
        outcome=UsageLedgerOutcome.COMPLETED.value,
        input_tokens=actual_input_tokens,
        output_tokens=actual_output_tokens,
        reasoning_tokens=actual_reasoning_tokens,
        total_tokens=billed_total,
        quota_day=q_day_date,
        quota_month=quota_month,
        metadata_json={
            "epoch": reservation_epoch,
            "recovered_from_unknown": previous_status == InferenceRequestState.UNKNOWN.value,
        },
    )
    outbox = QuotaOutboxEvent(
        request_id=row.request_id,
        event_type="usage_settlement",
        status=QuotaOutboxStatus.PENDING.value,
        payload={
            "request_id": row.request_id,
            "outcome": "completed",
            "actual_input_tokens": actual_input_tokens,
            "actual_output_tokens": actual_output_tokens,
            "actual_reasoning_tokens": actual_reasoning_tokens,
            "actual_total_tokens": billed_total,
            "reserved_total_tokens": int(row.reserved_total_tokens),
            "quota_day": quota_day,
            "quota_month": quota_month,
            "epoch": reservation_epoch,
            "allow_expired_recovery": effective_allow_expired_recovery,
            "scopes": [
                {
                    "scope_id": s.scope_id,
                    "scope_kind": s.scope_kind,
                    "rpm_limit": s.rpm_limit,
                    "tpm_limit": s.tpm_limit,
                    "daily_token_limit": s.daily_token_limit,
                    "monthly_token_limit": s.monthly_token_limit,
                    "max_output_tokens": s.max_output_tokens,
                }
                for s in scopes
            ],
        },
    )
    db.add(ledger)
    db.add(outbox)
    await db.commit()
    await db.refresh(row)
    await db.refresh(ledger)
    await db.refresh(outbox)
    return row, ledger, outbox, False


async def settle_zero_token_failure_transactionally(
    db: AsyncSession,
    *,
    request_id: str,
    error_type: str,
    reservation_epoch: int,
    scopes: list[EffectiveQuotaScopePolicy],
    quota_day: str,
    quota_month: str,
    allow_expired_recovery: bool = False,
    now: datetime | None = None,
) -> tuple[InferenceRequest, UsageLedgerEvent, QuotaOutboxEvent, bool]:
    """Commit confirmed zero-token FAILED state, 0-token ledger event, and refund outbox event atomically."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    row = (
        await db.execute(
            select(InferenceRequest)
            .where(InferenceRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise InferenceLifecycleError(f"InferenceRequest '{request_id}' not found.")

    existing_ledger = (
        await db.execute(
            select(UsageLedgerEvent).where(UsageLedgerEvent.request_id == request_id)
        )
    ).scalar_one_or_none()
    if existing_ledger is not None:
        existing_outbox = (
            await db.execute(
                select(QuotaOutboxEvent)
                .where(QuotaOutboxEvent.request_id == request_id)
                .order_by(QuotaOutboxEvent.created_at.asc())
                .limit(1)
            )
        ).scalars().first()
        if existing_outbox is None:
            raise InferenceLifecycleError(
                f"UsageLedgerEvent exists for request '{request_id}' without a QuotaOutboxEvent."
            )
        return row, existing_ledger, existing_outbox, True

    row.status = InferenceRequestState.FAILED.value
    row.actual_input_tokens = 0
    row.actual_output_tokens = 0
    row.actual_reasoning_tokens = 0
    row.actual_total_tokens = 0
    row.error_type = error_type[:64]
    row.completed_at = ts

    q_day_date = datetime.strptime(quota_day, "%Y-%m-%d").date()
    ledger = UsageLedgerEvent(
        request_id=row.request_id,
        inference_request_id=row.id,
        caller_kind=row.caller_kind,
        auth_method=row.auth_method,
        user_id=row.user_id,
        api_key_id=row.api_key_id,
        service_name=row.service_name,
        model=row.model,
        outcome=UsageLedgerOutcome.FAILED.value,
        input_tokens=0,
        output_tokens=0,
        reasoning_tokens=0,
        total_tokens=0,
        quota_day=q_day_date,
        quota_month=quota_month,
        metadata_json={"epoch": reservation_epoch, "error_type": error_type[:64]},
    )
    outbox = QuotaOutboxEvent(
        request_id=row.request_id,
        event_type="zero_token_refund",
        status=QuotaOutboxStatus.PENDING.value,
        payload={
            "request_id": row.request_id,
            "outcome": "failed_refund",
            "actual_input_tokens": 0,
            "actual_output_tokens": 0,
            "actual_reasoning_tokens": 0,
            "actual_total_tokens": 0,
            "reserved_total_tokens": int(row.reserved_total_tokens),
            "quota_day": quota_day,
            "quota_month": quota_month,
            "epoch": reservation_epoch,
            "allow_expired_recovery": allow_expired_recovery,
            "scopes": [
                {
                    "scope_id": s.scope_id,
                    "scope_kind": s.scope_kind,
                    "rpm_limit": s.rpm_limit,
                    "tpm_limit": s.tpm_limit,
                    "daily_token_limit": s.daily_token_limit,
                    "monthly_token_limit": s.monthly_token_limit,
                    "max_output_tokens": s.max_output_tokens,
                }
                for s in scopes
            ],
        },
    )
    db.add(ledger)
    db.add(outbox)
    await db.commit()
    await db.refresh(row)
    await db.refresh(ledger)
    await db.refresh(outbox)
    return row, ledger, outbox, False


async def mark_request_unknown_transactionally(
    db: AsyncSession,
    *,
    request_id: str,
    error_type: str,
    client_ip: str | None = None,
    now: datetime | None = None,
) -> InferenceRequest:
    """Transition ambiguous post-transmission failure to UNKNOWN without refunding reservation."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    row = (
        await db.execute(
            select(InferenceRequest)
            .where(InferenceRequest.request_id == request_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None:
        raise InferenceLifecycleError(f"InferenceRequest '{request_id}' not found.")

    if row.status == InferenceRequestState.UNKNOWN.value:
        return row

    row.status = InferenceRequestState.UNKNOWN.value
    row.error_type = error_type[:64]
    row.completed_at = ts

    await write_audit_log(
        db,
        event_type="quota_unknown_request_detected",
        outcome="failure",
        actor_user_id=row.user_id,
        target_user_id=row.user_id,
        ip_address=client_ip,
        request_id=row.request_id,
        details={
            "auth_method": row.auth_method,
            "model": row.model,
            "reserved_total_tokens": int(row.reserved_total_tokens),
            "error_type": error_type[:64],
            "service_name": row.service_name,
            "api_key_id": str(row.api_key_id) if row.api_key_id else None,
        },
    )
    await db.commit()
    await db.refresh(row)
    return row


async def apply_outbox_event_to_redis(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    outbox: QuotaOutboxEvent,
    settings: Settings,
    namespace: str = "quota",
    now: datetime | None = None,
) -> bool:
    """Apply one transactional outbox settlement/refund to Redis idempotently; updates outbox state."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    payload = outbox.payload or {}
    scopes = _scopes_from_payload(payload)
    if not scopes:
        outbox.status = QuotaOutboxStatus.DEAD_LETTER.value
        outbox.last_error_type = "missing_scopes_in_payload"
        await db.commit()
        return False

    outcome = str(payload.get("outcome") or "")
    actual_in = int(payload.get("actual_input_tokens") or 0)
    actual_out = int(payload.get("actual_output_tokens") or 0)
    actual_reason = int(payload.get("actual_reasoning_tokens") or 0)
    actual_tot = int(payload.get("actual_total_tokens") or 0)
    expected_epoch = int(payload.get("epoch") or 0)
    allow_expired = bool(payload.get("allow_expired_recovery", False))
    q_day = str(payload.get("quota_day") or "") or None
    q_month = str(payload.get("quota_month") or "") or None

    res = await settle_quota(
        redis_client,
        settlement=QuotaSettlementInput(
            request_id=outbox.request_id,
            outcome=outcome,
            actual_input_tokens=actual_in,
            actual_output_tokens=actual_out,
            actual_reasoning_tokens=actual_reason,
            actual_billed_total_tokens=actual_tot,
            expected_epoch=expected_epoch,
            allow_expired_recovery=allow_expired,
        ),
        scopes=scopes,
        quota_day=q_day,
        quota_month=q_month,
        now=ts,
        namespace=namespace,
    )

    if res.success:
        outbox.status = QuotaOutboxStatus.PUBLISHED.value
        outbox.published_at = ts
        outbox.last_error_type = None
        await db.commit()
        return True

    # Handle outbox failures cleanly without losing retry attempts
    outbox.attempt_count = int(outbox.attempt_count) + 1
    outbox.last_error_type = (res.conflict_reason or res.status.value)[:64]

    if res.status == QuotaDecisionStatus.RESERVATION_STATE_CONFLICT and res.conflict_reason in {
        "NOT_FOUND",
        "EPOCH_MISMATCH",
    }:
        # Check if request already exists in immutable ledger and Redis has progressed to a newer epoch;
        # still keep retry backoff or move to dead_letter after max attempts cleanly rather than guessing!
        pass

    if outbox.attempt_count >= settings.quota_outbox_max_attempts:
        outbox.status = QuotaOutboxStatus.DEAD_LETTER.value
        outbox.next_retry_at = None
    else:
        backoff = min(
            settings.quota_outbox_retry_max_seconds,
            settings.quota_outbox_retry_base_seconds * (2 ** max(0, outbox.attempt_count - 1)),
        )
        outbox.next_retry_at = ts + timedelta(seconds=backoff)

    await db.commit()
    return False


async def process_pending_outbox_batch(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    settings: Settings,
    namespace: str = "quota",
    now: datetime | None = None,
) -> dict[str, int]:
    """Safely claim and process pending quota_outbox_events using FOR UPDATE SKIP LOCKED."""
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stmt = (
        select(QuotaOutboxEvent)
        .where(
            QuotaOutboxEvent.status == QuotaOutboxStatus.PENDING.value,
            (QuotaOutboxEvent.next_retry_at.is_(None)) | (QuotaOutboxEvent.next_retry_at <= ts),
        )
        .order_by(QuotaOutboxEvent.created_at.asc())
        .limit(settings.quota_outbox_batch_size)
        .with_for_update(skip_locked=True)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    stats = {"claimed": len(rows), "published": 0, "retried": 0, "dead_letter": 0}
    if not rows:
        await db.commit()
        return stats

    for outbox in rows:
        payload = outbox.payload or {}
        scopes = _scopes_from_payload(payload)
        if not scopes:
            outbox.status = QuotaOutboxStatus.DEAD_LETTER.value
            outbox.last_error_type = "missing_scopes_in_payload"
            stats["dead_letter"] += 1
            continue

        outcome = str(payload.get("outcome") or "")
        actual_in = int(payload.get("actual_input_tokens") or 0)
        actual_out = int(payload.get("actual_output_tokens") or 0)
        actual_reason = int(payload.get("actual_reasoning_tokens") or 0)
        actual_tot = int(payload.get("actual_total_tokens") or 0)
        expected_epoch = int(payload.get("epoch") or 0)
        allow_expired = bool(payload.get("allow_expired_recovery", False))
        q_day = str(payload.get("quota_day") or "") or None
        q_month = str(payload.get("quota_month") or "") or None

        res = await settle_quota(
            redis_client,
            settlement=QuotaSettlementInput(
                request_id=outbox.request_id,
                outcome=outcome,
                actual_input_tokens=actual_in,
                actual_output_tokens=actual_out,
                actual_reasoning_tokens=actual_reason,
                actual_billed_total_tokens=actual_tot,
                expected_epoch=expected_epoch,
                allow_expired_recovery=allow_expired,
            ),
            scopes=scopes,
            quota_day=q_day,
            quota_month=q_month,
            now=ts,
            namespace=namespace,
        )
        if res.success:
            outbox.status = QuotaOutboxStatus.PUBLISHED.value
            outbox.published_at = ts
            outbox.last_error_type = None
            stats["published"] += 1
            record_quota_settlement(settlement_type="outbox_retry", outcome="success")
        else:
            outbox.attempt_count = int(outbox.attempt_count) + 1
            outbox.last_error_type = (res.conflict_reason or res.status.value)[:64]
            if outbox.attempt_count >= settings.quota_outbox_max_attempts:
                outbox.status = QuotaOutboxStatus.DEAD_LETTER.value
                outbox.next_retry_at = None
                stats["dead_letter"] += 1
                record_quota_settlement(settlement_type="outbox_retry", outcome="dead_letter")
            else:
                backoff = min(
                    settings.quota_outbox_retry_max_seconds,
                    settings.quota_outbox_retry_base_seconds * (2 ** max(0, outbox.attempt_count - 1)),
                )
                outbox.next_retry_at = ts + timedelta(seconds=backoff)
                stats["retried"] += 1
                record_quota_settlement(settlement_type="outbox_retry", outcome="retried")

    await db.commit()
    return stats


async def sweep_stale_inference_requests(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    settings: Settings,
    namespace: str = "quota",
    now: datetime | None = None,
) -> dict[str, int]:
    """Sweep expired RESERVED/INFERENCE_RUNNING leases deterministically and safely.

    - Expired RESERVED (inference_started_at IS NULL): confirmed zero-token pre-inference abandonment -> FAILED + refund outbox.
    - Expired INFERENCE_RUNNING: ambiguous post-transmission state -> UNKNOWN (retains reservation, never auto-refunds).
    """
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stmt = (
        select(InferenceRequest)
        .where(
            InferenceRequest.status.in_(
                [InferenceRequestState.RESERVED.value, InferenceRequestState.INFERENCE_RUNNING.value]
            ),
            InferenceRequest.lease_expires_at.is_not(None),
            InferenceRequest.lease_expires_at < ts,
        )
        .order_by(InferenceRequest.lease_expires_at.asc())
        .limit(settings.quota_outbox_batch_size)
        .with_for_update(skip_locked=True)
    )
    stale_rows = list((await db.execute(stmt)).scalars().all())
    summary = {"swept": len(stale_rows), "refunded_pre_inference": 0, "marked_unknown": 0}
    if not stale_rows:
        await db.commit()
        return summary

    # Determine current Redis epoch (if reachable) for safe refund outbox metadata
    current_epoch = 1
    if redis_client is not None:
        try:
            raw_ep = await redis_client.get(quota_epoch_key(namespace))
            if raw_ep:
                current_epoch = int(raw_ep)
        except RedisError:
            pass

    for row in stale_rows:
        scope_ids = _scope_ids_for_attribution(
            auth_method=row.auth_method, user_id=row.user_id, api_key_id=row.api_key_id
        )
        q_day_date, q_month = utc_quota_period(row.reserved_at or row.created_at)
        q_day = q_day_date.isoformat()

        if (
            row.status == InferenceRequestState.RESERVED.value
            and row.inference_started_at is None
        ):
            # Confirmed pre-inference lease expiry: safe zero-token refund
            row.status = InferenceRequestState.FAILED.value
            row.actual_input_tokens = 0
            row.actual_output_tokens = 0
            row.actual_reasoning_tokens = 0
            row.actual_total_tokens = 0
            row.error_type = "pre_inference_lease_expired"
            row.completed_at = ts

            existing_ledger = (
                await db.execute(
                    select(UsageLedgerEvent).where(UsageLedgerEvent.request_id == row.request_id)
                )
            ).scalar_one_or_none()
            if existing_ledger is None:
                db.add(
                    UsageLedgerEvent(
                        request_id=row.request_id,
                        inference_request_id=row.id,
                        caller_kind=row.caller_kind,
                        auth_method=row.auth_method,
                        user_id=row.user_id,
                        api_key_id=row.api_key_id,
                        service_name=row.service_name,
                        model=row.model,
                        outcome=UsageLedgerOutcome.FAILED.value,
                        input_tokens=0,
                        output_tokens=0,
                        reasoning_tokens=0,
                        total_tokens=0,
                        quota_day=q_day_date,
                        quota_month=q_month,
                        metadata_json={"epoch": current_epoch, "sweeper": True},
                    )
                )
                db.add(
                    QuotaOutboxEvent(
                        request_id=row.request_id,
                        event_type="zero_token_refund",
                        status=QuotaOutboxStatus.PENDING.value,
                        payload={
                            "request_id": row.request_id,
                            "outcome": "failed_refund",
                            "actual_input_tokens": 0,
                            "actual_output_tokens": 0,
                            "actual_reasoning_tokens": 0,
                            "actual_total_tokens": 0,
                            "reserved_total_tokens": int(row.reserved_total_tokens),
                            "quota_day": q_day,
                            "quota_month": q_month,
                            "epoch": current_epoch,
                            "allow_expired_recovery": True,
                            "scopes": [{"scope_id": sid} for sid in scope_ids],
                        },
                    )
                )
            summary["refunded_pre_inference"] += 1
            record_quota_settlement(settlement_type="stale_pre_inference", outcome="success")
        else:
            # Ambiguous post-transmission worker/timeout expiry -> UNKNOWN (never auto-refund!)
            row.status = InferenceRequestState.UNKNOWN.value
            row.error_type = "worker_lease_expired"
            row.completed_at = ts
            await write_audit_log(
                db,
                event_type="quota_unknown_request_detected",
                outcome="failure",
                actor_user_id=row.user_id,
                target_user_id=row.user_id,
                request_id=row.request_id,
                details={
                    "reason": "worker_lease_expired",
                    "model": row.model,
                    "reserved_total_tokens": int(row.reserved_total_tokens),
                    "auth_method": row.auth_method,
                    "service_name": row.service_name,
                },
            )
            if redis_client is not None and scope_ids:
                with suppress(RedisError):
                    scopes_objs = [
                        EffectiveQuotaScopePolicy(
                            scope_id=sid,
                            scope_kind="service" if sid.startswith("key:") else "user",
                            policy_source="sweeper",
                            rpm_limit=1,
                            tpm_limit=1,
                            daily_token_limit=1,
                            monthly_token_limit=1,
                            max_output_tokens=1,
                        )
                        for sid in scope_ids
                    ]
                    await settle_quota(
                        redis_client,
                        settlement=QuotaSettlementInput(
                            request_id=row.request_id,
                            outcome="unknown",
                            expected_epoch=0,
                        ),
                        scopes=scopes_objs,
                        quota_day=q_day,
                        quota_month=q_month,
                        now=ts,
                        namespace=namespace,
                    )
            summary["marked_unknown"] += 1
            record_quota_settlement(settlement_type="stale_post_inference", outcome="success")

    await db.commit()
    return summary


async def rebuild_redis_quotas_from_postgres(
    db: AsyncSession,
    redis_client: Redis | None,
    *,
    settings: Settings,
    actor_user_id: uuid.UUID | None = None,
    client_ip: str | None = None,
    namespace: str = "quota",
    now: datetime | None = None,
) -> RebuildReport:
    """Concurrency-safe, versioned-epoch Redis quota rebuild from PostgreSQL source of truth.

    Strategy:
    1. Acquire distributed Redis lock with unique owner token.
    2. Increment versioned rebuild epoch & activate live concurrent mutation journal.
    3. Read consistent PostgreSQL usage_ledger_events + in-flight/UNKNOWN inference_requests snapshot.
    4. Populate versioned shadow keyspace, then atomically merge post-snapshot journal entries,
       swap counters into live keys, verify final epoch == target_epoch, and mark superseded outbox rows.
    """
    ts = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    q_day_date, q_month = utc_quota_period(ts)
    q_day = q_day_date.isoformat()
    clean_ns = _ns_prefix(namespace)

    if redis_client is None:
        record_quota_reconciliation(result="redis_unavailable")
        return RebuildReport(
            executed=False,
            reason="redis_unavailable",
            epoch=0,
            quota_day=q_day,
            quota_month=q_month,
            scopes_rebuilt=0,
            journal_entries_replayed=0,
            superseded_outbox_count=0,
        )

    lock_key = quota_rebuild_lock_key(clean_ns)
    lock_token = str(uuid.uuid4())
    lock_ttl_ms = int(settings.quota_redis_reconcile_lock_ttl_seconds) * 1000

    try:
        acquired = await redis_client.set(lock_key, lock_token, nx=True, px=lock_ttl_ms)
        if not acquired:
            record_quota_reconciliation(result="skipped_lock_busy")
            return RebuildReport(
                executed=False,
                reason="reconcile_lock_busy",
                epoch=0,
                quota_day=q_day,
                quota_month=q_month,
                scopes_rebuilt=0,
                journal_entries_replayed=0,
                superseded_outbox_count=0,
            )

        epoch_info = await redis_client.eval(
            _BEGIN_REBUILD_LUA,
            4,
            quota_rebuild_seq_key(clean_ns),
            quota_rebuild_active_key(clean_ns),
            quota_rebuild_id_key(clean_ns),
            quota_epoch_key(clean_ns),
        )
        target_epoch = int(epoch_info[1])
        shadow_prefix = f"{clean_ns}:shadow:{target_epoch}"

        # Snapshot PostgreSQL safely (skip SET TRANSACTION if running inside an existing outer tx / test savepoint)
        if not db.in_transaction():
            conn_obj = await db.connection()
            if not conn_obj.in_transaction():
                await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))

        month_start = q_day_date.replace(day=1)
        next_month_start = (
            q_day_date.replace(year=q_day_date.year + 1, month=1, day=1)
            if q_day_date.month == 12
            else q_day_date.replace(month=q_day_date.month + 1, day=1)
        )
        daily_sums: dict[str, int] = defaultdict(int)
        monthly_sums: dict[str, int] = defaultdict(int)
        snap_all_ids: set[str] = set()
        snap_settled_ids: set[str] = set()
        snap_inflight_ids: list[str] = []
        active_60s_rpm: dict[str, list[tuple[str, int]]] = defaultdict(list)
        active_60s_tpm: dict[str, dict[str, int]] = defaultdict(dict)
        now_ms = int(ts.timestamp() * 1000)
        cutoff_ms = now_ms - 60000

        # 1. Finalized ledger events for current UTC month / day
        ledger_rows = (
            await db.execute(
                select(UsageLedgerEvent).where(
                    UsageLedgerEvent.quota_month == q_month
                )
            )
        ).scalars().all()
        for ev in ledger_rows:
            snap_all_ids.add(ev.request_id)
            snap_settled_ids.add(ev.request_id)
            s_ids = _scope_ids_for_attribution(
                auth_method=ev.auth_method, user_id=ev.user_id, api_key_id=ev.api_key_id
            )
            for sid in s_ids:
                monthly_sums[sid] += int(ev.total_tokens)
                if ev.quota_day == q_day_date:
                    daily_sums[sid] += int(ev.total_tokens)

        # 2. Active in-flight & UNKNOWN requests created in current UTC month (not yet settled)
        inflight_rows = (
            await db.execute(
                select(InferenceRequest).where(
                    InferenceRequest.status.in_(
                        [
                            InferenceRequestState.RESERVED.value,
                            InferenceRequestState.INFERENCE_RUNNING.value,
                            InferenceRequestState.UNKNOWN.value,
                        ]
                    ),
                    InferenceRequest.created_at >= datetime(month_start.year, month_start.month, 1, tzinfo=timezone.utc),
                    InferenceRequest.created_at < datetime(next_month_start.year, next_month_start.month, 1, tzinfo=timezone.utc),
                )
            )
        ).scalars().all()
        for inf in inflight_rows:
            if inf.request_id in snap_settled_ids:
                continue
            snap_all_ids.add(inf.request_id)
            snap_inflight_ids.append(inf.request_id)
            s_ids = _scope_ids_for_attribution(
                auth_method=inf.auth_method, user_id=inf.user_id, api_key_id=inf.api_key_id
            )
            inf_day, inf_month = utc_quota_period(inf.reserved_at or inf.created_at)
            inf_ms = int((inf.reserved_at or inf.created_at).timestamp() * 1000)
            for sid in s_ids:
                if inf_month == q_month:
                    monthly_sums[sid] += int(inf.reserved_total_tokens)
                if inf_day == q_day_date:
                    daily_sums[sid] += int(inf.reserved_total_tokens)
                if inf_ms > cutoff_ms:
                    active_60s_rpm[sid].append((inf.request_id, inf_ms))
                    active_60s_tpm[sid][inf.request_id] = int(inf.reserved_total_tokens)

        # Also capture recent COMPLETED/FAILED requests from the last 60s for RPM/TPM accuracy
        recent_cutoff = ts - timedelta(seconds=60)
        recent_rows = (
            await db.execute(
                select(InferenceRequest).where(
                    InferenceRequest.status.in_(
                        [InferenceRequestState.COMPLETED.value, InferenceRequestState.FAILED.value]
                    ),
                    InferenceRequest.reserved_at.is_not(None),
                    InferenceRequest.reserved_at > recent_cutoff,
                )
            )
        ).scalars().all()
        for rec in recent_rows:
            rec_ms = int((rec.reserved_at or rec.created_at).timestamp() * 1000)
            s_ids = _scope_ids_for_attribution(
                auth_method=rec.auth_method, user_id=rec.user_id, api_key_id=rec.api_key_id
            )
            for sid in s_ids:
                active_60s_rpm[sid].append((rec.request_id, rec_ms))
                if rec.status == InferenceRequestState.COMPLETED.value:
                    tok = int(rec.actual_total_tokens or 0)
                    active_60s_tpm[sid][rec.request_id] = tok

        # End the read-only snapshot transaction cleanly so subsequent outbox/audit writes use read-write txs.
        if db.in_transaction():
            await db.commit()

        # Discover any existing live drifted keys for current day/month so stale values get repaired
        live_scopes: set[str] = set(daily_sums.keys()) | set(monthly_sums.keys()) | set(active_60s_rpm.keys())
        for pattern, strip_suffix in (
            (f"{clean_ns}:daily:*:{q_day}", f":{q_day}"),
            (f"{clean_ns}:monthly:*:{q_month}", f":{q_month}"),
        ):
            prefix_head = pattern.split("*")[0]
            async for existing_k in redis_client.scan_iter(match=pattern):
                if isinstance(existing_k, str) and existing_k.startswith(prefix_head) and existing_k.endswith(strip_suffix):
                    sid = existing_k[len(prefix_head) : -len(strip_suffix)]
                    if sid:
                        live_scopes.add(sid)

        # Populate shadow Redis state cleanly
        res_ttl = max(settings.quota_reservation_lease_seconds + 3600, 86400)
        pipe = redis_client.pipeline(transaction=False)
        for sid in live_scopes:
            pipe.sadd(f"{shadow_prefix}:scopes", sid)
            pipe.set(f"{shadow_prefix}:daily:{sid}:{q_day}", int(daily_sums.get(sid, 0)))
            pipe.set(f"{shadow_prefix}:monthly:{sid}:{q_month}", int(monthly_sums.get(sid, 0)))
            rpm_entries = active_60s_rpm.get(sid, [])
            if rpm_entries:
                pipe.zadd(f"{shadow_prefix}:rpm:{sid}", {rid: ms for rid, ms in rpm_entries})
            tpm_map = active_60s_tpm.get(sid, {})
            if tpm_map:
                rpm_score_map = {rid: ms for rid, ms in rpm_entries}
                pipe.zadd(
                    f"{shadow_prefix}:tpm:{sid}",
                    {rid: rpm_score_map.get(rid, now_ms) for rid in tpm_map},
                )
                pipe.hset(
                    f"{shadow_prefix}:tpm_tokens:{sid}",
                    mapping={rid: str(val) for rid, val in tpm_map.items()},
                )
                pipe.set(f"{shadow_prefix}:tpm_sum:{sid}", sum(tpm_map.values()))
        if snap_all_ids:
            pipe.sadd(f"{shadow_prefix}:snap_all", *list(snap_all_ids))
        if snap_settled_ids:
            pipe.sadd(f"{shadow_prefix}:snap_settled", *list(snap_settled_ids))
        if snap_inflight_ids:
            pipe.sadd(f"{shadow_prefix}:res_ids", *snap_inflight_ids)
        await pipe.execute()

        # Re-seed missing reservation hashes for cold-restarted active/UNKNOWN reservations so settlement still works
        for inf in inflight_rows:
            if inf.request_id in snap_settled_ids:
                continue
            rk = quota_reservation_key(inf.request_id, clean_ns)
            if await redis_client.exists(rk) == 0:
                s_ids = _scope_ids_for_attribution(
                    auth_method=inf.auth_method, user_id=inf.user_id, api_key_id=inf.api_key_id
                )
                i_day, i_month = utc_quota_period(inf.reserved_at or inf.created_at)
                await redis_client.hset(
                    rk,
                    mapping={
                        "status": "UNKNOWN" if inf.status == InferenceRequestState.UNKNOWN.value else "RESERVED",
                        "epoch": str(target_epoch),
                        "reserved_input": str(int(inf.reserved_input_tokens)),
                        "reserved_output": str(int(inf.reserved_output_tokens)),
                        "reserved_total": str(int(inf.reserved_total_tokens)),
                        "quota_day": i_day.isoformat(),
                        "quota_month": i_month,
                        "reserved_ms": str(int((inf.reserved_at or inf.created_at).timestamp() * 1000)),
                        "lease_expires_ms": str(
                            int((inf.lease_expires_at or (ts + timedelta(seconds=300))).timestamp() * 1000)
                        ),
                        "scopes": "|".join(s_ids),
                        "settled_outcome": "unknown" if inf.status == InferenceRequestState.UNKNOWN.value else "",
                        "actual_total": str(int(inf.reserved_total_tokens))
                        if inf.status == InferenceRequestState.UNKNOWN.value
                        else "0",
                    },
                )
                await redis_client.expire(rk, res_ttl)

        # Execute atomic shadow-to-live switch + journal replay inside single-threaded Lua
        fin_res = await redis_client.eval(
            _FINALIZE_REBUILD_LUA,
            6,
            quota_epoch_key(clean_ns),
            quota_rebuild_active_key(clean_ns),
            quota_rebuild_id_key(clean_ns),
            quota_rebuild_journal_key(target_epoch, clean_ns),
            f"{shadow_prefix}:snap_all",
            f"{shadow_prefix}:snap_settled",
            target_epoch,
            clean_ns,
            q_day,
            q_month,
            now_ms,
            res_ttl,
        )
        final_epoch = int(fin_res[0])
        replayed = int(fin_res[1])
        activated = int(fin_res[2])
        if final_epoch != target_epoch:
            raise RuntimeError("Epoch verification mismatch during Redis rebuild.")

        # Mark superseded pending outbox events whose ledger rows were already counted in snapshot
        superseded_count = 0
        if snap_settled_ids:
            with suppress(SQLAlchemyError):
                upd_res = await db.execute(
                    update(QuotaOutboxEvent)
                    .where(
                        QuotaOutboxEvent.status == QuotaOutboxStatus.PENDING.value,
                        QuotaOutboxEvent.request_id.in_(list(snap_settled_ids)),
                    )
                    .values(
                        status=QuotaOutboxStatus.PUBLISHED.value,
                        published_at=ts,
                        last_error_type="reconciled_by_snapshot",
                    )
                )
                superseded_count = int(upd_res.rowcount or 0)
            await db.commit()

        with suppress(SQLAlchemyError):
            await write_audit_log(
                db,
                event_type="quota_reconciliation_completed",
                outcome="success",
                actor_user_id=actor_user_id,
                ip_address=client_ip,
                details={
                    "epoch": final_epoch,
                    "quota_day": q_day,
                    "quota_month": q_month,
                    "scopes_rebuilt": activated,
                    "journal_entries_replayed": replayed,
                    "superseded_outbox_count": superseded_count,
                },
            )
            await db.commit()

        record_quota_reconciliation(result="executed")
        return RebuildReport(
            executed=True,
            reason="ok",
            epoch=final_epoch,
            quota_day=q_day,
            quota_month=q_month,
            scopes_rebuilt=activated,
            journal_entries_replayed=replayed,
            superseded_outbox_count=superseded_count,
        )
    except RedisError as exc:
        logger.warning("Redis rebuild failed (%s).", type(exc).__name__)
        record_quota_reconciliation(result="redis_error")
        return RebuildReport(
            executed=False,
            reason="redis_error",
            epoch=0,
            quota_day=q_day,
            quota_month=q_month,
            scopes_rebuilt=0,
            journal_entries_replayed=0,
            superseded_outbox_count=0,
        )
    finally:
        with suppress(RedisError):
            await redis_client.eval(_RELEASE_LOCK_LUA, 1, lock_key, lock_token)


class QuotaBackgroundWorkers:
    """Controlled background tasks for Step 6 outbox retry and stale-lease recovery."""

    def __init__(self) -> None:
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._run_loop(), name="vk_quota_recovery_worker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _run_loop(self) -> None:
        settings = get_settings()
        interval = float(max(1, settings.quota_outbox_poll_interval_seconds))
        while not self._stop_event.is_set():
            try:
                redis = get_redis_client()
                db_gen = get_db_session()
                db = await anext(db_gen)
                try:
                    await sweep_stale_inference_requests(db, redis, settings=settings)
                    await process_pending_outbox_batch(db, redis, settings=settings)
                    record_quota_worker_iteration(succeeded=True)
                finally:
                    await db_gen.aclose()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                record_quota_worker_iteration(succeeded=False)
                logger.warning("Quota background worker iteration skipped (%s).", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
