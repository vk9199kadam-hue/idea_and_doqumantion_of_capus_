"""Protected chat completions API enforcing identity, model RBAC, atomic quotas, and usage accounting."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from datetime import datetime, timezone
import json
import logging
import re
import time
import uuid
from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import write_audit_log
from app.auth.dependencies import Step4APIError
from app.auth.gateway_auth import GatewayCallerContext, resolve_gateway_caller
from app.auth.rate_limit import resolve_client_ip
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.quotas import utc_quota_period
from app.redis.client import get_redis_client
from app.schemas.gateway import (
    GatewayChatRequest,
    GatewayChatResponse,
    GatewayErrorDetail,
    GatewayErrorResponse,
)
from app.services.llm_gateway import (
    GatewayError,
    GatewayStreamSession,
    invoke_chat_completion,
    open_chat_completion_stream,
    runtime_allowed_models_scope,
)
from app.services.metrics import (
    record_billed_tokens,
    record_gateway_request,
    record_gateway_upstream_error,
    record_quota_decision,
    record_quota_settlement,
)
from app.services.model_registry import resolve_callable_models_context
from app.services.quota_engine import (
    QuotaDecisionStatus,
    build_quota_headers_from_snapshots,
    read_scope_quota_snapshot,
    reserve_quota,
)
from app.services.quota_policy import QuotaPolicyConfigurationError, resolve_caller_quota_scopes
from app.services.quota_recovery import (
    DuplicateInferenceRequestError,
    apply_outbox_event_to_redis,
    create_inference_request,
    extend_reservation_lease,
    mark_request_inference_running,
    mark_request_rejected_quota,
    mark_request_reserved,
    mark_request_unknown_transactionally,
    settle_completed_request_transactionally,
    settle_zero_token_failure_transactionally,
)
from app.services.token_estimator import (
    OutputTokenLimitExceededError,
    UnsupportedMessageRepresentationError,
    estimate_chat_tokens_offline,
)

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])
logger = logging.getLogger(__name__)

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")


def _openai_error_type_for_status(status_code: int, vk_error_type: str) -> str:
    if status_code == status.HTTP_401_UNAUTHORIZED:
        return "authentication_error"
    if status_code == status.HTTP_403_FORBIDDEN:
        return "permission_error"
    if status_code == status.HTTP_429_TOO_MANY_REQUESTS:
        return "insufficient_quota" if vk_error_type == "token_limit_exceeded" else "rate_limit_exceeded"
    if status_code >= 500:
        return "server_error"
    return "invalid_request_error"


def _build_error_json_response(
    *,
    openai_compat: bool,
    status_code: int,
    error_type: str,
    message: str,
    request_id: str,
    headers: dict[str, str] | None = None,
    extra_vk_fields: dict[str, object] | None = None,
    param: str | None = None,
) -> JSONResponse:
    merged_headers = dict(headers or {})
    merged_headers.setdefault("X-Request-ID", request_id)
    if openai_compat:
        return JSONResponse(
            status_code=status_code,
            content={
                "error": {
                    "message": message,
                    "type": _openai_error_type_for_status(status_code, error_type),
                    "param": param,
                    "code": error_type,
                }
            },
            headers=merged_headers,
        )
    vk_error: dict[str, object] = {
        "type": error_type,
        "message": message,
        "request_id": request_id,
    }
    if extra_vk_fields:
        vk_error.update(extra_vk_fields)
    return JSONResponse(
        status_code=status_code,
        content={"error": vk_error},
        headers=merged_headers,
    )


def _format_openai_chat_completion(
    gateway_resp: GatewayChatResponse,
    *,
    created_ts: int | None = None,
) -> dict[str, object]:
    message_payload: dict[str, object] = {
        "role": "assistant",
        "content": gateway_resp.content,
    }
    if gateway_resp.reasoning_content is not None:
        message_payload["reasoning_content"] = gateway_resp.reasoning_content
    return {
        "id": f"chatcmpl-{gateway_resp.request_id}",
        "object": "chat.completion",
        "created": created_ts if created_ts is not None else int(time.time()),
        "model": gateway_resp.model,
        "choices": [
            {
                "index": 0,
                "message": message_payload,
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": gateway_resp.usage.prompt_tokens,
            "completion_tokens": gateway_resp.usage.completion_tokens,
            "total_tokens": gateway_resp.usage.total_tokens,
            "completion_tokens_details": {
                "reasoning_tokens": gateway_resp.usage.reasoning_tokens,
            },
        },
    }


async def _open_scoped_db_session(
    request: Request,
) -> tuple[AsyncIterator[AsyncSession], AsyncSession]:
    provider = request.app.dependency_overrides.get(get_db_session, get_db_session)
    db_gen = provider()
    session = await anext(db_gen)
    return db_gen, session


def _caller_audit_fields(caller: GatewayCallerContext) -> dict[str, str]:
    fields: dict[str, str] = {
        "auth_method": caller.auth_method,
        "caller_kind": caller.caller_kind,
    }
    if caller.api_key is not None:
        fields["key_id"] = str(caller.api_key.id)
        fields["key_prefix"] = caller.api_key.key_prefix
    if caller.service_name:
        fields["service_name"] = caller.service_name
    if caller.user is not None:
        fields["role"] = caller.user.role
    return fields


def _quota_rejection_message(dimension: str, scope_id: str) -> str:
    if dimension == "rpm":
        return f"Request rate limit (RPM) exceeded for scope '{scope_id}'."
    if dimension == "tpm":
        return f"Token throughput limit (TPM) exceeded for scope '{scope_id}'."
    if dimension == "daily_tokens":
        return f"Daily token budget exceeded for scope '{scope_id}'."
    if dimension == "monthly_tokens":
        return f"Monthly token budget exceeded for scope '{scope_id}'."
    if dimension == "max_output_tokens":
        return f"Requested output tokens exceed permitted limit for scope '{scope_id}'."
    return f"Quota limit exceeded for scope '{scope_id}'."


async def execute_chat_completion(
    body: GatewayChatRequest,
    request: Request,
    caller: GatewayCallerContext,
    db: AsyncSession,
    settings: Settings,
    *,
    openai_compat: bool = False,
) -> JSONResponse | StreamingResponse:
    """Shared preflight, atomic quota reservation, and non-streaming/SSE execution."""
    gw_started = time.perf_counter()
    client_ip = resolve_client_ip(request, settings)
    user_agent = request.headers.get("User-Agent")
    raw_request_id = request.headers.get("X-Request-ID") or body.request_id
    if raw_request_id is not None:
        request_id = raw_request_id.strip()
        if not _SAFE_REQUEST_ID_RE.fullmatch(request_id):
            record_gateway_request(
                auth_method=caller.auth_method,
                model=body.model,
                status_code=status.HTTP_400_BAD_REQUEST,
                duration_seconds=time.perf_counter() - gw_started,
                allowed_models=settings.parsed_allowed_gateway_models,
            )
            raise Step4APIError(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_type="invalid_request_id",
                message="X-Request-ID must match ^[A-Za-z0-9:._-]{1,128}$.",
            )
    else:
        request_id = str(uuid.uuid4())
    caller_meta = _caller_audit_fields(caller)

    if caller.auth_method == "jwt" and caller.user is not None and caller.user.must_change_password:
        await write_audit_log(
            db,
            event_type="chat_completion_blocked",
            outcome="blocked",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": "must_change_password", "model": body.model, **caller_meta},
        )
        await db.commit()
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_403_FORBIDDEN,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=settings.parsed_allowed_gateway_models,
        )
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="password_change_required",
            message="You must change your temporary password before running AI inference.",
        )

    deployed_models_set, deactivated_models_set, _ = await resolve_callable_models_context(
        db, settings
    )
    deployed_models = tuple(sorted(deployed_models_set))
    if body.model not in deployed_models_set:
        reason = (
            "model_deactivated" if body.model in deactivated_models_set else "model_not_in_deployment"
        )
        await write_audit_log(
            db,
            event_type="chat_completion_blocked",
            outcome="blocked",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": reason, "model": body.model, **caller_meta},
        )
        await db.commit()
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_400_BAD_REQUEST,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )
        msg = (
            f"Model alias '{body.model}' is deactivated and cannot accept new inference requests."
            if body.model in deactivated_models_set
            else f"Model alias '{body.model}' is not permitted in this deployment."
        )
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="model_not_found" if openai_compat and body.model not in deactivated_models_set else "invalid_model",
            message=msg,
        )

    if body.model not in caller.allowed_models:
        block_reason = (
            "service_key_model_forbidden"
            if caller.caller_kind == "service"
            else "role_or_key_model_forbidden"
        )
        await write_audit_log(
            db,
            event_type="chat_completion_blocked",
            outcome="blocked",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": block_reason, "model": body.model, **caller_meta},
        )
        await db.commit()
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_403_FORBIDDEN,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="model_forbidden",
            message=f"Caller is not authorized to use model '{body.model}'.",
        )

    try:
        resolved_scopes = await resolve_caller_quota_scopes(
            caller,
            db=db,
            settings=settings,
        )
        policy_max_output = min(scope.max_output_tokens for scope in resolved_scopes)
    except QuotaPolicyConfigurationError as exc:
        await write_audit_log(
            db,
            event_type="quota_backend_unavailable",
            outcome="failure",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": "invalid_quota_policy", "model": body.model, **caller_meta},
        )
        await db.commit()
        return _build_error_json_response(
            openai_compat=openai_compat,
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            error_type="quota_backend_unavailable",
            message=str(exc),
            request_id=request_id,
        )

    try:
        estimate = estimate_chat_tokens_offline(
            model=body.model,
            messages=body.messages,
            requested_max_tokens=body.max_tokens,
            requested_max_completion_tokens=body.max_completion_tokens,
            policy_max_output_tokens=policy_max_output,
            settings=settings,
            clamp_exceeding_requests=True,
        )
    except UnsupportedMessageRepresentationError as exc:
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="unsupported_message_format",
            message=str(exc),
        ) from exc
    except OutputTokenLimitExceededError as exc:
        return _build_error_json_response(
            openai_compat=openai_compat,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_type="token_limit_exceeded",
            message=str(exc),
            request_id=request_id,
            headers={"Retry-After": "1", "X-Request-ID": request_id},
            extra_vk_fields={
                "scope": resolved_scopes[0].scope_id,
                "dimension": "max_output_tokens",
                "limit": policy_max_output,
                "used": 0,
                "remaining": policy_max_output,
                "reset_at": None,
                "retry_after_seconds": 1,
            },
        )

    now = datetime.now(timezone.utc)
    try:
        await create_inference_request(
            db,
            request_id=request_id,
            caller=caller,
            model=body.model,
            reserved_input_tokens=estimate.estimated_input_tokens,
            reserved_output_tokens=estimate.effective_max_output_tokens,
        )
    except DuplicateInferenceRequestError:
        await write_audit_log(
            db,
            event_type="chat_completion_blocked",
            outcome="blocked",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": "duplicate_request_id", "model": body.model, **caller_meta},
        )
        await db.commit()
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_409_CONFLICT,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )
        return _build_error_json_response(
            openai_compat=openai_compat,
            status_code=status.HTTP_409_CONFLICT,
            error_type="duplicate_request_id",
            message=f"Request ID '{request_id}' has already been submitted.",
            request_id=request_id,
        )

    redis = get_redis_client()
    reservation = await reserve_quota(
        redis,
        request_id=request_id,
        scopes=resolved_scopes,
        estimate=estimate,
        settings=settings,
        now=now,
    )

    if reservation.status == QuotaDecisionStatus.DUPLICATE_REQUEST:
        record_quota_decision(auth_method=caller.auth_method, outcome="duplicate_request")
        await mark_request_rejected_quota(
            db,
            request_id=request_id,
            error_type="duplicate_request_id",
            now=now,
        )
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_409_CONFLICT,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )
        return _build_error_json_response(
            openai_compat=openai_compat,
            status_code=status.HTTP_409_CONFLICT,
            error_type="duplicate_request_id",
            message=f"Request ID '{request_id}' has already been reserved.",
            request_id=request_id,
        )

    if reservation.status == QuotaDecisionStatus.REDIS_UNAVAILABLE:
        record_quota_decision(auth_method=caller.auth_method, outcome="degraded_unavailable")
        if settings.quota_fail_closed:
            await mark_request_rejected_quota(
                db,
                request_id=request_id,
                error_type="quota_backend_unavailable",
                now=now,
            )
            await write_audit_log(
                db,
                event_type="quota_backend_unavailable",
                outcome="failure",
                actor_user_id=caller.actor_user_id,
                target_user_id=caller.target_user_id,
                ip_address=client_ip,
                user_agent=user_agent,
                request_id=request_id,
                details={"model": body.model, "fail_closed": True, **caller_meta},
            )
            await db.commit()
            record_gateway_request(
                auth_method=caller.auth_method,
                model=body.model,
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                duration_seconds=time.perf_counter() - gw_started,
                allowed_models=deployed_models,
            )
            return _build_error_json_response(
                openai_compat=openai_compat,
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                error_type="quota_backend_unavailable",
                message="Quota enforcement backend is temporarily unavailable.",
                request_id=request_id,
                headers={"Retry-After": "5", "X-Request-ID": request_id},
            )
        fallback_day, fallback_month = utc_quota_period(now)
        res_epoch = 1
        res_day = fallback_day.isoformat()
        res_month = fallback_month
    elif not reservation.allowed:
        dim_outcome = f"rejected_{reservation.rejected_dimension or 'quota'}"
        record_quota_decision(auth_method=caller.auth_method, outcome=dim_outcome)
        error_type = (
            "rate_limit_exceeded"
            if reservation.rejected_dimension in {"rpm", "tpm"}
            else "token_limit_exceeded"
        )
        await mark_request_rejected_quota(
            db,
            request_id=request_id,
            error_type=error_type,
            now=now,
        )
        snapshots = [
            await read_scope_quota_snapshot(redis, scope=s, now=now)
            for s in resolved_scopes
        ]
        headers_429 = build_quota_headers_from_snapshots(
            snapshots,
            rejected_scope_id=reservation.rejected_scope or None,
            retry_after_seconds=reservation.retry_after_seconds,
            request_id=request_id,
        )
        await write_audit_log(
            db,
            event_type="quota_exceeded",
            outcome="blocked",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={
                "model": body.model,
                "error_type": error_type,
                "scope": reservation.rejected_scope,
                "dimension": reservation.rejected_dimension,
                "limit": reservation.limit,
                "used": reservation.used,
                "remaining": reservation.remaining,
                "retry_after_seconds": reservation.retry_after_seconds,
                **caller_meta,
            },
        )
        await db.commit()
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )
        return _build_error_json_response(
            openai_compat=openai_compat,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            error_type=error_type,
            message=_quota_rejection_message(
                reservation.rejected_dimension,
                reservation.rejected_scope,
            ),
            request_id=request_id,
            headers=headers_429,
            extra_vk_fields={
                "scope": reservation.rejected_scope,
                "dimension": reservation.rejected_dimension,
                "limit": reservation.limit,
                "used": reservation.used,
                "remaining": reservation.remaining,
                "reset_at": reservation.reset_at.isoformat() if reservation.reset_at else None,
                "retry_after_seconds": reservation.retry_after_seconds,
            },
        )
    else:
        record_quota_decision(auth_method=caller.auth_method, outcome="allowed")
        res_epoch = reservation.epoch
        res_day = reservation.quota_day
        res_month = reservation.quota_month

    await mark_request_reserved(
        db,
        request_id=request_id,
        lease_seconds=settings.quota_reservation_lease_seconds,
        now=now,
    )
    await mark_request_inference_running(
        db,
        request_id=request_id,
        lease_seconds=settings.quota_reservation_lease_seconds,
        now=datetime.now(timezone.utc),
    )
    # Close any implicit read transaction opened by ORM refresh before streaming begins.
    await db.commit()

    gateway_req = body.model_copy(
        update={
            "request_id": request_id,
            "max_tokens": estimate.effective_max_output_tokens,
            "max_completion_tokens": None,
        }
    )

    if not body.stream:
        try:
            with runtime_allowed_models_scope(deployed_models_set):
                gateway_resp = await invoke_chat_completion(gateway_req, settings)
        except GatewayError as exc:
            await _handle_pre_or_sync_gateway_error(
                db=db,
                redis=redis,
                exc=exc,
                request_id=request_id,
                caller=caller,
                caller_meta=caller_meta,
                client_ip=client_ip,
                user_agent=user_agent,
                body=body,
                res_epoch=res_epoch,
                resolved_scopes=resolved_scopes,
                res_day=res_day,
                res_month=res_month,
                gw_started=gw_started,
                deployed_models=deployed_models,
                settings=settings,
            )
            return _build_error_json_response(
                openai_compat=openai_compat,
                status_code=exc.status_code,
                error_type=exc.error_type,
                message=exc.message,
                request_id=exc.request_id,
            )

        done_now = datetime.now(timezone.utc)
        _, ledger, outbox, _ = await settle_completed_request_transactionally(
            db,
            request_id=request_id,
            actual_input_tokens=gateway_resp.usage.prompt_tokens,
            actual_output_tokens=gateway_resp.usage.completion_tokens,
            actual_reasoning_tokens=gateway_resp.usage.reasoning_tokens,
            reservation_epoch=res_epoch,
            scopes=resolved_scopes,
            quota_day=res_day,
            quota_month=res_month,
            now=done_now,
        )
        await write_audit_log(
            db,
            event_type="chat_completion",
            outcome="success",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=gateway_resp.request_id,
            details={
                "model": gateway_resp.model,
                "prompt_tokens": gateway_resp.usage.prompt_tokens,
                "completion_tokens": gateway_resp.usage.completion_tokens,
                "reasoning_tokens": gateway_resp.usage.reasoning_tokens,
                "billed_total_tokens": ledger.total_tokens,
                "total_tokens": gateway_resp.usage.total_tokens,
                **caller_meta,
            },
        )
        await db.commit()

        applied_done = await apply_outbox_event_to_redis(
            db,
            redis,
            outbox=outbox,
            settings=settings,
            now=done_now,
        )
        record_quota_settlement(
            settlement_type="completed",
            outcome="success" if applied_done else "retried",
        )
        record_billed_tokens(
            auth_method=caller.auth_method,
            model=gateway_resp.model or body.model,
            input_tokens=gateway_resp.usage.prompt_tokens,
            output_tokens=gateway_resp.usage.completion_tokens,
            reasoning_tokens=gateway_resp.usage.reasoning_tokens,
            total_tokens=ledger.total_tokens,
            allowed_models=deployed_models,
        )
        record_gateway_request(
            auth_method=caller.auth_method,
            model=gateway_resp.model or body.model,
            status_code=status.HTTP_200_OK,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )
        snapshots = [
            await read_scope_quota_snapshot(redis, scope=s, now=done_now)
            for s in resolved_scopes
        ]
        headers_200 = build_quota_headers_from_snapshots(
            snapshots,
            request_id=gateway_resp.request_id,
        )
        content_200 = (
            _format_openai_chat_completion(gateway_resp)
            if openai_compat
            else gateway_resp.model_dump()
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=content_200,
            headers=headers_200,
        )

    # Streaming SSE branch (H3A)
    try:
        with runtime_allowed_models_scope(deployed_models_set):
            stream_session = await open_chat_completion_stream(gateway_req, settings)
    except GatewayError as exc:
        await _handle_pre_or_sync_gateway_error(
            db=db,
            redis=redis,
            exc=exc,
            request_id=request_id,
            caller=caller,
            caller_meta=caller_meta,
            client_ip=client_ip,
            user_agent=user_agent,
            body=body,
            res_epoch=res_epoch,
            resolved_scopes=resolved_scopes,
            res_day=res_day,
            res_month=res_month,
            gw_started=gw_started,
            deployed_models=deployed_models,
            settings=settings,
        )
        return _build_error_json_response(
            openai_compat=openai_compat,
            status_code=exc.status_code,
            error_type=exc.error_type,
            message=exc.message,
            request_id=exc.request_id,
        )

    pre_stream_snapshots = [
        await read_scope_quota_snapshot(redis, scope=s, now=now)
        for s in resolved_scopes
    ]
    sse_headers = build_quota_headers_from_snapshots(
        pre_stream_snapshots,
        request_id=request_id,
    )
    sse_headers["Cache-Control"] = "no-cache, no-store"
    sse_headers["X-Accel-Buffering"] = "no"

    return _build_sse_streaming_response(
        stream_session=stream_session,
        request=request,
        request_id=request_id,
        caller=caller,
        caller_meta=caller_meta,
        client_ip=client_ip,
        user_agent=user_agent,
        body=body,
        res_epoch=res_epoch,
        resolved_scopes=resolved_scopes,
        res_day=res_day,
        res_month=res_month,
        gw_started=gw_started,
        deployed_models=deployed_models,
        settings=settings,
        redis=redis,
        sse_headers=sse_headers,
    )


async def _handle_pre_or_sync_gateway_error(
    *,
    db: AsyncSession,
    redis,
    exc: GatewayError,
    request_id: str,
    caller: GatewayCallerContext,
    caller_meta: dict[str, str],
    client_ip: str | None,
    user_agent: str | None,
    body: GatewayChatRequest,
    res_epoch: int,
    resolved_scopes,
    res_day: str,
    res_month: str,
    gw_started: float,
    deployed_models: tuple[str, ...],
    settings: Settings,
) -> None:
    fail_now = datetime.now(timezone.utc)
    record_gateway_upstream_error(
        backend="litellm",
        error_type="ambiguous_unknown" if exc.ambiguous_upstream_outcome else exc.error_type,
    )
    if exc.ambiguous_upstream_outcome:
        await mark_request_unknown_transactionally(
            db,
            request_id=request_id,
            error_type=exc.error_type,
            client_ip=client_ip,
            now=fail_now,
        )
        if redis is not None and resolved_scopes:
            from app.services.quota_engine import QuotaSettlementInput, settle_quota

            await settle_quota(
                redis,
                settlement=QuotaSettlementInput(
                    request_id=request_id,
                    outcome="unknown",
                    expected_epoch=res_epoch,
                ),
                scopes=resolved_scopes,
                quota_day=res_day,
                quota_month=res_month,
                now=fail_now,
            )
        record_quota_settlement(settlement_type="unknown_ambiguous", outcome="success")
    else:
        _, _, fail_outbox, _ = await settle_zero_token_failure_transactionally(
            db,
            request_id=request_id,
            error_type=exc.error_type,
            reservation_epoch=res_epoch,
            scopes=resolved_scopes,
            quota_day=res_day,
            quota_month=res_month,
            allow_expired_recovery=True,
            now=fail_now,
        )
        applied = await apply_outbox_event_to_redis(
            db,
            redis,
            outbox=fail_outbox,
            settings=settings,
            now=fail_now,
        )
        record_quota_settlement(
            settlement_type="failed_zero_token",
            outcome="success" if applied else "retried",
        )

    await write_audit_log(
        db,
        event_type="chat_completion",
        outcome="failure",
        actor_user_id=caller.actor_user_id,
        target_user_id=caller.target_user_id,
        ip_address=client_ip,
        user_agent=user_agent,
        request_id=exc.request_id,
        details={
            "model": body.model,
            "error_type": exc.error_type,
            "ambiguous_upstream_outcome": exc.ambiguous_upstream_outcome,
            **caller_meta,
        },
    )
    await db.commit()
    record_gateway_request(
        auth_method=caller.auth_method,
        model=body.model,
        status_code=exc.status_code,
        duration_seconds=time.perf_counter() - gw_started,
        allowed_models=deployed_models,
    )


def _resolve_heartbeat_interval_seconds(settings: Settings) -> float:
    return max(0.05, float(settings.quota_lease_heartbeat_interval_seconds))


def _build_sse_streaming_response(
    *,
    stream_session: GatewayStreamSession,
    request: Request,
    request_id: str,
    caller: GatewayCallerContext,
    caller_meta: dict[str, str],
    client_ip: str | None,
    user_agent: str | None,
    body: GatewayChatRequest,
    res_epoch: int,
    resolved_scopes,
    res_day: str,
    res_month: str,
    gw_started: float,
    deployed_models: tuple[str, ...],
    settings: Settings,
    redis,
    sse_headers: dict[str, str],
) -> StreamingResponse:
    from app.services.quota_engine import QuotaSettlementInput, settle_quota

    db_op_lock = asyncio.Lock()
    stream_alive = asyncio.Event()
    stream_alive.set()
    stop_hb = asyncio.Event()
    disconnect_detected = asyncio.Event()

    async def _persist_unknown_outcome(error_type: str, status_code: int) -> None:
        fail_now = datetime.now(timezone.utc)
        record_gateway_upstream_error(backend="litellm", error_type="ambiguous_unknown")
        async with db_op_lock:
            db_gen, sc_db = await _open_scoped_db_session(request)
            try:
                await mark_request_unknown_transactionally(
                    sc_db,
                    request_id=request_id,
                    error_type=error_type,
                    client_ip=client_ip,
                    now=fail_now,
                )
                await write_audit_log(
                    sc_db,
                    event_type="chat_completion",
                    outcome="failure",
                    actor_user_id=caller.actor_user_id,
                    target_user_id=caller.target_user_id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    request_id=request_id,
                    details={
                        "model": body.model,
                        "stream": True,
                        "error_type": error_type,
                        "ambiguous_upstream_outcome": True,
                        **caller_meta,
                    },
                )
                await sc_db.commit()
            finally:
                with suppress(Exception):
                    await db_gen.aclose()

        if redis is not None and resolved_scopes:
            with suppress(Exception):
                await settle_quota(
                    redis,
                    settlement=QuotaSettlementInput(
                        request_id=request_id,
                        outcome="unknown",
                        expected_epoch=res_epoch,
                    ),
                    scopes=resolved_scopes,
                    quota_day=res_day,
                    quota_month=res_month,
                    now=fail_now,
                )
        record_quota_settlement(settlement_type="unknown_ambiguous", outcome="success")
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status_code,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )

    async def _persist_completed_outcome(final_usage) -> None:
        done_now = datetime.now(timezone.utc)
        async with db_op_lock:
            db_gen, sc_db = await _open_scoped_db_session(request)
            try:
                _, ledger, outbox, _ = await settle_completed_request_transactionally(
                    sc_db,
                    request_id=request_id,
                    actual_input_tokens=final_usage.prompt_tokens,
                    actual_output_tokens=final_usage.completion_tokens,
                    actual_reasoning_tokens=final_usage.reasoning_tokens,
                    reservation_epoch=res_epoch,
                    scopes=resolved_scopes,
                    quota_day=res_day,
                    quota_month=res_month,
                    allow_expired_recovery=True,
                    now=done_now,
                )
                await write_audit_log(
                    sc_db,
                    event_type="chat_completion",
                    outcome="success",
                    actor_user_id=caller.actor_user_id,
                    target_user_id=caller.target_user_id,
                    ip_address=client_ip,
                    user_agent=user_agent,
                    request_id=request_id,
                    details={
                        "model": body.model,
                        "stream": True,
                        "prompt_tokens": final_usage.prompt_tokens,
                        "completion_tokens": final_usage.completion_tokens,
                        "reasoning_tokens": final_usage.reasoning_tokens,
                        "billed_total_tokens": ledger.total_tokens,
                        "total_tokens": final_usage.total_tokens,
                        **caller_meta,
                    },
                )
                await sc_db.commit()
                applied_done = await apply_outbox_event_to_redis(
                    sc_db,
                    redis,
                    outbox=outbox,
                    settings=settings,
                    now=done_now,
                )
            finally:
                with suppress(Exception):
                    await db_gen.aclose()

        record_quota_settlement(
            settlement_type="completed",
            outcome="success" if applied_done else "retried",
        )
        record_billed_tokens(
            auth_method=caller.auth_method,
            model=body.model,
            input_tokens=final_usage.prompt_tokens,
            output_tokens=final_usage.completion_tokens,
            reasoning_tokens=final_usage.reasoning_tokens,
            total_tokens=ledger.total_tokens,
            allowed_models=deployed_models,
        )
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_200_OK,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )

    async def _heartbeat_loop() -> None:
        interval = _resolve_heartbeat_interval_seconds(settings)
        while stream_alive.is_set() and not stop_hb.is_set():
            try:
                await asyncio.wait_for(stop_hb.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            if not stream_alive.is_set() or stop_hb.is_set():
                break
            try:
                if await request.is_disconnected():
                    disconnect_detected.set()
                    break
            except Exception:
                pass
            try:
                async with db_op_lock:
                    if not stream_alive.is_set() or stop_hb.is_set():
                        break
                    db_gen, hb_db = await _open_scoped_db_session(request)
                    try:
                        extended = await extend_reservation_lease(
                            hb_db,
                            redis,
                            request_id=request_id,
                            lease_seconds=settings.quota_reservation_lease_seconds,
                            expected_epoch=res_epoch,
                        )
                    finally:
                        with suppress(Exception):
                            await db_gen.aclose()
                if not extended:
                    logger.warning(
                        "Stopping stream lease heartbeat because lease could not be extended request_id=%s",
                        request_id,
                    )
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Stream lease heartbeat error request_id=%s exc=%s",
                    request_id,
                    type(exc).__name__,
                )

    async def _sse_event_generator() -> AsyncIterator[str]:
        heartbeat_task = asyncio.create_task(
            _heartbeat_loop(), name=f"vk_sse_hb_{request_id[:16]}"
        )
        settled = False
        terminal_error_type = "stream_interrupted"
        terminal_status_code = 499
        try:
            async for chunk in stream_session.iter_events():
                if disconnect_detected.is_set() or await request.is_disconnected():
                    disconnect_detected.set()
                    terminal_error_type = "client_disconnected"
                    terminal_status_code = 499
                    return
                yield f"data: {json.dumps(chunk.raw_payload, separators=(',', ':'))}\n\n"

            final_usage = stream_session.final_usage
            if final_usage is None:
                terminal_error_type = "missing_stream_usage"
                terminal_status_code = 502
                await _persist_unknown_outcome("missing_stream_usage", 502)
                settled = True
                err_chunk = {
                    "error": {
                        "message": "Upstream stream finished without authoritative token usage; reservation retained.",
                        "type": "server_error",
                        "param": None,
                        "code": "missing_stream_usage",
                    }
                }
                yield f"data: {json.dumps(err_chunk, separators=(',', ':'))}\n\n"
                return

            await _persist_completed_outcome(final_usage)
            settled = True
            yield "data: [DONE]\n\n"
        except GatewayError as exc:
            terminal_error_type = exc.error_type
            terminal_status_code = exc.status_code
            await _persist_unknown_outcome(exc.error_type, exc.status_code)
            settled = True
            err_chunk = {
                "error": {
                    "message": exc.message,
                    "type": _openai_error_type_for_status(exc.status_code, exc.error_type),
                    "param": None,
                    "code": exc.error_type,
                }
            }
            yield f"data: {json.dumps(err_chunk, separators=(',', ':'))}\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            disconnect_detected.set()
            terminal_error_type = "client_disconnected"
            terminal_status_code = 499
            raise
        except Exception as exc:
            logger.warning(
                "Unexpected stream failure request_id=%s exc=%s",
                request_id,
                type(exc).__name__,
            )
            terminal_error_type = "stream_interrupted"
            terminal_status_code = 502
            await _persist_unknown_outcome("stream_interrupted", 502)
            settled = True
        finally:
            stream_alive.clear()
            stop_hb.set()
            await stream_session.aclose()
            try:
                await asyncio.wait_for(asyncio.shield(heartbeat_task), timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                heartbeat_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await heartbeat_task
            if not settled:
                err_type = (
                    "client_disconnected"
                    if disconnect_detected.is_set()
                    else terminal_error_type
                )
                cleanup_task = asyncio.create_task(
                    _persist_unknown_outcome(err_type, terminal_status_code)
                )
                try:
                    await asyncio.shield(cleanup_task)
                except asyncio.CancelledError:
                    pass

    return StreamingResponse(
        _sse_event_generator(),
        status_code=status.HTTP_200_OK,
        media_type="text/event-stream",
        headers=sse_headers,
    )


@router.post(
    "/completions",
    response_model=GatewayChatResponse,
    responses={
        400: {"model": GatewayErrorResponse},
        401: {"model": GatewayErrorResponse},
        403: {"model": GatewayErrorResponse},
        409: {"model": GatewayErrorResponse},
        429: {"description": "Rate limit or token quota exceeded"},
        502: {"model": GatewayErrorResponse},
        503: {"model": GatewayErrorResponse},
        504: {"model": GatewayErrorResponse},
    },
)
async def create_chat_completion(
    body: GatewayChatRequest,
    request: Request,
    caller: GatewayCallerContext = Depends(resolve_gateway_caller),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> JSONResponse | StreamingResponse:
    """Authenticate caller (JWT or Tier 1/2 X-API-Key), enforce RBAC + atomic quota, and proxy to LiteLLM."""
    return await execute_chat_completion(
        body=body,
        request=request,
        caller=caller,
        db=db,
        settings=settings,
        openai_compat=False,
    )
