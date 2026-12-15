"""Phase 5.3 focused tests for API key generation, HMAC-SHA256 storage, config hardening, and DB integration."""

import hashlib
import hmac
import logging
import re
import uuid
from pydantic import ValidationError
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.auth.api_keys import (
    ApiKeyConfigError,
    ApiKeyFormatError,
    ApiKeyPersistenceError,
    compute_api_key_hmac,
    generate_api_key_material,
    hash_api_key,
    is_valid_api_key_format,
    lookup_and_verify_api_key,
    parse_api_key,
    persist_generated_api_key,
    require_hmac_config,
    verify_api_key_against_record,
    verify_api_key_digest,
)
from app.core.config import Settings, get_settings
from app.models import ApiKey, ApiKeyTier, User

_TEST_HMAC_SECRET_V1 = "unit-test-hmac-v1-alpha-bravo-charlie-delta-2026-01"
_TEST_HMAC_SECRET_V2 = "unit-test-hmac-v2-echo-foxtrot-golf-hotel-2026-02"


def _hmac_settings(**overrides: object) -> Settings:
    base = get_settings()
    params: dict[str, object] = {
        "_env_file": None,
        "database_url": base.database_url.get_secret_value(),
        "redis_url": base.redis_url.get_secret_value(),
        "api_key_hmac_secret": _TEST_HMAC_SECRET_V1,
        "api_key_hmac_key_version": 1,
    }
    params.update(overrides)
    return Settings(**params)  # type: ignore[arg-type]


def test_tier1_and_tier2_key_generation_formats() -> None:
    settings = _hmac_settings()

    t1 = generate_api_key_material(ApiKeyTier.TIER1, settings)
    assert t1.tier == ApiKeyTier.TIER1
    assert re.fullmatch(r"^vk-campus-[0-9a-f]{12}$", t1.key_prefix) is not None
    assert re.fullmatch(r"^vk-campus-[0-9a-f]{12}\.[A-Za-z0-9_-]{43}$", t1.raw_key) is not None
    assert t1.raw_key.startswith(f"{t1.key_prefix}.")
    assert len(t1.key_hash) == 64
    assert t1.hmac_key_version == 1

    parsed_t1 = parse_api_key(t1.raw_key)
    assert parsed_t1.tier == ApiKeyTier.TIER1
    assert parsed_t1.key_prefix == t1.key_prefix
    assert parsed_t1.key_id == t1.key_id

    t2 = generate_api_key_material(ApiKeyTier.TIER2, settings)
    assert t2.tier == ApiKeyTier.TIER2
    assert re.fullmatch(r"^vk-user-[0-9a-f]{12}$", t2.key_prefix) is not None
    assert re.fullmatch(r"^vk-user-[0-9a-f]{12}\.[A-Za-z0-9_-]{43}$", t2.raw_key) is not None
    assert t2.raw_key.startswith(f"{t2.key_prefix}.")
    assert len(t2.key_hash) == 64
    assert t2.hmac_key_version == 1

    # repr() must never expose secret material
    assert t1.raw_key not in repr(t1)
    assert parsed_t1.secret not in repr(parsed_t1)


def test_secret_randomness_and_uniqueness() -> None:
    settings = _hmac_settings()
    raw_keys: set[str] = set()
    key_ids: set[str] = set()
    secrets_only: set[str] = set()
    hashes: set[str] = set()

    for _ in range(50):
        g1 = generate_api_key_material(ApiKeyTier.TIER1, settings)
        g2 = generate_api_key_material(ApiKeyTier.TIER2, settings)
        for gen in (g1, g2):
            parsed = parse_api_key(gen.raw_key)
            raw_keys.add(gen.raw_key)
            key_ids.add(gen.key_id)
            secrets_only.add(parsed.secret)
            hashes.add(gen.key_hash)

    assert len(raw_keys) == 100
    assert len(key_ids) == 100
    assert len(secrets_only) == 100
    assert len(hashes) == 100


def test_hmac_sha256_digest_generation_and_verification() -> None:
    settings = _hmac_settings()
    generated = generate_api_key_material(ApiKeyTier.TIER2, settings)

    expected_digest = hmac.new(
        _TEST_HMAC_SECRET_V1.encode("utf-8"),
        generated.raw_key.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    assert generated.key_hash == expected_digest
    assert compute_api_key_hmac(generated.raw_key, _TEST_HMAC_SECRET_V1.encode("utf-8")) == expected_digest
    digest2, version2 = hash_api_key(generated.raw_key, settings)
    assert digest2 == expected_digest
    assert version2 == 1

    assert (
        verify_api_key_digest(
            generated.raw_key,
            stored_hash=generated.key_hash,
            hmac_key_version=generated.hmac_key_version,
            settings=settings,
        )
        is True
    )

    # Tampered secret, tampered prefix/id, swapped tier, or corrupted digest must fail
    prefix, secret_part = generated.raw_key.split(".", 1)
    tampered_secret = f"{prefix}.{'A' if secret_part[0] != 'A' else 'B'}{secret_part[1:]}"
    swapped_tier = generated.raw_key.replace("vk-user-", "vk-campus-", 1)
    tampered_id = f"vk-user-{'0' * 12}.{secret_part}"

    for bad_key in (tampered_secret, swapped_tier, tampered_id):
        assert (
            verify_api_key_digest(
                bad_key,
                stored_hash=generated.key_hash,
                hmac_key_version=generated.hmac_key_version,
                settings=settings,
            )
            is False
        )

    assert (
        verify_api_key_digest(
            generated.raw_key,
            stored_hash=("0" * 64),
            hmac_key_version=generated.hmac_key_version,
            settings=settings,
        )
        is False
    )


def test_constant_time_hmac_compare_digest_used(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _hmac_settings()
    generated = generate_api_key_material(ApiKeyTier.TIER1, settings)

    calls: list[tuple[str | bytes, str | bytes]] = []
    real_compare = hmac.compare_digest

    def _spy_compare(a: str | bytes, b: str | bytes) -> bool:
        calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(hmac, "compare_digest", _spy_compare)
    assert (
        verify_api_key_digest(
            generated.raw_key,
            stored_hash=generated.key_hash,
            hmac_key_version=generated.hmac_key_version,
            settings=settings,
        )
        is True
    )
    assert len(calls) >= 1
    assert any(a == generated.key_hash and b == generated.key_hash for a, b in calls)


def test_missing_and_short_or_placeholder_hmac_secrets_rejected() -> None:
    base = get_settings()

    # Missing HMAC secret in dev/default config fails closed on any API key operation
    missing_settings = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        api_key_hmac_secret="",
    )
    with pytest.raises(ApiKeyConfigError):
        require_hmac_config(missing_settings)
    with pytest.raises(ApiKeyConfigError):
        generate_api_key_material(ApiKeyTier.TIER1, missing_settings)

    # Missing HMAC secret in production fails startup validation cleanly
    prod_missing = Settings(
        _env_file=None,
        database_url=base.database_url.get_secret_value(),
        redis_url=base.redis_url.get_secret_value(),
        app_env="production",
        auth_cookie_secure=True,
        api_key_hmac_secret="",
    )
    with pytest.raises(ValueError):
        prod_missing.validate_production_hmac_security()

    # Short (< 32 bytes), whitespace, low-entropy, or known placeholder secrets rejected immediately
    bad_secrets = (
        "short-secret-only-31-bytes-1234",
        "   short   ",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "secret",
        "change_me_to_some_random_string_at_least_32_bytes",
        "replace_with_csprng_32_byte_secret_never_use_in_production",
        "dev-secret-do-not-use-in-real-deployment-0001",
    )
    for bad in bad_secrets:
        with pytest.raises(ValidationError):
            _hmac_settings(api_key_hmac_secret=bad)


def test_hmac_version_rotation_window_and_validation() -> None:
    settings_v1 = _hmac_settings(
        api_key_hmac_secret=_TEST_HMAC_SECRET_V1,
        api_key_hmac_key_version=1,
    )
    v1_key = generate_api_key_material(ApiKeyTier.TIER1, settings_v1)

    # Rotate to version 2 while keeping version 1 in previous secret config
    settings_v2 = _hmac_settings(
        api_key_hmac_secret=_TEST_HMAC_SECRET_V2,
        api_key_hmac_key_version=2,
        api_key_hmac_previous_secret=_TEST_HMAC_SECRET_V1,
        api_key_hmac_previous_version=1,
    )
    assert (
        verify_api_key_digest(
            v1_key.raw_key,
            stored_hash=v1_key.key_hash,
            hmac_key_version=1,
            settings=settings_v2,
        )
        is True
    )
    # Version mismatch must fail even if digest existed under v1
    assert (
        verify_api_key_digest(
            v1_key.raw_key,
            stored_hash=v1_key.key_hash,
            hmac_key_version=2,
            settings=settings_v2,
        )
        is False
    )

    # Newly created key under v2 uses version 2 and current secret
    v2_key = generate_api_key_material(ApiKeyTier.TIER2, settings_v2)
    assert v2_key.hmac_key_version == 2
    assert (
        verify_api_key_digest(
            v2_key.raw_key,
            stored_hash=v2_key.key_hash,
            hmac_key_version=2,
            settings=settings_v2,
        )
        is True
    )

    # Dropping previous secret cleanly invalidates retired v1 key
    settings_v2_only = _hmac_settings(
        api_key_hmac_secret=_TEST_HMAC_SECRET_V2,
        api_key_hmac_key_version=2,
    )
    assert (
        verify_api_key_digest(
            v1_key.raw_key,
            stored_hash=v1_key.key_hash,
            hmac_key_version=1,
            settings=settings_v2_only,
        )
        is False
    )

    # Inconsistent previous version configuration rejected
    with pytest.raises(ValidationError):
        _hmac_settings(
            api_key_hmac_secret=_TEST_HMAC_SECRET_V2,
            api_key_hmac_key_version=2,
            api_key_hmac_previous_secret=_TEST_HMAC_SECRET_V1,
            api_key_hmac_previous_version=2,
        )
    with pytest.raises(ValidationError):
        _hmac_settings(
            api_key_hmac_secret=_TEST_HMAC_SECRET_V2,
            api_key_hmac_key_version=2,
            api_key_hmac_previous_secret="",
            api_key_hmac_previous_version=1,
        )


@pytest.mark.asyncio
async def test_malformed_keys_rejected_before_database_lookup() -> None:
    settings = _hmac_settings()

    class _FailIfQueriedSession:
        async def execute(self, *_args: object, **_kwargs: object) -> object:
            raise AssertionError("Database lookup must not run for malformed API keys.")

    malformed_samples = (
        "",
        "   ",
        "vk-campus-0123456789ab",
        f"vk-campus-0123456789ab.{'a' * 43} ",
        f" vk-user-0123456789ab.{'a' * 43}",
        f"vk-admin-0123456789ab.{'a' * 43}",
        f"vk-campus-0123456789AZ.{'a' * 43}",  # uppercase/non-hex in 12-hex id
        "vk-user-0123456789ab.too_short_secret",
        f"vk-user-0123456789ab.{'a' * 42}$",  # invalid character
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signaturepart",  # 3-part JWT
    )

    fake_db = _FailIfQueriedSession()
    for bad in malformed_samples:
        assert is_valid_api_key_format(bad) is False
        with pytest.raises(ApiKeyFormatError):
            parse_api_key(bad)
        result = await lookup_and_verify_api_key(fake_db, bad, settings)  # type: ignore[arg-type]
        assert result is None


@pytest.mark.asyncio
async def test_db_persistence_verification_and_zero_plaintext_or_log_leakage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _hmac_settings()
    engine = create_async_engine(settings.database_url.get_secret_value())
    caplog.set_level(logging.DEBUG)

    try:
        async with engine.connect() as conn:
            tx = await conn.begin()
            session_factory = async_sessionmaker(
                bind=conn,
                class_=AsyncSession,
                expire_on_commit=False,
                join_transaction_mode="create_savepoint",
            )
            async with session_factory() as db:
                # 1. Persist Tier 1 service key via runtime vk_app_user role
                t1_record, t1_raw = await persist_generated_api_key(
                    db,
                    tier=ApiKeyTier.TIER1,
                    name="Phase 5.3 Service Key",
                    service_name="college-chatbot",
                    settings=settings,
                )
                assert len(t1_record.key_hash) == 64
                assert t1_record.hmac_key_version == 1
                assert verify_api_key_against_record(t1_raw, t1_record, settings) is True

                looked_up_t1 = await lookup_and_verify_api_key(db, t1_raw, settings)
                assert looked_up_t1 is not None
                assert looked_up_t1.id == t1_record.id

                # 2. Seed ephemeral owner user inside rolled-back tx and persist Tier 2 key
                owner = User(
                    email=f"p53-{uuid.uuid4().hex[:8]}@vk.edu",
                    full_name="Phase 5.3 Tester",
                    role="student",
                    password_hash="$argon2id$v=19$m=65536,t=3,p=1$fake$fake",
                )
                db.add(owner)
                await db.flush()

                t2_record, t2_raw = await persist_generated_api_key(
                    db,
                    tier=ApiKeyTier.TIER2,
                    name="Phase 5.3 Dev Key",
                    owner_user_id=owner.id,
                    created_by_user_id=owner.id,
                    settings=settings,
                )
                looked_up_t2 = await lookup_and_verify_api_key(db, t2_raw, settings)
                assert looked_up_t2 is not None
                assert looked_up_t2.id == t2_record.id

                # 3. Verify PostgreSQL stores only HMAC digest & version — zero plaintext key or secret
                raw_rows = (
                    await conn.execute(
                        text("SELECT * FROM api_keys WHERE id IN (:id1, :id2)"),
                        {"id1": t1_record.id, "id2": t2_record.id},
                    )
                ).mappings().all()
                assert len(raw_rows) == 2
                serialized_rows = " ".join(str(dict(r)) for r in raw_rows)
                t1_secret_part = t1_raw.split(".", 1)[1]
                t2_secret_part = t2_raw.split(".", 1)[1]
                assert t1_raw not in serialized_rows
                assert t2_raw not in serialized_rows
                assert t1_secret_part not in serialized_rows
                assert t2_secret_part not in serialized_rows
                assert _TEST_HMAC_SECRET_V1 not in serialized_rows

                # 4. Trigger a DB constraint error (Tier 1 missing service_name) and confirm zero secret leak
                with pytest.raises(ApiKeyPersistenceError) as exc_info:
                    await persist_generated_api_key(
                        db,
                        tier=ApiKeyTier.TIER1,
                        name="Invalid Missing Service",
                        service_name=None,
                        settings=settings,
                    )
                assert _TEST_HMAC_SECRET_V1 not in str(exc_info.value)
                assert t1_raw not in str(exc_info.value)
                assert t2_raw not in str(exc_info.value)

                # 5. Unknown valid-format key returns None
                unknown = generate_api_key_material(ApiKeyTier.TIER2, settings)
                assert await lookup_and_verify_api_key(db, unknown.raw_key, settings) is None

                # 6. Malformed key returns None before DB and never leaks raw key or secrets into logs
                assert await lookup_and_verify_api_key(db, "malformed-secret-probe", settings) is None

                logged = caplog.text
                for sensitive in (
                    t1_raw,
                    t2_raw,
                    t1_secret_part,
                    t2_secret_part,
                    unknown.raw_key,
                    t1_record.key_hash,
                    t2_record.key_hash,
                    _TEST_HMAC_SECRET_V1,
                    "malformed-secret-probe",
                ):
                    assert sensitive not in logged
            await tx.rollback()
    finally:
        await engine.dispose()
