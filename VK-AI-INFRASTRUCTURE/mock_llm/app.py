"""Deterministic OpenAI-compatible mock LLM server for Step 2 testing (no GPU)."""

import asyncio
from collections import defaultdict
import json
import os
import time
from typing import Any
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="VK Mock LLM Upstream", version="0.1.0")

MOCK_TIMEOUT_SECONDS = float(os.environ.get("MOCK_TIMEOUT_SECONDS", "50.0"))

_lock = asyncio.Lock()
_call_counts: dict[str, int] = defaultdict(int)


@app.get("/health")
async def health() -> dict[str, str]:
    """Liveness/readiness endpoint for Docker healthcheck."""
    return {"status": "ok"}


@app.get("/v1/models")
async def list_models() -> dict[str, Any]:
    """Minimal OpenAI-compatible models list."""
    models = [
        "vk-campus-default",
        "vk-campus-fast",
        "vk-campus-reasoning",
        "vk-test-success",
        "vk-test-timeout",
        "vk-test-unavailable",
        "vk-test-malformed",
    ]
    return {
        "object": "list",
        "data": [{"id": m, "object": "model", "owned_by": "vk-mock"} for m in models],
    }


@app.get("/_test/stats")
async def get_stats() -> dict[str, dict[str, int]]:
    """Return per-model upstream call counts for zero-retry verification."""
    async with _lock:
        return {"calls_by_model": dict(_call_counts)}


@app.post("/_test/reset")
async def reset_stats() -> dict[str, str]:
    """Reset per-model upstream call counters."""
    async with _lock:
        _call_counts.clear()
    return {"status": "reset"}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request) -> Response:
    """Deterministic OpenAI chat completion behavior keyed by model alias."""
    payload: dict[str, Any] = await request.json()
    model = str(payload.get("model", ""))

    async with _lock:
        _call_counts[model] += 1

    if model == "vk-test-timeout":
        await asyncio.sleep(MOCK_TIMEOUT_SECONDS)
        return JSONResponse(
            status_code=504,
            content={"error": {"message": "Mock upstream simulated timeout", "type": "timeout"}},
        )

    if model == "vk-test-unavailable":
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": "Mock upstream temporarily unavailable",
                    "type": "service_unavailable",
                }
            },
        )

    if model == "vk-test-malformed":
        return Response(
            content="{malformed-non-json-response",
            media_type="application/json",
            status_code=200,
        )

    messages = payload.get("messages") or []
    last_content = ""
    if isinstance(messages, list) and messages:
        last_msg = messages[-1]
        if isinstance(last_msg, dict):
            last_content = str(last_msg.get("content", ""))

    max_tokens = payload.get("max_tokens") or payload.get("max_completion_tokens") or 256
    prompt_tokens = max(1, len(last_content.split())) + 8
    completion_tokens = min(int(max_tokens), 12)
    reply_text = f"[mock:{model}] {last_content}".strip()

    if bool(payload.get("stream", False)):
        chunk_id = f"chatcmpl-mock-{int(time.time() * 1000)}"
        created = int(time.time())
        words = reply_text.split(" ")

        async def _mock_sse():
            for idx, word in enumerate(words):
                piece = word if idx == 0 else f" {word}"
                delta: dict[str, Any] = {"content": piece}
                if idx == 0:
                    delta["role"] = "assistant"
                chunk = {
                    "id": chunk_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
                yield f"data: {json.dumps(chunk)}\n\n"
                await asyncio.sleep(0.01)

            final_chunk = {
                "id": chunk_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                },
            }
            yield f"data: {json.dumps(final_chunk)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(_mock_sse(), media_type="text/event-stream")

    return JSONResponse(
        status_code=200,
        content={
            "id": f"chatcmpl-mock-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": reply_text,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )
