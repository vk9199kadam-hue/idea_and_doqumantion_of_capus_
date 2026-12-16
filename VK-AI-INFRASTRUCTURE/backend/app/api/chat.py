"""Protected chat completions API enforcing identity, model RBAC, atomic quotas, and usage accounting."""

from datetime import datetime, timezone
import re
import time
import uuid
from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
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
from app.services.llm_gateway import GatewayError, invoke_chat_completion
from app.services.metrics import (
    record_billed_tokens,
    record_gateway_request,
    record_gateway_upstream_error,
    record_quota_decision,
    record_quota_settlement,
)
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

_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")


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
) -> GatewayChatResponse | JSONResponse:
    """Authenticate caller (JWT or Tier 1/2 X-API-Key), enforce RBAC + atomic quota, and proxy to LiteLLM."""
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

    deployed_models = settings.parsed_allowed_gateway_models
    if body.model not in deployed_models:
        await write_audit_log(
            db,
            event_type="chat_completion_blocked",
            outcome="blocked",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": "model_not_in_deployment", "model": body.model, **caller_meta},
        )
        await db.commit()
        record_gateway_request(
            auth_method=caller.auth_method,
            model=body.model,
            status_code=status.HTTP_400_BAD_REQUEST,
            duration_seconds=time.perf_counter() - gw_started,
            allowed_models=deployed_models,
        )
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="invalid_model",
            message=f"Model alias '{body.model}' is not permitted in this deployment.",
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
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "error": {
                    "type": "quota_backend_unavailable",
                    "message": str(exc),
                    "request_id": request_id,
                }
            },
            headers={"X-Request-ID": request_id},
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
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "error": {
                    "type": "token_limit_exceeded",
                    "message": str(exc),
                    "scope": resolved_scopes[0].scope_id,
                    "dimension": "max_output_tokens",
                    "limit": policy_max_output,
                    "used": 0,
                    "remaining": policy_max_output,
                    "reset_at": None,
                    "retry_after_seconds": 1,
                    "request_id": request_id,
                }
            },
            headers={"Retry-After": "1", "X-Request-ID": request_id},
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
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error": {
                    "type": "duplicate_request_id",
                    "message": f"Request ID '{request_id}' has already been submitted.",
                    "request_id": request_id,
                }
            },
            headers={"X-Request-ID": request_id},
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
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error": {
                    "type": "duplicate_request_id",
                    "message": f"Request ID '{request_id}' has already been reserved.",
                    "request_id": request_id,
                }
            },
            headers={"X-Request-ID": request_id},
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
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "error": {
                        "type": "quota_backend_unavailable",
                        "message": "Quota enforcement backend is temporarily unavailable.",
                        "request_id": request_id,
                    }
                },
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
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "error": {
                    "type": error_type,
                    "message": _quota_rejection_message(
                        reservation.rejected_dimension,
                        reservation.rejected_scope,
                    ),
                    "scope": reservation.rejected_scope,
                    "dimension": reservation.rejected_dimension,
                    "limit": reservation.limit,
                    "used": reservation.used,
                    "remaining": reservation.remaining,
                    "reset_at": reservation.reset_at.isoformat() if reservation.reset_at else None,
                    "retry_after_seconds": reservation.retry_after_seconds,
                    "request_id": request_id,
                }
            },
            headers=headers_429,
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

    gateway_req = body.model_copy(
        update={
            "request_id": request_id,
            "max_tokens": estimate.effective_max_output_tokens,
            "max_completion_tokens": None,
        }
    )
    try:
        gateway_resp = await invoke_chat_completion(gateway_req, settings)
    except GatewayError as exc:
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
        error_payload = GatewayErrorResponse(
            error=GatewayErrorDetail(
                type=exc.error_type,
                message=exc.message,
                request_id=exc.request_id,
            )
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload.model_dump(),
            headers={"X-Request-ID": exc.request_id},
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
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=gateway_resp.model_dump(),
        headers=headers_200,
    )
