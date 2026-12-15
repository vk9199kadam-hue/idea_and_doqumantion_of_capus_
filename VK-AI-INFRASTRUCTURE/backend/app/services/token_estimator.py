"""Offline-first input token estimator and output reservation clamper (Phase 6.3).

Design rules:
- Zero outbound network downloads or runtime calls to external model hubs.
- Prefers a pinned offline tokenizer when pre-bundled locally (configured via
  OFFLINE_TOKENIZER_ASSET_DIR / pinned tokenizer manifest).
- Falls back deterministically to a conservative worst-case UTF-8 byte ceiling plus
  explicit message/structured-part framing overhead (never claiming UTF-8 bytes / 3
  as an upper bound).
- Rejects unsupported or malformed representations (empty message lists, multimodal
  images/audio, tool_calls/function_call payloads, unknown roles) rather than
  estimating them optimistically.
"""

from dataclasses import dataclass
import logging
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from app.core.config import Settings

logger = logging.getLogger(__name__)

ESTIMATOR_VERSION = "step6-v1.0-offline"
SUPPORTED_MESSAGE_ROLES: frozenset[str] = frozenset({"system", "user", "assistant", "tool"})
_ALLOWED_MSG_KEYS: frozenset[str] = frozenset({"role", "content", "name"})
_REJECTED_MSG_KEYS: frozenset[str] = frozenset(
    {"tool_calls", "function_call", "audio", "attachments", "images", "media"}
)

# Framing constants covering ChatML-style role wrappers (<|im_start|>role\n...<|im_end|>)
# and assistant turn priming without underestimating small or empty-string messages.
PER_MESSAGE_FRAMING_TOKENS = 12
CONVERSATION_PRIMING_TOKENS = 16
STRUCTURED_TEXT_PART_OVERHEAD_TOKENS = 4


@dataclass(frozen=True)
class TokenizerCompatibilitySpec:
    """Pinned offline tokenizer version and compatible VK campus model aliases."""

    tokenizer_family: str
    pinned_library: str
    pinned_version: str
    compatible_models: tuple[str, ...]


PINNED_TOKENIZER_MANIFEST: dict[str, TokenizerCompatibilitySpec] = {
    "qwen-bpe-offline": TokenizerCompatibilitySpec(
        tokenizer_family="qwen-bpe-offline",
        pinned_library="tokenizers",
        pinned_version="0.21.1-offline",
        compatible_models=(
            "vk-campus-default",
            "vk-campus-fast",
            "vk-campus-reasoning",
            "vk-demo-qwen35",
        ),
    ),
    "test-bpe-offline": TokenizerCompatibilitySpec(
        tokenizer_family="test-bpe-offline",
        pinned_library="conservative-byte-fallback",
        pinned_version=ESTIMATOR_VERSION,
        compatible_models=("vk-test-default", "vk-test-fast"),
    ),
}


class UnsupportedMessageRepresentationError(ValueError):
    """Raised when input messages contain unsupported, multimodal, tool-call, or malformed payloads."""


class OutputTokenLimitExceededError(ValueError):
    """Raised when requested output tokens are non-positive or exceed hard limits when strict."""


@dataclass(frozen=True)
class TokenEstimate:
    """Structured token reservation estimate produced strictly offline."""

    model: str
    estimated_input_tokens: int
    effective_max_output_tokens: int
    reserved_total_tokens: int
    estimation_method: str
    estimator_version: str
    used_fallback: bool
    tokenizer_family: str


LocalTokenizerEncodeFn = Callable[[str], Sequence[int]]
_LOCAL_TOKENIZER_HOOK: Callable[[str], tuple[str, LocalTokenizerEncodeFn] | None] | None = None


def _default_local_tokenizer_lookup(model: str) -> tuple[str, LocalTokenizerEncodeFn] | None:
    """Attempt strictly offline local tokenizer load without any network I/O.

    In minimal offline containers where external tokenizer assets/wheels are not bundled,
    returns None cleanly so estimation falls back to conservative UTF-8 byte ceiling.
    """
    _ = model
    asset_dir = Path(__file__).resolve().parent / "tokenizer_assets"
    if not asset_dir.is_dir():
        return None
    # Reserved hook for pre-bundled offline tokenizer.json manifests in production images.
    return None


def _extract_msg_field(msg: Any, key: str, default: Any = None) -> Any:
    if isinstance(msg, Mapping):
        return msg.get(key, default)
    return getattr(msg, key, default)


def _iter_normalized_message_texts(messages: Sequence[Any]) -> list[tuple[str, list[str]]]:
    """Validate message sequence strictly and extract (role, text_chunks) or raise."""
    if not isinstance(messages, Sequence) or isinstance(messages, (str, bytes)) or len(messages) == 0:
        raise UnsupportedMessageRepresentationError("messages must be a non-empty list.")

    normalized: list[tuple[str, list[str]]] = []
    for idx, msg in enumerate(messages):
        if isinstance(msg, Mapping):
            keys = {str(k) for k in msg.keys()}
            bad_explicit = keys & _REJECTED_MSG_KEYS
            if bad_explicit:
                raise UnsupportedMessageRepresentationError(
                    f"Message {idx} contains unsupported fields: {sorted(bad_explicit)}."
                )
            unknown_keys = keys - _ALLOWED_MSG_KEYS
            if unknown_keys:
                raise UnsupportedMessageRepresentationError(
                    f"Message {idx} contains unsupported fields: {sorted(unknown_keys)}."
                )
        else:
            for attr in _REJECTED_MSG_KEYS:
                if getattr(msg, attr, None) is not None:
                    raise UnsupportedMessageRepresentationError(
                        f"Message {idx} contains unsupported attribute '{attr}'."
                    )

        role = _extract_msg_field(msg, "role")
        if not isinstance(role, str) or role not in SUPPORTED_MESSAGE_ROLES:
            raise UnsupportedMessageRepresentationError(
                f"Message {idx} has invalid or unsupported role."
            )

        raw_name = _extract_msg_field(msg, "name")
        chunks: list[str] = []
        if raw_name is not None:
            if not isinstance(raw_name, str):
                raise UnsupportedMessageRepresentationError(
                    f"Message {idx} field 'name' must be a string."
                )
            chunks.append(raw_name)

        content = _extract_msg_field(msg, "content")
        if isinstance(content, str):
            chunks.append(content)
        elif isinstance(content, list):
            if len(content) == 0:
                raise UnsupportedMessageRepresentationError(
                    f"Message {idx} structured content list cannot be empty."
                )
            for part_idx, part in enumerate(content):
                if not isinstance(part, Mapping):
                    raise UnsupportedMessageRepresentationError(
                        f"Message {idx} content part {part_idx} must be a mapping."
                    )
                part_type = part.get("type")
                if part_type != "text":
                    raise UnsupportedMessageRepresentationError(
                        f"Message {idx} content part {part_idx} uses unsupported type '{part_type}'."
                    )
                text_val = part.get("text")
                if not isinstance(text_val, str):
                    raise UnsupportedMessageRepresentationError(
                        f"Message {idx} text part {part_idx} must contain a string 'text'."
                    )
                extra_part_keys = {str(k) for k in part.keys()} - {"type", "text"}
                if extra_part_keys:
                    raise UnsupportedMessageRepresentationError(
                        f"Message {idx} text part {part_idx} has unsupported fields: {sorted(extra_part_keys)}."
                    )
                chunks.append(text_val)
        else:
            raise UnsupportedMessageRepresentationError(
                f"Message {idx} 'content' must be a string or supported text-only list."
            )

        normalized.append((role, chunks))
    return normalized


def _conservative_byte_tokens(role: str, chunks: list[str]) -> int:
    """Upper-bound byte token count: 1 token per UTF-8 byte plus explicit framing overhead."""
    role_bytes = len(role.encode("utf-8"))
    content_bytes = sum(len(chunk.encode("utf-8")) for chunk in chunks)
    extra_parts = max(0, len(chunks) - 1) * STRUCTURED_TEXT_PART_OVERHEAD_TOKENS
    return PER_MESSAGE_FRAMING_TOKENS + role_bytes + content_bytes + extra_parts


def resolve_effective_max_output_tokens(
    *,
    requested_max_tokens: int | None,
    requested_max_completion_tokens: int | None,
    policy_max_output_tokens: int,
    deployment_ceiling_max_output_tokens: int,
    default_max_tokens: int,
    clamp_exceeding_requests: bool = True,
) -> int:
    """Normalize requested output cap and enforce policy & deployment safety ceilings."""
    if policy_max_output_tokens < 1 or deployment_ceiling_max_output_tokens < 1:
        raise OutputTokenLimitExceededError("Output token limits must be >= 1.")

    effective_cap = min(policy_max_output_tokens, deployment_ceiling_max_output_tokens)
    explicit = [v for v in (requested_max_tokens, requested_max_completion_tokens) if v is not None]
    for candidate in explicit:
        if isinstance(candidate, bool) or not isinstance(candidate, int) or candidate < 1:
            raise OutputTokenLimitExceededError("Requested max_tokens must be a positive integer.")

    chosen = min(explicit) if explicit else int(default_max_tokens)
    if chosen < 1:
        raise OutputTokenLimitExceededError("Effective max_tokens must be >= 1.")

    if not clamp_exceeding_requests and chosen > effective_cap:
        raise OutputTokenLimitExceededError(
            f"Requested output tokens ({chosen}) exceeds permitted maximum ({effective_cap})."
        )
    return min(chosen, effective_cap)


def estimate_chat_tokens_offline(
    *,
    model: str,
    messages: Sequence[Any],
    requested_max_tokens: int | None = None,
    requested_max_completion_tokens: int | None = None,
    policy_max_output_tokens: int,
    settings: Settings,
    clamp_exceeding_requests: bool = True,
    local_tokenizer_lookup: Callable[[str], tuple[str, LocalTokenizerEncodeFn] | None] | None = None,
) -> TokenEstimate:
    """Estimate input + clamped output reservation tokens deterministically and strictly offline."""
    if not isinstance(model, str) or not model.strip():
        raise UnsupportedMessageRepresentationError("Model alias must be a non-empty string.")
    cleaned_model = model.strip()

    normalized_messages = _iter_normalized_message_texts(messages)
    effective_output = resolve_effective_max_output_tokens(
        requested_max_tokens=requested_max_tokens,
        requested_max_completion_tokens=requested_max_completion_tokens,
        policy_max_output_tokens=policy_max_output_tokens,
        deployment_ceiling_max_output_tokens=settings.step6_ceiling_max_output_tokens,
        default_max_tokens=settings.litellm_default_max_tokens,
        clamp_exceeding_requests=clamp_exceeding_requests,
    )

    lookup_fn = local_tokenizer_lookup or _LOCAL_TOKENIZER_HOOK or _default_local_tokenizer_lookup
    tokenizer_pair = lookup_fn(cleaned_model)

    if tokenizer_pair is not None:
        family, encode_fn = tokenizer_pair
        try:
            total_input = CONVERSATION_PRIMING_TOKENS
            for role, chunks in normalized_messages:
                role_tokens = len(encode_fn(role))
                content_tokens = sum(len(encode_fn(chunk)) for chunk in chunks)
                extra_parts = max(0, len(chunks) - 1) * STRUCTURED_TEXT_PART_OVERHEAD_TOKENS
                total_input += PER_MESSAGE_FRAMING_TOKENS + role_tokens + content_tokens + extra_parts
            return TokenEstimate(
                model=cleaned_model,
                estimated_input_tokens=total_input,
                effective_max_output_tokens=effective_output,
                reserved_total_tokens=total_input + effective_output,
                estimation_method="pinned_local_tokenizer",
                estimator_version=ESTIMATOR_VERSION,
                used_fallback=False,
                tokenizer_family=family,
            )
        except Exception as exc:
            logger.warning(
                "Local tokenizer invocation failed (%s); falling back to conservative UTF-8 byte bound.",
                type(exc).__name__,
            )

    total_input = CONVERSATION_PRIMING_TOKENS + sum(
        _conservative_byte_tokens(role, chunks) for role, chunks in normalized_messages
    )
    return TokenEstimate(
        model=cleaned_model,
        estimated_input_tokens=total_input,
        effective_max_output_tokens=effective_output,
        reserved_total_tokens=total_input + effective_output,
        estimation_method="conservative_utf8_byte_fallback",
        estimator_version=ESTIMATOR_VERSION,
        used_fallback=True,
        tokenizer_family="utf8-byte-worst-case",
    )
