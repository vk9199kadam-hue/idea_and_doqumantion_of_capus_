"""Async LiteLLM gateway client with zero-retry policy and normalized error mapping."""

from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import time
from typing import Any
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
_RUNTIME_ALLOWED_MODELS_CTX: ContextVar[tuple[str, ...] | None] = ContextVar(
    "vk_runtime_allowed_models",
    default=None,
)


@contextmanager
def runtime_allowed_models_scope(models: Iterable[str] | None) -> Iterator[None]:
    """Bind resolved dynamic model aliases for the duration of one chat request."""
    scoped = tuple(sorted(set(models))) if models is not None else None
    token = _RUNTIME_ALLOWED_MODELS_CTX.set(scoped)
    try:
        yield
    finally:
        _RUNTIME_ALLOWED_MODELS_CTX.reset(token)


class GatewayError(Exception):
    """Sanitized gateway failure mapped to VK's normalized HTTP error contract."""

    def __init__(
        self,
        *,
        status_code: int,
        error_type: GatewayErrorType,
        message: str,
        request_id: str,
        ambiguous_upstream_outcome: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.message = message
        self.request_id = request_id
        self.ambiguous_upstream_outcome = ambiguous_upstream_outcome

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
            ambiguous_upstream_outcome=True,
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
            ambiguous_upstream_outcome=False,
        )

    if status_code == 503:
        return GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="Upstream inference service is temporarily unavailable.",
            request_id=request_id,
            ambiguous_upstream_outcome=False,
        )

    if status_code == 500 and (
        "connection error" in err_msg_lower
        or "apiconnectionerror" in err_msg_lower
        or "connection refused" in err_msg_lower
        or "connection reset" in err_msg_lower
        or "connecterror" in err_msg_lower
        or "all connection attempts failed" in err_msg_lower
        or "name or service not known" in err_msg_lower
        or "temporary failure in name resolution" in err_msg_lower
        or ("ollamaexception" in err_msg_lower and "not found" in err_msg_lower)
    ):
        return GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="Upstream inference service connection failed.",
            request_id=request_id,
            ambiguous_upstream_outcome=False,
        )

    return GatewayError(
        status_code=502,
        error_type="gateway_error",
        message="AI gateway returned an unexpected upstream error.",
        request_id=request_id,
        ambiguous_upstream_outcome=True,
    )


def _build_litellm_payload(
    request: GatewayChatRequest,
    settings: Settings,
    *,
    stream: bool,
) -> dict[str, Any]:
    """Construct an OpenAI-compatible payload for LiteLLM without forwarding unvalidated keys."""
    payload: dict[str, Any] = {
        "model": request.model,
        "messages": [m.model_dump() for m in request.messages],
        "max_tokens": request.effective_max_tokens(settings.litellm_default_max_tokens),
    }
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.top_p is not None:
        payload["top_p"] = request.top_p
    if request.stop is not None:
        payload["stop"] = request.stop
    if request.presence_penalty is not None:
        payload["presence_penalty"] = request.presence_penalty
    if request.frequency_penalty is not None:
        payload["frequency_penalty"] = request.frequency_penalty
    if request.reasoning_effort is not None:
        payload["reasoning_effort"] = request.reasoning_effort
    if stream:
        payload["stream"] = True
        payload["stream_options"] = {"include_usage": True}
    return payload


def _parse_usage_dict(usage_raw: object) -> GatewayUsage:
    """Validate and normalize OpenAI/LiteLLM usage dict without double-counting reasoning tokens."""
    if not isinstance(usage_raw, dict):
        raise ValueError("Gateway response is missing required usage object.")
    raw_prompt = usage_raw.get("prompt_tokens")
    raw_completion = usage_raw.get("completion_tokens")
    if (
        isinstance(raw_prompt, bool)
        or isinstance(raw_completion, bool)
        or not isinstance(raw_prompt, int)
        or not isinstance(raw_completion, int)
        or raw_prompt < 0
        or raw_completion < 0
    ):
        raise ValueError(
            "Gateway response usage must include non-negative integer prompt_tokens and completion_tokens."
        )
    prompt_tokens = raw_prompt
    completion_tokens = raw_completion
    details = usage_raw.get("completion_tokens_details") or {}
    if isinstance(details, dict) and details.get("reasoning_tokens") is not None:
        raw_reasoning = details["reasoning_tokens"]
    else:
        raw_reasoning = usage_raw.get("reasoning_tokens")
    if raw_reasoning is None:
        reasoning_tokens = 0
    else:
        if isinstance(raw_reasoning, bool) or not isinstance(raw_reasoning, int) or raw_reasoning < 0:
            raise ValueError("Gateway response reasoning_tokens must be a non-negative integer.")
        reasoning_tokens = raw_reasoning
    # completion_tokens already includes reasoning_tokens in OpenAI/LiteLLM schemas;
    # never add reasoning_tokens a second time.
    raw_total = usage_raw.get("total_tokens")
    if raw_total is not None and (
        isinstance(raw_total, bool) or not isinstance(raw_total, int) or raw_total < 0
    ):
        raise ValueError("Gateway response total_tokens must be a non-negative integer.")
    total_tokens = (
        raw_total if raw_total is not None else (prompt_tokens + completion_tokens)
    )
    if total_tokens < prompt_tokens + completion_tokens:
        total_tokens = prompt_tokens + completion_tokens
    return GatewayUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=total_tokens,
    )


def _validate_and_resolve_gateway_call(
    request: GatewayChatRequest,
    settings: Settings,
    *,
    api_key_override: str | None,
    allowed_models_override: set[str] | tuple[str, ...] | None,
) -> tuple[str, str, str]:
    request_id = request.request_id or str(uuid.uuid4())
    trace_id = request.trace_id or request_id

    if api_key_override is None:
        scoped_models = _RUNTIME_ALLOWED_MODELS_CTX.get()
        allowed_models = (
            tuple(sorted(allowed_models_override))
            if allowed_models_override is not None
            else (
                scoped_models
                if scoped_models is not None
                else settings.parsed_allowed_gateway_models
            )
        )
        if request.model not in allowed_models:
            raise GatewayError(
                status_code=400,
                error_type="invalid_model",
                message="Requested model alias is invalid or not permitted in this deployment profile.",
                request_id=request_id,
            )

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
    return request_id, trace_id, gateway_key


@dataclass(frozen=True)
class GatewayStreamChunk:
    """Single parsed OpenAI SSE chunk with sanitized public model alias."""

    raw_payload: dict[str, Any]
    usage: GatewayUsage | None = None


class GatewayStreamSession:
    """Managed streaming connection to LiteLLM yielding parsed OpenAI SSE chunks."""

    def __init__(
        self,
        *,
        request_id: str,
        model: str,
        response: httpx.Response,
        stream_cm: Any,
        started: float,
    ) -> None:
        self.request_id = request_id
        self.model = model
        self.response = response
        self._stream_cm = stream_cm
        self.started = started
        self.final_usage: GatewayUsage | None = None
        self.saw_done: bool = False
        self.chunks_received: int = 0
        self._closed: bool = False

    async def iter_events(self) -> AsyncIterator[GatewayStreamChunk]:
        """Yield parsed SSE events incrementally without buffering the full response."""
        try:
            async for raw_line in self.response.aiter_lines():
                line = raw_line.strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str:
                    continue
                if data_str == "[DONE]":
                    self.saw_done = True
                    break
                try:
                    parsed = json.loads(data_str)
                except ValueError as exc:
                    raise GatewayError(
                        status_code=502,
                        error_type="gateway_error",
                        message="AI gateway returned a malformed SSE JSON chunk.",
                        request_id=self.request_id,
                        ambiguous_upstream_outcome=True,
                    ) from exc

                if not isinstance(parsed, dict):
                    raise GatewayError(
                        status_code=502,
                        error_type="gateway_error",
                        message="AI gateway returned a non-object SSE chunk.",
                        request_id=self.request_id,
                        ambiguous_upstream_outcome=True,
                    )
                if isinstance(parsed.get("error"), dict):
                    raise GatewayError(
                        status_code=502,
                        error_type="gateway_error",
                        message="AI gateway reported an upstream error during streaming.",
                        request_id=self.request_id,
                        ambiguous_upstream_outcome=True,
                    )

                sanitized = dict(parsed)
                sanitized["model"] = self.model

                chunk_usage: GatewayUsage | None = None
                if sanitized.get("usage") is not None:
                    try:
                        chunk_usage = _parse_usage_dict(sanitized["usage"])
                    except ValueError as exc:
                        raise GatewayError(
                            status_code=502,
                            error_type="gateway_error",
                            message="AI gateway returned invalid usage metadata in stream.",
                            request_id=self.request_id,
                            ambiguous_upstream_outcome=True,
                        ) from exc
                    self.final_usage = chunk_usage
                    sanitized["usage"] = {
                        "prompt_tokens": chunk_usage.prompt_tokens,
                        "completion_tokens": chunk_usage.completion_tokens,
                        "total_tokens": chunk_usage.total_tokens,
                        "completion_tokens_details": {
                            "reasoning_tokens": chunk_usage.reasoning_tokens
                        },
                    }

                self.chunks_received += 1
                yield GatewayStreamChunk(raw_payload=sanitized, usage=chunk_usage)
        except GatewayError:
            raise
        except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
            logger.warning(
                "Gateway stream timed out request_id=%s model=%s exc=%s",
                self.request_id,
                self.model,
                type(exc).__name__,
            )
            raise GatewayError(
                status_code=504,
                error_type="gateway_timeout",
                message="AI gateway stream timed out.",
                request_id=self.request_id,
                ambiguous_upstream_outcome=True,
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning(
                "Gateway stream transport interrupted request_id=%s model=%s exc=%s",
                self.request_id,
                self.model,
                type(exc).__name__,
            )
            raise GatewayError(
                status_code=502,
                error_type="gateway_error",
                message="AI gateway stream interrupted before completion.",
                request_id=self.request_id,
                ambiguous_upstream_outcome=True,
            ) from exc

        if not self.saw_done:
            raise GatewayError(
                status_code=502,
                error_type="gateway_error",
                message="AI gateway stream ended prematurely before [DONE].",
                request_id=self.request_id,
                ambiguous_upstream_outcome=True,
            )

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            await self._stream_cm.__aexit__(None, None, None)


async def open_chat_completion_stream(
    request: GatewayChatRequest,
    settings: Settings,
    *,
    api_key_override: str | None = None,
    client_override: httpx.AsyncClient | None = None,
    allowed_models_override: set[str] | tuple[str, ...] | None = None,
) -> GatewayStreamSession:
    """Open an unbuffered streaming chat completion connection to LiteLLM."""
    request_id, trace_id, gateway_key = _validate_and_resolve_gateway_call(
        request,
        settings,
        api_key_override=api_key_override,
        allowed_models_override=allowed_models_override,
    )
    client = client_override or get_gateway_client()
    payload = _build_litellm_payload(request, settings, stream=True)
    headers = {
        "Authorization": f"Bearer {gateway_key}",
        "X-Request-ID": request_id,
        "X-VK-Trace-Id": trace_id,
    }

    started = time.monotonic()
    stream_cm = client.stream("POST", "/v1/chat/completions", json=payload, headers=headers)
    try:
        response = await stream_cm.__aenter__()
    except httpx.PoolTimeout as exc:
        raise GatewayError(
            status_code=504,
            error_type="gateway_timeout",
            message="AI gateway request timed out waiting for a connection.",
            request_id=request_id,
            ambiguous_upstream_outcome=False,
        ) from exc
    except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
        raise GatewayError(
            status_code=504,
            error_type="gateway_timeout",
            message="AI gateway request timed out.",
            request_id=request_id,
            ambiguous_upstream_outcome=True,
        ) from exc
    except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
        raise GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="AI gateway is unreachable.",
            request_id=request_id,
            ambiguous_upstream_outcome=False,
        ) from exc
    except httpx.NetworkError as exc:
        raise GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="AI gateway connection interrupted.",
            request_id=request_id,
            ambiguous_upstream_outcome=True,
        ) from exc
    except httpx.HTTPError as exc:
        raise GatewayError(
            status_code=502,
            error_type="gateway_error",
            message="AI gateway transport error.",
            request_id=request_id,
            ambiguous_upstream_outcome=True,
        ) from exc

    if response.status_code >= 400:
        try:
            body_bytes = await response.aread()
            body_text = body_bytes.decode("utf-8", errors="replace")
        finally:
            with suppress(Exception):
                await stream_cm.__aexit__(None, None, None)
        raise _map_litellm_http_error(response.status_code, body_text, request_id)

    return GatewayStreamSession(
        request_id=request_id,
        model=request.model,
        response=response,
        stream_cm=stream_cm,
        started=started,
    )


async def invoke_chat_completion(
    request: GatewayChatRequest,
    settings: Settings,
    *,
    api_key_override: str | None = None,
    client_override: httpx.AsyncClient | None = None,
    allowed_models_override: set[str] | tuple[str, ...] | None = None,
) -> GatewayChatResponse:
    """Send one non-retried chat completion request to LiteLLM over gateway_net."""
    request_id, trace_id, gateway_key = _validate_and_resolve_gateway_call(
        request,
        settings,
        api_key_override=api_key_override,
        allowed_models_override=allowed_models_override,
    )

    client = client_override or get_gateway_client()
    payload = _build_litellm_payload(request, settings, stream=False)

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
    except httpx.PoolTimeout as exc:
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        logger.warning(
            "Gateway connection pool timed out request_id=%s model=%s duration_ms=%s exc=%s",
            request_id,
            request.model,
            duration_ms,
            type(exc).__name__,
        )
        raise GatewayError(
            status_code=504,
            error_type="gateway_timeout",
            message="AI gateway request timed out waiting for a connection.",
            request_id=request_id,
            ambiguous_upstream_outcome=False,
        ) from exc
    except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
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
            ambiguous_upstream_outcome=True,
        ) from exc
    except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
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
            ambiguous_upstream_outcome=False,
        ) from exc
    except httpx.NetworkError as exc:
        duration_ms = round((time.monotonic() - started) * 1000, 1)
        logger.warning(
            "Gateway network error after connect request_id=%s model=%s duration_ms=%s exc=%s",
            request_id,
            request.model,
            duration_ms,
            type(exc).__name__,
        )
        raise GatewayError(
            status_code=503,
            error_type="gateway_unavailable",
            message="AI gateway connection interrupted.",
            request_id=request_id,
            ambiguous_upstream_outcome=True,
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
            ambiguous_upstream_outcome=True,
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
        content = str(first_msg.get("content") or "")
        reasoning_raw = first_msg.get("reasoning_content")
        reasoning_content = str(reasoning_raw) if reasoning_raw is not None else None
        usage = _parse_usage_dict(data.get("usage"))
        resolved_model = request.model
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
            ambiguous_upstream_outcome=True,
        ) from exc

    return GatewayChatResponse(
        request_id=request_id,
        model=resolved_model,
        content=content,
        usage=usage,
        reasoning_content=reasoning_content,
    )
