"""Integration tests for LiteLLM gateway routing, virtual keys, and FastAPI error mapping."""

import logging
import os
import httpx
import pytest
from httpx import AsyncClient

from app.core.config import get_settings
from app.schemas.gateway import ChatMessage, GatewayChatRequest
from app.services.llm_gateway import (
    GatewayError,
    build_gateway_client,
    invoke_chat_completion,
)

LITELLM_TEST_KEY = os.environ.get("LITELLM_TEST_KEY", "").strip()
MOCK_LLM_BASE_URL = os.environ.get("MOCK_LLM_BASE_URL", "http://mock_llm:8001").rstrip("/")

pytestmark = pytest.mark.skipif(
    not LITELLM_TEST_KEY,
    reason="LITELLM_TEST_KEY not set (run Step 2 validation with -e LITELLM_TEST_KEY=...)",
)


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
async def test_litellm_rejects_unauthenticated_and_invalid_key() -> None:
    settings = get_settings()
    async with httpx.AsyncClient(base_url=settings.litellm_base_url, timeout=10.0) as client:
        payload = {
            "model": "vk-campus-default",
            "messages": [{"role": "user", "content": "hello"}],
        }
        no_auth = await client.post("/v1/chat/completions", json=payload)
        assert no_auth.status_code == 401

        bad_key = await client.post(
            "/v1/chat/completions",
            json=payload,
            headers={"Authorization": "Bearer sk-invalid-vk-key"},
        )
        assert bad_key.status_code == 401


@pytest.mark.asyncio
async def test_litellm_virtual_key_model_allowlists_and_invalid_model() -> None:
    """Verify pinned LiteLLM allowlist status codes (403 on disallowed/unknown virtual key)."""
    settings = get_settings()
    gw_key = settings.litellm_gateway_key.get_secret_value().strip()
    assert gw_key, "LITELLM_GATEWAY_KEY must be configured in FastAPI runtime for Step 2."

    async with httpx.AsyncClient(base_url=settings.litellm_base_url, timeout=10.0) as client:
        # LITELLM_GATEWAY_KEY cannot invoke test-only aliases
        disallowed = await client.post(
            "/v1/chat/completions",
            json={"model": "vk-test-success", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {gw_key}"},
        )
        assert disallowed.status_code == 403

        # LITELLM_GATEWAY_KEY calling an unknown alias also yields 403 key_model_access_denied
        unknown = await client.post(
            "/v1/chat/completions",
            json={"model": "vk-test-invalid", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {gw_key}"},
        )
        assert unknown.status_code == 403

        # LITELLM_TEST_KEY cannot invoke campus production aliases
        test_cross = await client.post(
            "/v1/chat/completions",
            json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {LITELLM_TEST_KEY}"},
        )
        assert test_cross.status_code == 403


@pytest.mark.asyncio
async def test_fastapi_gateway_routes_campus_aliases_and_normalizes_max_tokens(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = get_settings()
    await _reset_mock_stats()

    secret_prompt = "SECRET_PROMPT_DO_NOT_LOG_12345"
    async with build_gateway_client(settings) as gw_client:
        with caplog.at_level(logging.INFO, logger="app.services.llm_gateway"):
            for alias in ("vk-campus-default", "vk-campus-fast", "vk-campus-reasoning"):
                req = GatewayChatRequest(
                    model=alias,
                    messages=[ChatMessage(role="user", content=secret_prompt)],
                    max_tokens=100,
                    max_completion_tokens=64,
                    request_id=f"req-{alias}",
                )
                resp = await invoke_chat_completion(req, settings, client_override=gw_client)
                assert resp.request_id == f"req-{alias}"
                assert resp.model == alias
                assert f"[mock:{alias}]" in resp.content
                assert resp.usage.prompt_tokens > 0
                assert resp.usage.completion_tokens > 0
                assert resp.usage.total_tokens == resp.usage.prompt_tokens + resp.usage.completion_tokens

    stats = await _get_mock_stats()
    assert stats == {
        "vk-campus-default": 1,
        "vk-campus-fast": 1,
        "vk-campus-reasoning": 1,
    }

    gw_key = settings.litellm_gateway_key.get_secret_value()
    for record in caplog.records:
        msg = record.getMessage()
        assert secret_prompt not in msg
        assert gw_key not in msg
        assert LITELLM_TEST_KEY not in msg


@pytest.mark.asyncio
async def test_fastapi_gateway_normalizes_invalid_model_to_400() -> None:
    settings = get_settings()
    async with build_gateway_client(settings) as gw_client:
        for bad_model in ("vk-test-invalid", "vk-test-success"):
            req = GatewayChatRequest(
                model=bad_model,
                messages=[ChatMessage(role="user", content="hello")],
                request_id=f"req-invalid-{bad_model}",
            )
            with pytest.raises(GatewayError) as exc_info:
                await invoke_chat_completion(req, settings, client_override=gw_client)
            err = exc_info.value
            assert err.status_code == 400
            assert err.error_type == "invalid_model"
            assert err.request_id == f"req-invalid-{bad_model}"


@pytest.mark.asyncio
async def test_fastapi_gateway_handles_503_conn_refused_malformed_with_zero_retries() -> None:
    settings = get_settings()
    await _reset_mock_stats()

    async with build_gateway_client(settings) as gw_client:
        # 1. Upstream HTTP 503 -> 503 gateway_unavailable
        req_503 = GatewayChatRequest(
            model="vk-test-unavailable",
            messages=[ChatMessage(role="user", content="hello")],
            request_id="req-503",
        )
        with pytest.raises(GatewayError) as exc_503:
            await invoke_chat_completion(
                req_503,
                settings,
                api_key_override=LITELLM_TEST_KEY,
                client_override=gw_client,
            )
        assert exc_503.value.status_code == 503
        assert exc_503.value.error_type == "gateway_unavailable"

        # 2. Upstream TCP connection refused (independent from HTTP 503) -> 503 gateway_unavailable
        req_conn = GatewayChatRequest(
            model="vk-test-conn-refused",
            messages=[ChatMessage(role="user", content="hello")],
            request_id="req-conn-refused",
        )
        with pytest.raises(GatewayError) as exc_conn:
            await invoke_chat_completion(
                req_conn,
                settings,
                api_key_override=LITELLM_TEST_KEY,
                client_override=gw_client,
            )
        assert exc_conn.value.status_code == 503
        assert exc_conn.value.error_type == "gateway_unavailable"

        # 3. Upstream malformed non-JSON -> 502 gateway_error
        req_mal = GatewayChatRequest(
            model="vk-test-malformed",
            messages=[ChatMessage(role="user", content="hello")],
            request_id="req-malformed",
        )
        with pytest.raises(GatewayError) as exc_mal:
            await invoke_chat_completion(
                req_mal,
                settings,
                api_key_override=LITELLM_TEST_KEY,
                client_override=gw_client,
            )
        assert exc_mal.value.status_code == 502
        assert exc_mal.value.error_type == "gateway_error"

    stats = await _get_mock_stats()
    assert stats.get("vk-test-unavailable") == 1
    assert stats.get("vk-test-malformed") == 1


@pytest.mark.asyncio
async def test_fastapi_gateway_handles_real_litellm_timeout_with_zero_retries() -> None:
    """Verify deterministic >45s upstream delay triggers LiteLLM 408 -> FastAPI 504 with 1 hit."""
    settings = get_settings()
    await _reset_mock_stats()

    async with build_gateway_client(settings) as gw_client:
        req_timeout = GatewayChatRequest(
            model="vk-test-timeout",
            messages=[ChatMessage(role="user", content="slow")],
            request_id="req-timeout",
        )
        with pytest.raises(GatewayError) as exc_to:
            await invoke_chat_completion(
                req_timeout,
                settings,
                api_key_override=LITELLM_TEST_KEY,
                client_override=gw_client,
            )
        assert exc_to.value.status_code == 504
        assert exc_to.value.error_type == "gateway_timeout"

    stats = await _get_mock_stats()
    assert stats.get("vk-test-timeout") == 1


@pytest.mark.asyncio
async def test_fastapi_gateway_client_transport_error_normalization() -> None:
    """Verify FastAPI's direct httpx transport exceptions normalize cleanly."""
    settings = get_settings()
    req = GatewayChatRequest(
        model="vk-campus-default",
        messages=[ChatMessage(role="user", content="hi")],
        request_id="req-transport",
    )

    def _raise_read_timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    def _raise_connect_error(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    def _return_non_json(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=200, text="<html>not json</html>")

    async with httpx.AsyncClient(
        base_url="http://litellm:4000",
        transport=httpx.MockTransport(_raise_read_timeout),
    ) as client_rt:
        with pytest.raises(GatewayError) as exc_rt:
            await invoke_chat_completion(req, settings, client_override=client_rt)
        assert exc_rt.value.status_code == 504
        assert exc_rt.value.error_type == "gateway_timeout"

    async with httpx.AsyncClient(
        base_url="http://litellm:4000",
        transport=httpx.MockTransport(_raise_connect_error),
    ) as client_ce:
        with pytest.raises(GatewayError) as exc_ce:
            await invoke_chat_completion(req, settings, client_override=client_ce)
        assert exc_ce.value.status_code == 503
        assert exc_ce.value.error_type == "gateway_unavailable"

    async with httpx.AsyncClient(
        base_url="http://litellm:4000",
        transport=httpx.MockTransport(_return_non_json),
    ) as client_nj:
        with pytest.raises(GatewayError) as exc_nj:
            await invoke_chat_completion(req, settings, client_override=client_nj)
        assert exc_nj.value.status_code == 502
        assert exc_nj.value.error_type == "gateway_error"


@pytest.mark.asyncio
async def test_dev_gateway_route_disabled_by_default_and_admin_key_absent(
    async_client: AsyncClient,
) -> None:
    resp = await async_client.post(
        "/_dev/gateway/chat",
        json={"model": "vk-campus-default", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 404
    assert "LITELLM_ADMIN_KEY" not in os.environ
