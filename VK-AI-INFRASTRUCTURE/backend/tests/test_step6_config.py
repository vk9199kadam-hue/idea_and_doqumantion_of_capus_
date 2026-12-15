"""Phase 6.1 tests for Step 6 quota configuration, deployment safety ceilings, and startup validation."""

from pydantic import ValidationError
import pytest

from app.core.config import (
    MAX_BOUND_DAILY_TOKENS,
    MAX_BOUND_MONTHLY_TOKENS,
    MAX_BOUND_OUTPUT_TOKENS,
    MAX_BOUND_RPM,
    MAX_BOUND_TPM,
    Settings,
    get_settings,
)
from app.main import create_app


def _make_settings(**overrides: object) -> Settings:
    base = get_settings()
    params: dict[str, object] = {
        "_env_file": None,
        "database_url": base.database_url.get_secret_value(),
        "redis_url": base.redis_url.get_secret_value(),
    }
    params.update(overrides)
    return Settings(**params)


def test_step6_valid_default_configuration() -> None:
    settings = _make_settings()
    validated = settings.validate_step6_quota_settings()
    assert validated is settings

    ceilings = settings.step6_safety_ceilings
    assert ceilings.rpm_limit == 1000
    assert ceilings.tpm_limit == 1_000_000
    assert ceilings.daily_token_limit == 10_000_000
    assert ceilings.monthly_token_limit == 100_000_000
    assert ceilings.max_output_tokens == 8192

    assert settings.quota_fail_closed is True
    assert settings.quota_reservation_lease_seconds == 300
    assert settings.quota_lease_heartbeat_interval_seconds == 30
    assert settings.quota_outbox_batch_size == 50
    assert settings.quota_outbox_retry_base_seconds == 5
    assert settings.quota_outbox_retry_max_seconds == 300
    assert settings.quota_outbox_max_attempts == 10
    assert settings.quota_outbox_poll_interval_seconds == 10
    assert settings.quota_redis_reconcile_lock_ttl_seconds == 30
    assert settings.quota_redis_reconcile_interval_seconds == 300

    t1 = settings.tier1_default_quota
    assert (t1.rpm_limit, t1.tpm_limit, t1.daily_token_limit, t1.monthly_token_limit, t1.max_output_tokens) == (
        600,
        300_000,
        2_000_000,
        30_000_000,
        4096,
    )
    t2 = settings.tier2_default_quota
    assert (t2.rpm_limit, t2.tpm_limit, t2.daily_token_limit, t2.monthly_token_limit, t2.max_output_tokens) == (
        10,
        15_000,
        50_000,
        500_000,
        1024,
    )
    roles = settings.role_default_quotas
    assert roles["student"].rpm_limit == 20
    assert roles["teacher"].daily_token_limit == 200_000
    assert roles["admin"].monthly_token_limit == 5_000_000


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("step6_ceiling_max_rpm", 0),
        ("step6_ceiling_max_rpm", -5),
        ("step6_ceiling_max_tpm", 0),
        ("step6_ceiling_max_daily_tokens", -1),
        ("step6_ceiling_max_monthly_tokens", 0),
        ("step6_ceiling_max_output_tokens", 0),
        ("quota_tier1_default_rpm", 0),
        ("quota_tier1_default_tpm", -10),
        ("quota_tier2_default_daily_tokens", 0),
        ("quota_tier2_default_monthly_tokens", -100),
        ("quota_role_student_rpm", 0),
        ("quota_role_teacher_tpm", -1),
        ("quota_role_admin_max_output_tokens", 0),
        ("quota_reservation_lease_seconds", 0),
        ("quota_lease_heartbeat_interval_seconds", -1),
        ("quota_outbox_batch_size", 0),
        ("quota_outbox_max_attempts", 0),
    ],
)
def test_step6_rejects_zero_and_negative_limits(field_name: str, bad_value: int) -> None:
    with pytest.raises(ValidationError):
        _make_settings(**{field_name: bad_value})


@pytest.mark.parametrize(
    ("field_name", "bad_value"),
    [
        ("step6_ceiling_max_rpm", "abc"),
        ("step6_ceiling_max_tpm", ""),
        ("quota_tier2_default_rpm", "10.5"),
        ("quota_tier1_default_daily_tokens", "inf"),
        ("quota_role_student_tpm", True),
        ("quota_reservation_lease_seconds", 120.5),
        ("quota_fail_closed", "maybe"),
        ("quota_fail_closed", ""),
        ("quota_fail_closed", 2),
    ],
)
def test_step6_rejects_invalid_environment_types_and_values(
    field_name: str, bad_value: object
) -> None:
    with pytest.raises(ValidationError):
        _make_settings(**{field_name: bad_value})


@pytest.mark.parametrize(
    "overrides",
    [
        {"quota_tier1_default_rpm": 1001},
        {"quota_tier1_default_tpm": 1_000_001},
        {"quota_tier2_default_daily_tokens": 10_000_001},
        {"quota_role_admin_monthly_tokens": 100_000_001},
        {"quota_role_student_rpm": 1001},
        {"quota_role_teacher_tpm": 1_000_001},
        # Lowering ceiling below default must fail
        {"step6_ceiling_max_rpm": 50},
        {"step6_ceiling_max_daily_tokens": 1_000_000},
        # Monthly < Daily invariant
        {"step6_ceiling_max_daily_tokens": 5_000_000, "step6_ceiling_max_monthly_tokens": 4_000_000},
        {"quota_tier2_default_daily_tokens": 600_000, "quota_tier2_default_monthly_tokens": 500_000},
    ],
)
def test_step6_rejects_defaults_exceeding_deployment_ceilings(
    overrides: dict[str, int],
) -> None:
    with pytest.raises(ValidationError):
        _make_settings(**overrides)


def test_step6_rejects_unbounded_or_invalid_output_token_ceilings() -> None:
    for field_name, over_bound in (
        ("step6_ceiling_max_rpm", MAX_BOUND_RPM + 1),
        ("step6_ceiling_max_tpm", MAX_BOUND_TPM + 1),
        ("step6_ceiling_max_daily_tokens", MAX_BOUND_DAILY_TOKENS + 1),
        ("step6_ceiling_max_monthly_tokens", MAX_BOUND_MONTHLY_TOKENS + 1),
        ("step6_ceiling_max_output_tokens", MAX_BOUND_OUTPUT_TOKENS + 1),
    ):
        with pytest.raises(ValidationError):
            _make_settings(**{field_name: over_bound})

    # Policy max_output_tokens above configured deployment ceiling must fail
    for field_name in (
        "quota_tier1_default_max_output_tokens",
        "quota_tier2_default_max_output_tokens",
        "quota_role_student_max_output_tokens",
        "quota_role_teacher_max_output_tokens",
        "quota_role_admin_max_output_tokens",
    ):
        with pytest.raises(ValidationError):
            _make_settings(step6_ceiling_max_output_tokens=2048, **{field_name: 4096})


@pytest.mark.parametrize(
    "overrides",
    [
        {"quota_reservation_lease_seconds": 29},
        {"quota_reservation_lease_seconds": 3601},
        {"quota_lease_heartbeat_interval_seconds": 4},
        {"quota_lease_heartbeat_interval_seconds": 601},
        # Heartbeat * 2 > lease duration must fail
        {"quota_reservation_lease_seconds": 60, "quota_lease_heartbeat_interval_seconds": 31},
        # Retry max < retry base must fail
        {"quota_outbox_retry_base_seconds": 60, "quota_outbox_retry_max_seconds": 30},
        {"quota_redis_reconcile_lock_ttl_seconds": 4},
        {"quota_redis_reconcile_interval_seconds": 9},
    ],
)
def test_step6_rejects_invalid_lease_heartbeat_and_outbox_bounds(
    overrides: dict[str, int],
) -> None:
    with pytest.raises(ValidationError):
        _make_settings(**overrides)


def test_step6_startup_rejects_unsafe_configuration_without_secret_exposure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = get_settings()
    sentinel_db = base.database_url.get_secret_value()
    sentinel_redis = base.redis_url.get_secret_value()

    get_settings.cache_clear()
    try:
        monkeypatch.setenv("STEP6_CEILING_MAX_RPM", "100")
        # Tier 1 default RPM (600) exceeds ceiling 100 -> create_app startup must fail cleanly
        with pytest.raises(ValidationError) as exc_info:
            create_app()
        err_text = str(exc_info.value)
        assert "QUOTA_TIER1_DEFAULT_RPM" in err_text
        assert sentinel_db not in err_text
        assert sentinel_redis not in err_text
    finally:
        monkeypatch.delenv("STEP6_CEILING_MAX_RPM", raising=False)
        get_settings.cache_clear()
