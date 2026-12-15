"""Protected chat completions API enforcing dual-identity auth (JWT / API key) and model RBAC."""

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import write_audit_log
from app.auth.dependencies import Step4APIError
from app.auth.gateway_auth import GatewayCallerContext, resolve_gateway_caller
from app.auth.rate_limit import resolve_client_ip
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.schemas.gateway import (
    GatewayChatRequest,
    GatewayChatResponse,
    GatewayErrorDetail,
    GatewayErrorResponse,
)
from app.services.llm_gateway import GatewayError, invoke_chat_completion

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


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


@router.post(
    "/completions",
    response_model=GatewayChatResponse,
    responses={
        400: {"model": GatewayErrorResponse},
        401: {"model": GatewayErrorResponse},
        403: {"model": GatewayErrorResponse},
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
    """Authenticate caller (JWT or Tier 1/2 X-API-Key), enforce model RBAC, and proxy through LiteLLM."""
    client_ip = resolve_client_ip(request, settings)
    user_agent = request.headers.get("User-Agent")
    request_id = request.headers.get("X-Request-ID") or body.request_id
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
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="model_forbidden",
            message=f"Caller is not authorized to use model '{body.model}'.",
        )

    gateway_req = body.model_copy(update={"request_id": request_id})
    try:
        gateway_resp = await invoke_chat_completion(gateway_req, settings)
    except GatewayError as exc:
        await write_audit_log(
            db,
            event_type="chat_completion",
            outcome="failure",
            actor_user_id=caller.actor_user_id,
            target_user_id=caller.target_user_id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=exc.request_id,
            details={"model": body.model, "error_type": exc.error_type, **caller_meta},
        )
        await db.commit()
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
            "total_tokens": gateway_resp.usage.total_tokens,
            **caller_meta,
        },
    )
    await db.commit()
    return gateway_resp
