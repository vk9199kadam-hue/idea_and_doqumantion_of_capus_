"""OpenAI-compatible /v1/* API surface authenticated solely via Tier 1/2 API keys (Phase H3B)."""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.chat import execute_chat_completion
from app.auth.gateway_auth import GatewayCallerContext, resolve_openai_compat_caller
from app.core.config import Settings, get_settings
from app.database.session import get_db_session
from app.models.model_registry import ModelRegistry
from app.schemas.openai_v1 import (
    OpenAIChatCompletionRequest,
    OpenAIErrorResponse,
    OpenAIModelCard,
    OpenAIModelListResponse,
)

router = APIRouter(prefix="/v1", tags=["openai-compat"])


@router.get(
    "/models",
    response_model=OpenAIModelListResponse,
    responses={
        401: {"model": OpenAIErrorResponse},
        429: {"model": OpenAIErrorResponse},
        503: {"model": OpenAIErrorResponse},
    },
)
async def list_openai_models(
    caller: GatewayCallerContext = Depends(resolve_openai_compat_caller),
    db: AsyncSession = Depends(get_db_session),
) -> OpenAIModelListResponse:
    """Return active, callable model aliases permitted for the authenticated API-key caller."""
    allowed = sorted(set(caller.allowed_models))
    created_map: dict[str, int] = {}
    if allowed:
        rows = (
            await db.execute(
                select(ModelRegistry.alias, ModelRegistry.created_at).where(
                    ModelRegistry.alias.in_(allowed),
                    ModelRegistry.is_active.is_(True),
                )
            )
        ).all()
        for alias, created_at in rows:
            if created_at is not None:
                created_map[str(alias)] = int(created_at.timestamp())

    default_ts = int(datetime.now(timezone.utc).timestamp())
    cards = [
        OpenAIModelCard(
            id=alias,
            object="model",
            created=created_map.get(alias, default_ts),
            owned_by="vk-campus-ai",
        )
        for alias in allowed
    ]
    return OpenAIModelListResponse(object="list", data=cards)


@router.post(
    "/chat/completions",
    response_model=None,
    responses={
        400: {"model": OpenAIErrorResponse},
        401: {"model": OpenAIErrorResponse},
        403: {"model": OpenAIErrorResponse},
        409: {"model": OpenAIErrorResponse},
        429: {"model": OpenAIErrorResponse},
        502: {"model": OpenAIErrorResponse},
        503: {"model": OpenAIErrorResponse},
        504: {"model": OpenAIErrorResponse},
    },
)
async def create_openai_chat_completion(
    body: OpenAIChatCompletionRequest,
    request: Request,
    caller: GatewayCallerContext = Depends(resolve_openai_compat_caller),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> JSONResponse | StreamingResponse:
    """OpenAI-compatible /v1/chat/completions supporting sync JSON and unbuffered SSE streaming."""
    return await execute_chat_completion(
        body=body.to_gateway_request(),
        request=request,
        caller=caller,
        db=db,
        settings=settings,
        openai_compat=True,
    )
