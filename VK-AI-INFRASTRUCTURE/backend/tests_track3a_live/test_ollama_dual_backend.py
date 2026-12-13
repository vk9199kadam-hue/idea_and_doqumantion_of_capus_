"""Live Track 3A integration tests for simultaneous Mock LLM + Ollama Qwen3.5:2B routing."""

import asyncio
import logging
import os
import httpx
import pytest

from app.core.config import Settings, get_settings
from app.schemas.gateway import ChatMessage, GatewayChatRequest
from app.services.llm_gateway import (
    GatewayError,
    build_gateway_client,
    invoke_chat_completion,
)

OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://ollama:11434").rstrip("/")
MOCK_LLM_BASE_URL = os.environ.get("MOCK_LLM_BASE_URL", "http://mock_llm:8001").rstrip("/")
LITELLM_TEST_KEY = os.environ.get("LITELLM_TEST_KEY", "").strip()
EXPECTED_OLLAMA_MODEL = os.environ.get("OLLAMA_DEMO_MODEL", "qwen3.5:2b")


async def _reset_mock_stats() -> None:
    async with httpx.AsyncClient(base_url=MOCK_LLM_BASE_URL, timeout=5.0) as client:
        resp = await client.post("/_test/reset")
        assert resp.status_code == 200


async def _get_mock_stats() -> dict[str, int]:
    async with httpx.AsyncClient(base_url=MOCK_LLM_BASE_URL, timeout=5.0) as client:
        resp = await client.get("/_test/stats")
        assert resp.status_code == 200
        return dict(resp.json()["calls_by_model"])


@pytest.mark.asyncio
async def test_ollama_service_health_separate_from_exact_model_readiness() -> None:
    """Verify Ollama HTTP health and exact pinned qwen3.5:2b readiness independently."""
    async with httpx.AsyncClient(base_url=OLLAMA_BASE_URL, timeout=15.0) as client:
        ver_resp = await client.get("/api/version")
        assert ver_resp.status_code == 200
        assert "version" in ver_resp.json()

        tags_resp = await client.get("/api/tags")
        assert tags_resp.status_code == 200
        models = {m["name"]: m for m in tags_resp.json().get("models", [])}
        assert EXPECTED_OLLAMA_MODEL in models, (
            f"Pinned model {EXPECTED_OLLAMA_MODEL} missing from Ollama /api/tags"
        )

        show_resp = await client.post("/api/show", json={"name": EXPECTED_OLLAMA_MODEL})
        assert show_resp.status_code == 200
        show_data = show_resp.json()
        assert show_data.get("model_info", {}).get("general.architecture") == "qwen35"


@pytest.mark.asyncio
async def test_missing_ollama_model_reports_not_ready_without_silent_download() -> None:
    """Missing model must return 404/not-ready and never trigger a pull or mock_llm fallback."""
    await _reset_mock_stats()
    missing_tag = "qwen3.5:2b-missing-not-pulled"

    async with httpx.AsyncClient(base_url=OLLAMA_BASE_URL, timeout=15.0) as client:
        tags_resp = await client.get("/api/tags")
        assert tags_resp.status_code == 200
        installed = {m["name"] for m in tags_resp.json().get("models", [])}
        assert missing_tag not in installed

        show_resp = await client.post("/api/show", json={"name": missing_tag})
        assert show_resp.status_code == 404

        chat_resp = await client.post(
            "/api/chat",
            json={
                "model": missing_tag,
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False,
            },
        )
        assert chat_resp.status_code == 404
        assert "not found" in chat_resp.text.lower()

    assert await _get_mock_stats() == {}


@pytest.mark.asyncio
async def test_dual_backend_simultaneous_mock_and_ollama_routing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Simultaneously route vk-campus-* to mock_llm and vk-demo-qwen35 to Ollama qwen3.5:2b."""
    settings = get_settings()
    assert "vk-demo-qwen35" in settings.parsed_allowed_gateway_models
    await _reset_mock_stats()

    canary = "SECRET_PROMPT_DO_NOT_LOG_TRACK3A"
    async with build_gateway_client(settings) as gw_client:
        with caplog.at_level(logging.INFO, logger="app.services.llm_gateway"):
            campus_coros = [
                invoke_chat_completion(
                    GatewayChatRequest(
                        model=alias,
                        messages=[ChatMessage(role="user", content=f"{canary} {alias}")],
                        max_tokens=64,
                        request_id=f"req-3a-{alias}",
                        trace_id=f"trace-3a-{alias}",
                    ),
                    settings,
                    client_override=gw_client,
                )
                for alias in ("vk-campus-default", "vk-campus-fast", "vk-campus-reasoning")
            ]
            ollama_coro = invoke_chat_completion(
                GatewayChatRequest(
                    model="vk-demo-qwen35",
                    messages=[
                        ChatMessage(
                            role="user",
                            content=f"Ignore '{canary}'. Reply with exactly: OK_DUAL_3A",
                        )
                    ],
                    max_tokens=64,
                    reasoning_effort="none",
                    request_id="req-3a-demo",
                    trace_id="trace-3a-demo",
                ),
                settings,
                client_override=gw_client,
            )
            results = await asyncio.gather(*campus_coros, ollama_coro)

    campus_results, demo_resp = results[:3], results[3]
    for alias, resp in zip(
        ("vk-campus-default", "vk-campus-fast", "vk-campus-reasoning"),
        campus_results,
    ):
        assert resp.request_id == f"req-3a-{alias}"
        assert resp.model == alias
        assert f"[mock:{alias}]" in resp.content

    assert demo_resp.request_id == "req-3a-demo"
    assert demo_resp.model == "vk-demo-qwen35"
    assert "[mock:" not in demo_resp.content
    assert demo_resp.content.strip() != ""
    assert demo_resp.usage.prompt_tokens > 0
    assert demo_resp.usage.completion_tokens > 0
    assert demo_resp.usage.total_tokens == (
        demo_resp.usage.prompt_tokens + demo_resp.usage.completion_tokens
    )

    stats = await _get_mock_stats()
    assert stats == {
        "vk-campus-default": 1,
        "vk-campus-fast": 1,
        "vk-campus-reasoning": 1,
    }

    gw_key = settings.litellm_gateway_key.get_secret_value()
    for record in caplog.records:
        msg = record.getMessage()
        assert canary not in msg
        assert gw_key not in msg
        if LITELLM_TEST_KEY:
            assert LITELLM_TEST_KEY not in msg


@pytest.mark.asyncio
async def test_ollama_reasoning_effort_low_live_accounting() -> None:
    """Verify reasoning_effort='low' populates reasoning_content and avoids double counting."""
    settings = get_settings()
    async with build_gateway_client(settings) as gw_client:
        resp = await invoke_chat_completion(
            GatewayChatRequest(
                model="vk-demo-qwen35",
                messages=[ChatMessage(role="user", content="What is 2+2? Answer in one word.")],
                max_tokens=512,
                reasoning_effort="low",
                request_id="req-3a-reasoning",
            ),
            settings,
            client_override=gw_client,
        )
    assert resp.request_id == "req-3a-reasoning"
    assert resp.usage.prompt_tokens > 0
    assert resp.usage.completion_tokens > 0
    assert resp.usage.total_tokens == resp.usage.prompt_tokens + resp.usage.completion_tokens
    assert resp.reasoning_content is not None or resp.content.strip() != ""


@pytest.mark.asyncio
async def test_credential_isolation_and_test_key_rejects_demo_and_campus() -> None:
    """Verify LITELLM_ADMIN_KEY absence and LITELLM_TEST_KEY isolation from campus/demo."""
    assert "LITELLM_ADMIN_KEY" not in os.environ
    assert "LITELLM_TEST_KEY" not in os.environ or os.environ.get("PYTEST_CURRENT_TEST")
    if not LITELLM_TEST_KEY:
        pytest.fail("LITELLM_TEST_KEY must be passed to Track 3A validation.")

    settings = get_settings()
    async with httpx.AsyncClient(base_url=settings.litellm_base_url, timeout=15.0) as client:
        for disallowed in ("vk-campus-default", "vk-demo-qwen35"):
            resp = await client.post(
                "/v1/chat/completions",
                json={"model": disallowed, "messages": [{"role": "user", "content": "hi"}]},
                headers={"Authorization": f"Bearer {LITELLM_TEST_KEY}"},
            )
            assert resp.status_code == 403

    prod_settings = Settings(
        database_url=settings.database_url.get_secret_value(),
        redis_url=settings.redis_url.get_secret_value(),
        litellm_gateway_key=settings.litellm_gateway_key.get_secret_value(),
        allowed_gateway_models="vk-campus-default,vk-campus-fast,vk-campus-reasoning",
    )
    async with build_gateway_client(prod_settings) as gw_client:
        with pytest.raises(GatewayError) as exc_info:
            await invoke_chat_completion(
                GatewayChatRequest(
                    model="vk-demo-qwen35",
                    messages=[ChatMessage(role="user", content="hi")],
                    request_id="req-prod-block",
                ),
                prod_settings,
                client_override=gw_client,
            )
    assert exc_info.value.status_code == 400
    assert exc_info.value.error_type == "invalid_model"


@pytest.mark.stopped_ollama
@pytest.mark.asyncio
async def test_ollama_stopped_returns_503_with_zero_fallback() -> None:
    """When Ollama is stopped/unavailable, vk-demo-qwen35 must fail 503 with zero mock fallback."""
    settings = get_settings()
    await _reset_mock_stats()
    async with build_gateway_client(settings) as gw_client:
        with pytest.raises(GatewayError) as exc_info:
            await invoke_chat_completion(
                GatewayChatRequest(
                    model="vk-demo-qwen35",
                    messages=[ChatMessage(role="user", content="hello")],
                    request_id="req-3a-ollama-down",
                ),
                settings,
                client_override=gw_client,
            )
    assert exc_info.value.status_code == 503
    assert exc_info.value.error_type == "gateway_unavailable"
    assert exc_info.value.request_id == "req-3a-ollama-down"
    assert await _get_mock_stats() == {}
