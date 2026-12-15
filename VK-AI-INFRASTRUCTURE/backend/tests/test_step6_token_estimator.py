"""Phase 6.3 tests for offline input token estimation, fallback guarantees, and output clamping."""

import pytest

from app.core.config import Settings, get_settings
from app.schemas.gateway import ChatMessage
from app.services.token_estimator import (
    CONVERSATION_PRIMING_TOKENS,
    ESTIMATOR_VERSION,
    PER_MESSAGE_FRAMING_TOKENS,
    PINNED_TOKENIZER_MANIFEST,
    STRUCTURED_TEXT_PART_OVERHEAD_TOKENS,
    OutputTokenLimitExceededError,
    UnsupportedMessageRepresentationError,
    estimate_chat_tokens_offline,
    resolve_effective_max_output_tokens,
)


def _settings(**overrides: object) -> Settings:
    base = get_settings()
    params: dict[str, object] = {
        "_env_file": None,
        "database_url": base.database_url.get_secret_value(),
        "redis_url": base.redis_url.get_secret_value(),
    }
    params.update(overrides)
    return Settings(**params)


def test_pinned_tokenizer_manifest_and_preferred_local_tokenizer() -> None:
    assert "qwen-bpe-offline" in PINNED_TOKENIZER_MANIFEST
    spec = PINNED_TOKENIZER_MANIFEST["qwen-bpe-offline"]
    assert "vk-campus-default" in spec.compatible_models
    assert spec.pinned_version

    # Simulate an available local pinned tokenizer without any network call
    def fake_local_lookup(model: str):
        assert model == "vk-campus-default"
        return ("qwen-bpe-offline", lambda txt: [1] * max(1, len(txt.split())))

    est = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[ChatMessage(role="user", content="Hello campus world")],
        requested_max_tokens=512,
        policy_max_output_tokens=1024,
        settings=_settings(),
        local_tokenizer_lookup=fake_local_lookup,
    )
    assert est.used_fallback is False
    assert est.estimation_method == "pinned_local_tokenizer"
    assert est.tokenizer_family == "qwen-bpe-offline"
    assert est.estimator_version == ESTIMATOR_VERSION
    assert est.effective_max_output_tokens == 512
    assert est.reserved_total_tokens == est.estimated_input_tokens + 512


def test_offline_conservative_byte_fallback_for_utf8_empty_and_long_messages() -> None:
    s = _settings()

    # Empty string content still accounts for explicit framing + priming (> 0), never 0
    est_empty = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": ""}],
        policy_max_output_tokens=1024,
        settings=s,
    )
    assert est_empty.used_fallback is True
    assert est_empty.estimation_method == "conservative_utf8_byte_fallback"
    assert est_empty.estimated_input_tokens == CONVERSATION_PRIMING_TOKENS + PER_MESSAGE_FRAMING_TOKENS + len(b"user")

    # Multibyte UTF-8 (Devanagari + Emoji) must not underestimate below raw UTF-8 byte count
    multibyte = "नमस्ते 🚀 कॉलेज AI"
    raw_bytes = len(multibyte.encode("utf-8"))
    est_multi = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": multibyte}],
        policy_max_output_tokens=1024,
        settings=s,
    )
    assert est_multi.estimated_input_tokens >= raw_bytes + PER_MESSAGE_FRAMING_TOKENS + CONVERSATION_PRIMING_TOKENS

    # Long message scales conservatively >= byte count
    long_text = "x" * 10000
    est_long = estimate_chat_tokens_offline(
        model="vk-campus-fast",
        messages=[ChatMessage(role="user", content=long_text)],
        policy_max_output_tokens=1024,
        settings=s,
    )
    assert est_long.estimated_input_tokens > 10000


def test_structured_text_content_overhead_and_unsupported_representations_rejected() -> None:
    s = _settings()

    # Supported structured text parts include per-part overhead + UTF-8 byte counts
    est_struct = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Part one"},
                    {"type": "text", "text": "Part two"},
                ],
            }
        ],
        policy_max_output_tokens=1024,
        settings=s,
    )
    expected_min = (
        CONVERSATION_PRIMING_TOKENS
        + PER_MESSAGE_FRAMING_TOKENS
        + len(b"user")
        + len(b"Part one")
        + len(b"Part two")
        + STRUCTURED_TEXT_PART_OVERHEAD_TOKENS
    )
    assert est_struct.estimated_input_tokens == expected_min

    # Unsupported / malformed inputs must raise UnsupportedMessageRepresentationError
    for bad_messages in (
        [],
        [{"role": "invalid_role", "content": "hi"}],
        [{"role": "user", "content": "hi", "tool_calls": [{"id": "t1"}]}],
        [{"role": "assistant", "content": "hi", "function_call": {"name": "f"}}],
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://x"}}]}],
        [{"role": "user", "content": [{"type": "input_audio", "data": "..."}]}],
        [{"role": "user", "content": []}],
        [{"role": "user", "content": None}],
        [{"role": "user", "content": "hi", "unexpected_key": 1}],
        [{"role": "user", "content": [{"type": "text", "text": "hi", "extra": 1}]}],
    ):
        with pytest.raises(UnsupportedMessageRepresentationError):
            estimate_chat_tokens_offline(
                model="vk-campus-default",
                messages=bad_messages,
                policy_max_output_tokens=1024,
                settings=s,
            )


def test_output_reservation_clamping_and_strict_rejection() -> None:
    s = _settings(
        step6_ceiling_max_output_tokens=2048,
        quota_tier1_default_max_output_tokens=2048,
        quota_role_admin_max_output_tokens=2048,
        litellm_default_max_tokens=1024,
    )

    # Clamped by policy (1024) below requested (4096) and deployment ceiling (2048)
    est_clamped = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=4096,
        policy_max_output_tokens=1024,
        settings=s,
        clamp_exceeding_requests=True,
    )
    assert est_clamped.effective_max_output_tokens == 1024

    # Clamped by deployment ceiling (2048) even if policy allows 4096
    est_ceiling_clamped = estimate_chat_tokens_offline(
        model="vk-campus-default",
        messages=[{"role": "user", "content": "Hello"}],
        requested_max_tokens=4096,
        policy_max_output_tokens=4096,
        settings=s,
        clamp_exceeding_requests=True,
    )
    assert est_ceiling_clamped.effective_max_output_tokens == 2048

    # Strict mode raises OutputTokenLimitExceededError when exceeding cap
    with pytest.raises(OutputTokenLimitExceededError):
        resolve_effective_max_output_tokens(
            requested_max_tokens=2048,
            requested_max_completion_tokens=None,
            policy_max_output_tokens=1024,
            deployment_ceiling_max_output_tokens=4096,
            default_max_tokens=1024,
            clamp_exceeding_requests=False,
        )
