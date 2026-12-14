"""Protected chat completions API enforcing identity, session state, and model RBAC."""

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.audit import write_audit_log
from app.auth.dependencies import (
    Step4APIError,
    get_allowed_models_for_user,
    get_current_context,
)
from app.auth.rate_limit import resolve_client_ip
from app.auth.sessions import AuthenticatedContext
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
    ctx: AuthenticatedContext = Depends(get_current_context),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> GatewayChatResponse | JSONResponse:
    """Authenticate caller, enforce role-based model allowlist, and proxy through LiteLLM."""
    client_ip = resolve_client_ip(request, settings)
    user_agent = request.headers.get("User-Agent")
    request_id = request.headers.get("X-Request-ID") or body.request_id

    if ctx.user.must_change_password:
        await write_audit_log(
            db,
            event_type="chat_completion_blocked",
            outcome="blocked",
            actor_user_id=ctx.user.id,
            target_user_id=ctx.user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": "must_change_password", "model": body.model},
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
            actor_user_id=ctx.user.id,
            target_user_id=ctx.user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": "model_not_in_deployment", "model": body.model},
        )
        await db.commit()
        raise Step4APIError(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_type="invalid_model",
            message=f"Model alias '{body.model}' is not permitted in this deployment.",
        )

    role_allowed_models = get_allowed_models_for_user(ctx.user, settings)
    if body.model not in role_allowed_models:
        await write_audit_log(
            db,
            event_type="chat_completion_blocked",
            outcome="blocked",
            actor_user_id=ctx.user.id,
            target_user_id=ctx.user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=request_id,
            details={"reason": "role_model_forbidden", "role": ctx.user.role, "model": body.model},
        )
        await db.commit()
        raise Step4APIError(
            status_code=status.HTTP_403_FORBIDDEN,
            error_type="model_forbidden",
            message=f"Your role ('{ctx.user.role}') is not authorized to use model '{body.model}'.",
        )

    gateway_req = body.model_copy(update={"request_id": request_id})
    try:
        gateway_resp = await invoke_chat_completion(gateway_req, settings)
    except GatewayError as exc:
        await write_audit_log(
            db,
            event_type="chat_completion",
            outcome="failure",
            actor_user_id=ctx.user.id,
            target_user_id=ctx.user.id,
            ip_address=client_ip,
            user_agent=user_agent,
            request_id=exc.request_id,
            details={"model": body.model, "error_type": exc.error_type},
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
        actor_user_id=ctx.user.id,
        target_user_id=ctx.user.id,
        ip_address=client_ip,
        user_agent=user_agent,
        request_id=gateway_resp.request_id,
        details={
            "model": gateway_resp.model,
            "prompt_tokens": gateway_resp.usage.prompt_tokens,
            "completion_tokens": gateway_resp.usage.completion_tokens,
            "reasoning_tokens": gateway_resp.usage.reasoning_tokens,
            "total_tokens": gateway_resp.usage.total_tokens,
        },
    )
    await db.commit()
    return gateway_resp
