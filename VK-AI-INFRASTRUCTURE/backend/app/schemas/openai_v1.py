"""OpenAI-compatible /v1/* request and response schemas (Phase H3B)."""

from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.schemas.gateway import ChatMessage, GatewayChatRequest


class OpenAIStreamOptions(BaseModel):
    """Restricted stream_options object accepted on POST /v1/chat/completions."""

    model_config = ConfigDict(extra="forbid")

    include_usage: bool | None = None


class OpenAIChatMessage(ChatMessage):
    """Validated chat message for OpenAI /v1/chat/completions (forbids tool_calls/multimodal)."""

    model_config = ConfigDict(extra="forbid")


class OpenAIChatCompletionRequest(BaseModel):
    """Strictly validated OpenAI-compatible chat completion payload."""

    model_config = ConfigDict(extra="forbid")

    model: str = Field(..., min_length=1, max_length=128)
    messages: list[OpenAIChatMessage] = Field(..., min_length=1)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    max_tokens: int | None = Field(default=None, ge=1, le=32768)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=32768)
    stream: bool = False
    stream_options: OpenAIStreamOptions | None = None
    stop: str | list[str] | None = None
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0)
    reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = None
    n: int | None = Field(default=None, ge=1, le=1)

    @field_validator("stop")
    @classmethod
    def _validate_stop(cls, v: str | list[str] | None) -> str | list[str] | None:
        if v is None:
            return None
        if isinstance(v, str):
            if not v or len(v) > 256:
                raise ValueError("stop sequence must be 1..256 characters.")
            return v
        if not v or len(v) > 4:
            raise ValueError("stop list must contain 1..4 sequences.")
        for item in v:
            if not isinstance(item, str) or not item or len(item) > 256:
                raise ValueError("Each stop sequence must be 1..256 characters.")
        return v

    def to_gateway_request(self) -> GatewayChatRequest:
        """Convert validated /v1 payload into normalized GatewayChatRequest."""
        return GatewayChatRequest(
            model=self.model,
            messages=[ChatMessage(role=m.role, content=m.content) for m in self.messages],
            temperature=self.temperature,
            top_p=self.top_p,
            max_tokens=self.max_tokens,
            max_completion_tokens=self.max_completion_tokens,
            stream=self.stream,
            stop=self.stop,
            presence_penalty=self.presence_penalty,
            frequency_penalty=self.frequency_penalty,
            reasoning_effort=self.reasoning_effort,
        )


class OpenAIModelCard(BaseModel):
    """Sanitized OpenAI /v1/models item (never exposes upstream URLs, IDs, or secrets)."""

    id: str
    object: Literal["model"] = "model"
    created: int
    owned_by: str = "vk-campus-ai"


class OpenAIModelListResponse(BaseModel):
    """OpenAI-compatible GET /v1/models response envelope."""

    object: Literal["list"] = "list"
    data: list[OpenAIModelCard]


class OpenAIErrorObject(BaseModel):
    """OpenAI-style error detail body."""

    message: str
    type: str
    param: str | None = None
    code: str | None = None


class OpenAIErrorResponse(BaseModel):
    """Top-level OpenAI-compatible error envelope."""

    error: OpenAIErrorObject
