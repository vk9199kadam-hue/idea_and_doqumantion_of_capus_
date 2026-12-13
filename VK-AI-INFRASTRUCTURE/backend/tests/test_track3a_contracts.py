"""Track 3A contract tests for allowlists, reasoning effort, and non-double-counted usage."""

import json
from pathlib import Path
import httpx
import pytest

from app.core.config import Settings, get_settings
from app.schemas.gateway import ChatMessage, GatewayChatRequest
from app.services.llm_gateway import GatewayError, invoke_chat_completion


def test_allowed_gateway_models_defaults_and_wildcard_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default production allowlist excludes vk-demo-qwen35 and strips wildcard '*'."""
    assert (
        Settings.model_fields["allowed_gateway_models"].default
        == "vk-campus-default,vk-campus-fast,vk-campus-reasoning"
    )
    base = get_settings()
    monkeypatch.delenv("ALLOWED_GATEWAY_MODELS", raising=False)
    prod_settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
    )
    assert prod_settings.parsed_allowed_gateway_models == {
        "vk-campus-default",
        "vk-campus-fast",
        "vk-campus-reasoning",
    }

    wildcard_settings = Settings(
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        allowed_gateway_models="vk-campus-default, *, vk-demo-qwen35",
    )
    assert "*" not in wildcard_settings.parsed_allowed_gateway_models
    assert wildcard_settings.parsed_allowed_gateway_models == {
        "vk-campus-default",
        "vk-demo-qwen35",
    }


@pytest.mark.asyncio
async def test_production_allowlist_rejects_demo_alias_before_upstream_call() -> None:
    """Production settings reject vk-demo-qwen35 at FastAPI with zero upstream calls."""
    base = get_settings()
    prod_settings = Settings(
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        litellm_gateway_key="sk-prod-dummy",
        allowed_gateway_models="vk-campus-default,vk-campus-fast,vk-campus-reasoning",
    )

    called = False

    def _must_not_be_called(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(status_code=200, json={})

    async with httpx.AsyncClient(
        base_url="http://litellm:4000",
        transport=httpx.MockTransport(_must_not_be_called),
    ) as client:
        req = GatewayChatRequest(
            model="vk-demo-qwen35",
            messages=[ChatMessage(role="user", content="hello")],
            request_id="req-prod-reject",
        )
        with pytest.raises(GatewayError) as exc_info:
            await invoke_chat_completion(req, prod_settings, client_override=client)

    assert not called
    assert exc_info.value.status_code == 400
    assert exc_info.value.error_type == "invalid_model"
    assert exc_info.value.request_id == "req-prod-reject"


@pytest.mark.asyncio
async def test_reasoning_effort_forwarded_and_reasoning_tokens_not_double_counted() -> None:
    """Reasoning tokens already inside completion_tokens must never be counted twice."""
    base = get_settings()
    laptop_settings = Settings(
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        litellm_gateway_key="sk-laptop-dummy",
        allowed_gateway_models="vk-campus-default,vk-campus-fast,vk-campus-reasoning,vk-demo-qwen35",
    )

    seen_payloads: list[dict[str, object]] = []

    def _mock_reasoning_response(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            status_code=200,
            json={
                "model": "vk-demo-qwen35",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Four",
                            "reasoning_content": "2+2=4",
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 270,
                    "completion_tokens_details": {"reasoning_tokens": 250},
                },
            },
        )

    async with httpx.AsyncClient(
        base_url="http://litellm:4000",
        transport=httpx.MockTransport(_mock_reasoning_response),
    ) as client:
        req = GatewayChatRequest(
            model="vk-demo-qwen35",
            messages=[ChatMessage(role="user", content="2+2?")],
            reasoning_effort="low",
            max_tokens=512,
            request_id="req-reasoning-usage",
        )
        resp = await invoke_chat_completion(req, laptop_settings, client_override=client)

    assert len(seen_payloads) == 1
    assert seen_payloads[0]["reasoning_effort"] == "low"
    assert resp.content == "Four"
    assert resp.reasoning_content == "2+2=4"
    assert resp.usage.prompt_tokens == 20
    assert resp.usage.completion_tokens == 270
    assert resp.usage.reasoning_tokens == 250
    # Must equal prompt (20) + completion (270) = 290, NOT 20 + 270 + 250 = 540
    assert resp.usage.total_tokens == 290


@pytest.mark.asyncio
async def test_ollama_missing_model_or_connect_error_maps_to_503_zero_retry() -> None:
    """Upstream Ollama missing-model/connect errors normalize to 503 with zero retries."""
    base = get_settings()
    laptop_settings = Settings(
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        litellm_gateway_key="sk-laptop-dummy",
        allowed_gateway_models="vk-campus-default,vk-campus-fast,vk-campus-reasoning,vk-demo-qwen35",
    )

    attempts = 0

    def _ollama_500(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            status_code=500,
            json={
                "error": {
                    "type": "api_connection_error",
                    "message": "litellm.APIConnectionError: OllamaException - model 'qwen3.5:2b' not found",
                }
            },
        )

    async with httpx.AsyncClient(
        base_url="http://litellm:4000",
        transport=httpx.MockTransport(_ollama_500),
    ) as client:
        req = GatewayChatRequest(
            model="vk-demo-qwen35",
            messages=[ChatMessage(role="user", content="hello")],
            request_id="req-ollama-missing",
        )
        with pytest.raises(GatewayError) as exc_info:
            await invoke_chat_completion(req, laptop_settings, client_override=client)

    assert attempts == 1
    assert exc_info.value.status_code == 503
    assert exc_info.value.error_type == "gateway_unavailable"
    assert exc_info.value.request_id == "req-ollama-missing"
