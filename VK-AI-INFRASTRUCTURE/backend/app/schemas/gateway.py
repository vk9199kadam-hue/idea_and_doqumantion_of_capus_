"""Standardized request, response, and error schemas for the LiteLLM gateway client."""

from typing import Literal
from pydantic import BaseModel, Field

GatewayErrorType = Literal[
    "invalid_model",
    "gateway_unavailable",
    "gateway_timeout",
    "gateway_error",
]


class ChatMessage(BaseModel):
    """Single chat message passed to the gateway."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = Field(..., min_length=1)


class GatewayChatRequest(BaseModel):
    """Normalized internal chat completion request."""

    model: str = Field(..., min_length=1, max_length=128)
    messages: list[ChatMessage] = Field(..., min_length=1)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=1, le=32768)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=32768)
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = Field(
        default=None
    )
    request_id: str | None = Field(default=None, max_length=128)
    trace_id: str | None = Field(default=None, max_length=128)

    def effective_max_tokens(self, default_max_tokens: int) -> int:
        """Normalize max_tokens and max_completion_tokens to one effective bound."""
        candidates = [v for v in (self.max_tokens, self.max_completion_tokens) if v is not None]
        if candidates:
            return min(candidates)
        return default_max_tokens


class GatewayUsage(BaseModel):
    """Normalized token usage counts (reasoning tokens are never double-counted)."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0


class GatewayChatResponse(BaseModel):
    """Standardized chat completion response returned by llm_gateway."""

    request_id: str
    model: str
    content: str
    usage: GatewayUsage
    reasoning_content: str | None = None


class GatewayErrorDetail(BaseModel):
    """Sanitized gateway error payload (never leaks keys or upstream traces)."""

    type: GatewayErrorType
    message: str
    request_id: str


class GatewayErrorResponse(BaseModel):
    """Top-level standardized VK gateway error envelope."""

    error: GatewayErrorDetail
