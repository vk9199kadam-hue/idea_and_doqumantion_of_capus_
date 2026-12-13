"""Optional dev-only gateway route, strictly disabled unless ENABLE_DEV_GATEWAY_ROUTE=true."""

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from app.core.config import Settings, get_settings
from app.schemas.gateway import (
    GatewayChatRequest,
    GatewayChatResponse,
    GatewayErrorResponse,
)
from app.services.llm_gateway import GatewayError, invoke_chat_completion

router = APIRouter(prefix="/_dev/gateway", tags=["gateway-dev"])


@router.post(
    "/chat",
    response_model=GatewayChatResponse,
    responses={
        400: {"model": GatewayErrorResponse},
        502: {"model": GatewayErrorResponse},
        503: {"model": GatewayErrorResponse},
        504: {"model": GatewayErrorResponse},
    },
)
async def dev_gateway_chat(
    payload: GatewayChatRequest,
    settings: Settings = Depends(get_settings),
) -> GatewayChatResponse | JSONResponse:
    """Dev-only internal gateway smoke endpoint (disabled by default)."""
    try:
        return await invoke_chat_completion(payload, settings)
    except GatewayError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_response().model_dump(),
        )
