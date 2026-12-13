"""Async LiteLLM gateway client with zero-retry policy and normalized error mapping."""

import logging
import time
import uuid
import httpx

from app.core.config import Settings
from app.schemas.gateway import (
    GatewayChatRequest,
    GatewayChatResponse,
    GatewayErrorDetail,
    GatewayErrorResponse,
    GatewayErrorType,
    GatewayUsage,
)

logger = logging.getLogger(__name__)

_gateway_client: httpx.AsyncClient | None = None


class GatewayError(Exception):
    """Sanitized gateway failure mapped to VK's normalized HTTP error contract."""

    def __init__(
        self,
        *,
        status_code: int,
        error_type: GatewayErrorType,
        message: str,
        request_id: str,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.message = message
        self.request_id = request_id

    def to_response(self) -> GatewayErrorResponse:
        """Return standardized error envelope."""
        return GatewayErrorResponse(
            error=GatewayErrorDetail(
                type=self.error_type,
                message=self.message,
                request_id=self.request_id,
            )
        )


def build_gateway_client(settings: Settings) -> httpx.AsyncClient:
    """Construct an async httpx client with explicit timeouts and zero retries."""
    timeout = httpx.Timeout(
        connect=settings.litellm_connect_timeout_seconds,
        read=settings.litellm_read_timeout_seconds,
        write=settings.litellm_write_timeout_seconds,
        pool=settings.litellm_pool_timeout_seconds,
    )
    transport = httpx.AsyncHTTPTransport(retries=0)
    return httpx.AsyncClient(
        base_url=settings.litellm_base_url.rstrip("/"),
        timeout=timeout,
        transport=transport,
    )


def init_gateway_client(settings: Settings) -> httpx.AsyncClient:
    """Initialize shared async LiteLLM gateway HTTP client."""
    global _gateway_client

    if _gateway_client is None:
        _gateway_client = build_gateway_client(settings)
    return _gateway_client


async def close_gateway_client() -> None:
    """Close shared async LiteLLM gateway HTTP client."""
    global _gateway_client

    if _gateway_client is not None:
        await _gateway_client.aclose()
        _gateway_client = None


def get_gateway_client() -> httpx.AsyncClient:
    """Return initialized async LiteLLM gateway client."""
    if _gateway_client is None:
        raise RuntimeError("LiteLLM gateway client is not initialized.")
    return _gateway_client


def _map_litellm_http_error(
    status_code: int,
    raw_body: str,
    request_id: str,
) -> GatewayError:
    """Map LiteLLM's observed HTTP error status/payload into VK's normalized contract."""
    err_type_str = ""
    err_msg_lower = raw_body.lower()
    try:
        parsed = httpx.Response(status_code=status_code, text=raw_body).json()
        if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
            err_obj = parsed["error"]
            err_type_str = str(err_obj.get("type", "")).lower()
            err_msg_lower = str(err_obj.get("message", "")).lower()
    except Exception:
        pass

    if status_code in (408, 504):
        return GatewayError(
            status_code=504,
            error_type="gateway_timeout",
            message="Inference request timed out at the AI gateway.",
            request_id=request_id,
        )

    if status_code in (400, 403) and (
        err_type_str in {"key_model_access_denied", "invalid_request_error"}
        or "model" in err_msg_lower
    ):
        return GatewayError(
            status_code=400,
            error_type="invalid_model",
            message="Requested model alias is invalid or not permitted for this gateway key.",
            request_id=request_id,
        )

    if status_code == 503:
        return GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="Upstream inference service is temporarily unavailable.",
            request_id=request_id,
        )

    if status_code == 500 and (
        "connection error" in err_msg_lower
        or "apiconnectionerror" in err_msg_lower
        or "connection refused" in err_msg_lower
        or "connection reset" in err_msg_lower
    ):
        return GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="Upstream inference service connection failed.",
            request_id=request_id,
        )

    return GatewayError(
        status_code=502,
        error_type="gateway_error",
        message="AI gateway returned an unexpected upstream error.",
        request_id=request_id,
    )


async def invoke_chat_completion(
    request: GatewayChatRequest,
    settings: Settings,
    *,
    api_key_override: str | None = None,
    client_override: httpx.AsyncClient | None = None,
) -> GatewayChatResponse:
    """Send one non-retried chat completion request to LiteLLM over gateway_net."""
    request_id = request.request_id or str(uuid.uuid4())
    trace_id = request.trace_id or request_id

    gateway_key = (
        api_key_override
        if api_key_override is not None
        else settings.litellm_gateway_key.get_secret_value()
    ).strip()
    if not gateway_key:
        raise GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="AI gateway credentials are not configured.",
            request_id=request_id,
        )

    client = client_override or get_gateway_client()
    payload: dict[str, object] = {
        "model": request.model,
        "messages": [m.model_dump() for m in request.messages],
        "max_tokens": request.effective_max_tokens(settings.litellm_default_max_tokens),
    }
    if request.temperature is not None:
        payload["temperature"] = request.temperature

    headers = {
        "Authorization": f"Bearer {gateway_key}",
        "X-Request-ID": request_id,
        "X-VK-Trace-Id": trace_id,
    }

    started = time.monotonic()
    status_for_log = 0
    try:
        response = await client.post("/v1/chat/completions", json=payload, headers=headers)
        status_for_log = response.status_code
    except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout) as exc:
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        logger.warning(
            "Gateway request timed out request_id=%s model=%s duration_ms=%s exc=%s",
            request_id,
            request.model,
            duration_ms,
            type(exc).__name__,
        )
        raise GatewayError(
            status_code=504,
            error_type="gateway_timeout",
            message="AI gateway request timed out.",
            request_id=request_id,
        ) from exc
    except (httpx.ConnectTimeout, httpx.ConnectError, httpx.NetworkError) as exc:
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        logger.warning(
            "Gateway unreachable request_id=%s model=%s duration_ms=%s exc=%s",
            request_id,
            request.model,
            duration_ms,
            type(exc).__name__,
        )
        raise GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="AI gateway is unreachable.",
            request_id=request_id,
        ) from exc
    except httpx.HTTPError as exc:
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        logger.warning(
            "Gateway transport error request_id=%s model=%s duration_ms=%s exc=%s",
            request_id,
            request.model,
            duration_ms,
            type(exc).__name__,
        )
        raise GatewayError(
            status_code=502,
            error_type="gateway_error",
            message="AI gateway transport error.",
            request_id=request_id,
        ) from exc

    duration_ms = round((time.monotonic() - started) * 1000, 1)
    logger.info(
        "Gateway call completed request_id=%s model=%s status=%s duration_ms=%s",
        request_id,
        request.model,
        status_for_log,
        duration_ms,
    )

    if response.status_code >= 400:
        raise _map_litellm_http_error(response.status_code, response.text, request_id)

    try:
        data = response.json()
        choices = data["choices"]
        first_msg = choices[0]["message"]
        content = str(first_msg.get("content", ""))
        usage_raw = data.get("usage") or {}
        usage = GatewayUsage(
            prompt_tokens=int(usage_raw.get("prompt_tokens", 0)),
            completion_tokens=int(usage_raw.get("completion_tokens", 0)),
            total_tokens=int(usage_raw.get("total_tokens", 0)),
        )
        resolved_model = str(data.get("model") or request.model)
    except Exception as exc:
        logger.warning(
            "Malformed gateway response request_id=%s model=%s exc=%s",
            request_id,
            request.model,
            type(exc).__name__,
        )
        raise GatewayError(
            status_code=502,
            error_type="gateway_error",
            message="AI gateway returned a malformed response.",
            request_id=request_id,
        ) from exc

    return GatewayChatResponse(
        request_id=request_id,
        model=resolved_model,
        content=content,
        usage=usage,
    )
