"""Cryptographic Tier 1 / Tier 2 API key generation, HMAC-SHA256 hashing, and verification."""

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import hmac
import logging
import re
import secrets
import uuid
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, validate_hmac_secret_value
from app.models.api_keys import ApiKey, ApiKeyStatus, ApiKeyTier

logger = logging.getLogger(__name__)

TIER1_PREFIX_BASE = "vk-campus"
TIER2_PREFIX_BASE = "vk-user"
API_KEY_ID_HEX_BYTES = 6
API_KEY_SECRET_BYTES = 32

_PREFIX_PATTERN = re.compile(r"^(vk-campus|vk-user)-([0-9a-f]{12})$")
_SECRET_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_HEX64_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class ApiKeyConfigError(RuntimeError):
    """Raised when required API key HMAC configuration is missing, weak, or invalid."""


class ApiKeyFormatError(ValueError):
    """Raised when a candidate API key fails strict structural format validation."""


class ApiKeyPersistenceError(RuntimeError):
    """Raised when persisting an API key record fails, without leaking sensitive data."""


@dataclass(frozen=True)
class HmacKeyConfig:
    """Validated active and optional previous HMAC-SHA256 verification secrets."""

    current_version: int
    current_secret: bytes = field(repr=False)
    previous_version: int | None = None
    previous_secret: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ParsedApiKey:
    """Structurally validated API key components without database side effects."""

    tier: ApiKeyTier
    key_prefix: str
    key_id: str
    secret: str = field(repr=False)


@dataclass(frozen=True)
class GeneratedApiKey:
    """Newly generated API key material containing the one-time raw key and HMAC digest."""

    tier: ApiKeyTier
    key_prefix: str
    key_id: str
    raw_key: str = field(repr=False)
    key_hash: str = field(repr=False)
    hmac_key_version: int


def require_hmac_config(settings: Settings) -> HmacKeyConfig:
    """Load and strictly validate API_KEY_HMAC_SECRET and optional previous rotation version."""
    try:
        current_secret = validate_hmac_secret_value(
            settings.api_key_hmac_secret.get_secret_value(),
            "API_KEY_HMAC_SECRET",
            required=True,
        )
        current_version = int(settings.api_key_hmac_key_version)
        if current_version < 1:
            raise ValueError("API_KEY_HMAC_KEY_VERSION must be >= 1.")

        raw_prev = settings.api_key_hmac_previous_secret.get_secret_value().strip()
        prev_version = settings.api_key_hmac_previous_version
        previous_secret: bytes | None = None
        if raw_prev:
            previous_secret = validate_hmac_secret_value(
                raw_prev,
                "API_KEY_HMAC_PREVIOUS_SECRET",
                required=True,
            )
            if prev_version is None or prev_version < 1 or prev_version >= current_version:
                raise ValueError(
                    "API_KEY_HMAC_PREVIOUS_VERSION must be >= 1 and strictly less than API_KEY_HMAC_KEY_VERSION."
                )
            if hmac.compare_digest(previous_secret, current_secret):
                raise ValueError(
                    "API_KEY_HMAC_PREVIOUS_SECRET must differ from API_KEY_HMAC_SECRET."
                )
        elif prev_version is not None:
            raise ValueError(
                "API_KEY_HMAC_PREVIOUS_SECRET must be set when API_KEY_HMAC_PREVIOUS_VERSION is set."
            )
    except ValueError as exc:
        raise ApiKeyConfigError(str(exc)) from exc

    return HmacKeyConfig(
        current_version=current_version,
        current_secret=current_secret,
        previous_version=prev_version if previous_secret is not None else None,
        previous_secret=previous_secret,
    )


def parse_api_key(raw_key: str) -> ParsedApiKey:
    """Validate raw API key structure before any HMAC computation or DB query."""
    if not isinstance(raw_key, str) or not raw_key or raw_key.strip() != raw_key:
        raise ApiKeyFormatError("Malformed API key format.")
    if raw_key.count(".") != 1:
        raise ApiKeyFormatError("Malformed API key format.")

    prefix_part, secret_part = raw_key.split(".", 1)
    prefix_match = _PREFIX_PATTERN.fullmatch(prefix_part)
    if prefix_match is None or _SECRET_PATTERN.fullmatch(secret_part) is None:
        raise ApiKeyFormatError("Malformed API key format.")

    tier_root, key_id = prefix_match.group(1), prefix_match.group(2)
    tier = ApiKeyTier.TIER1 if tier_root == TIER1_PREFIX_BASE else ApiKeyTier.TIER2
    return ParsedApiKey(
        tier=tier,
        key_prefix=prefix_part,
        key_id=key_id,
        secret=secret_part,
    )


def is_valid_api_key_format(raw_key: str) -> bool:
    """Return True iff raw_key matches the strict Tier 1 or Tier 2 key syntax."""
    try:
        parse_api_key(raw_key)
        return True
    except ApiKeyFormatError:
        return False


def compute_api_key_hmac(raw_key: str, hmac_secret: bytes) -> str:
    """Compute lowercase 64-char hex HMAC-SHA256 digest of a structurally valid API key."""
    parse_api_key(raw_key)
    if len(hmac_secret) < 32:
        raise ApiKeyConfigError("HMAC secret material must be at least 32 bytes.")
    return hmac.new(hmac_secret, raw_key.encode("utf-8"), hashlib.sha256).hexdigest()


def _select_secret_for_version(config: HmacKeyConfig, version: int) -> bytes | None:
    if version == config.current_version:
        return config.current_secret
    if (
        config.previous_secret is not None
        and config.previous_version is not None
        and version == config.previous_version
    ):
        return config.previous_secret
    return None


def hash_api_key(
    raw_key: str, settings: Settings, *, version: int | None = None
) -> tuple[str, int]:
    """Hash a valid API key with the active (or explicit configured) HMAC secret version."""
    parse_api_key(raw_key)
    config = require_hmac_config(settings)
    target_version = config.current_version if version is None else int(version)
    secret_bytes = _select_secret_for_version(config, target_version)
    if secret_bytes is None:
        raise ApiKeyConfigError(
            f"Requested HMAC key version {target_version} is not configured."
        )
    return compute_api_key_hmac(raw_key, secret_bytes), target_version


def generate_api_key_material(tier: ApiKeyTier, settings: Settings) -> GeneratedApiKey:
    """Generate a fresh CSPRNG Tier 1/2 raw API key and its versioned HMAC-SHA256 digest."""
    config = require_hmac_config(settings)
    if isinstance(tier, str):
        tier = ApiKeyTier(tier)

    prefix_root = TIER1_PREFIX_BASE if tier == ApiKeyTier.TIER1 else TIER2_PREFIX_BASE
    key_id = secrets.token_hex(API_KEY_ID_HEX_BYTES)
    secret_part = secrets.token_urlsafe(API_KEY_SECRET_BYTES)
    key_prefix = f"{prefix_root}-{key_id}"
    raw_key = f"{key_prefix}.{secret_part}"

    # Verify generated string conforms strictly to parser & DB prefix rules.
    parse_api_key(raw_key)
    key_hash = compute_api_key_hmac(raw_key, config.current_secret)
    return GeneratedApiKey(
        tier=tier,
        key_prefix=key_prefix,
        key_id=key_id,
        raw_key=raw_key,
        key_hash=key_hash,
        hmac_key_version=config.current_version,
    )


def verify_api_key_digest(
    raw_key: str,
    *,
    stored_hash: str,
    hmac_key_version: int,
    settings: Settings,
) -> bool:
    """Verify raw_key against stored_hash and hmac_key_version in constant time."""
    try:
        parse_api_key(raw_key)
    except ApiKeyFormatError:
        return False

    config = require_hmac_config(settings)
    if not isinstance(stored_hash, str) or _HEX64_PATTERN.fullmatch(stored_hash.lower()) is None:
        return False

    secret_bytes = _select_secret_for_version(config, int(hmac_key_version))
    if secret_bytes is None:
        return False

    expected_digest = compute_api_key_hmac(raw_key, secret_bytes)
    return hmac.compare_digest(expected_digest, stored_hash.lower())


def verify_api_key_against_record(
    raw_key: str, record: ApiKey, settings: Settings
) -> bool:
    """Verify raw_key cryptographically matches the persisted ApiKey ORM record."""
    try:
        parsed = parse_api_key(raw_key)
    except ApiKeyFormatError:
        return False

    config = require_hmac_config(settings)
    if parsed.tier.value != record.tier:
        return False
    if not hmac.compare_digest(parsed.key_prefix, record.key_prefix):
        return False
    secret_bytes = _select_secret_for_version(config, int(record.hmac_key_version))
    if secret_bytes is None:
        return False
    if not isinstance(record.key_hash, str) or _HEX64_PATTERN.fullmatch(record.key_hash.lower()) is None:
        return False

    expected_digest = compute_api_key_hmac(raw_key, secret_bytes)
    return hmac.compare_digest(expected_digest, record.key_hash.lower())


async def persist_generated_api_key(
    db: AsyncSession,
    *,
    tier: ApiKeyTier,
    name: str,
    settings: Settings,
    owner_user_id: uuid.UUID | None = None,
    service_name: str | None = None,
    description: str | None = None,
    allowed_models: list[str] | None = None,
    created_by_user_id: uuid.UUID | None = None,
    rotated_from_key_id: uuid.UUID | None = None,
    expires_at: datetime | None = None,
) -> tuple[ApiKey, str]:
    """Generate and persist a new ApiKey row (digest + version only), returning (record, raw_key)."""
    max_attempts = 3
    for attempt in range(max_attempts):
        generated = generate_api_key_material(tier, settings)
        record = ApiKey(
            key_hash=generated.key_hash,
            hmac_key_version=generated.hmac_key_version,
            key_prefix=generated.key_prefix,
            tier=generated.tier.value,
            status=ApiKeyStatus.ACTIVE.value,
            owner_user_id=owner_user_id,
            service_name=service_name,
            name=name,
            description=description,
            allowed_models=allowed_models,
            created_by_user_id=created_by_user_id,
            rotated_from_key_id=rotated_from_key_id,
            expires_at=expires_at,
        )
        try:
            async with db.begin_nested():
                db.add(record)
                await db.flush()
            return record, generated.raw_key
        except IntegrityError as exc:
            err_msg = str(getattr(exc, "orig", exc))
            if "uq_api_keys_key_hash" in err_msg and attempt < max_attempts - 1:
                continue
            logger.warning(
                "API key persistence rejected by database constraint (tier=%s).",
                generated.tier.value,
            )
            raise ApiKeyPersistenceError(
                "Unable to persist API key due to database constraint violation."
            ) from None
        except SQLAlchemyError:
            logger.error(
                "API key database persistence failed unexpectedly (tier=%s).",
                generated.tier.value,
            )
            raise ApiKeyPersistenceError(
                "Unable to persist API key due to a database error."
            ) from None

    raise ApiKeyPersistenceError("Unable to generate a unique API key record.")


async def lookup_and_verify_api_key(
    db: AsyncSession, raw_key: str, settings: Settings
) -> ApiKey | None:
    """Validate format, hash with configured HMAC version(s), look up ApiKey, and verify digest."""
    try:
        parse_api_key(raw_key)
    except ApiKeyFormatError:
        logger.debug("Rejected API key lookup before database query due to malformed format.")
        return None

    config = require_hmac_config(settings)
    candidate_hashes = [compute_api_key_hmac(raw_key, config.current_secret)]
    if config.previous_secret is not None:
        candidate_hashes.append(compute_api_key_hmac(raw_key, config.previous_secret))

    result = await db.execute(
        select(ApiKey).where(ApiKey.key_hash.in_(candidate_hashes))
    )
    record = result.scalar_one_or_none()
    if record is None:
        return None

    if not verify_api_key_against_record(raw_key, record, settings):
        return None
    return record
