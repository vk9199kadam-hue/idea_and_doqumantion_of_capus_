"""Quota policy evaluation resolving Tier 1, Tier 2, and Portal JWT scopes cleanly."""

from dataclasses import dataclass
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.gateway_auth import GatewayCallerContext
from app.core.config import QuotaPolicyDefaults, Settings
from app.models.quotas import QuotaPolicy, QuotaPolicyScopeType


class QuotaPolicyConfigurationError(RuntimeError):
    """Raised when an effective quota policy is missing, disabled, invalid, or exceeds safety ceilings."""


@dataclass(frozen=True)
class EffectiveQuotaScopePolicy:
    """Validated finite quota limits bound to one deterministic Redis scope key."""

    scope_id: str
    scope_kind: str
    policy_source: str
    rpm_limit: int
    tpm_limit: int
    daily_token_limit: int
    monthly_token_limit: int
    max_output_tokens: int


def validate_limits_against_ceilings(
    limits: QuotaPolicyDefaults,
    *,
    ceilings: QuotaPolicyDefaults,
    source_label: str,
) -> None:
    """Enforce finite positive invariants and deployment-wide safety ceilings at runtime."""
    checks = (
        ("rpm_limit", limits.rpm_limit, ceilings.rpm_limit),
        ("tpm_limit", limits.tpm_limit, ceilings.tpm_limit),
        ("daily_token_limit", limits.daily_token_limit, ceilings.daily_token_limit),
        ("monthly_token_limit", limits.monthly_token_limit, ceilings.monthly_token_limit),
        ("max_output_tokens", limits.max_output_tokens, ceilings.max_output_tokens),
    )
    for field_name, val, cap in checks:
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            raise QuotaPolicyConfigurationError(
                f"Quota policy '{source_label}' has invalid {field_name}."
            )
        if val > cap:
            raise QuotaPolicyConfigurationError(
                f"Quota policy '{source_label}' {field_name} ({val}) exceeds deployment safety ceiling ({cap})."
            )
    if limits.monthly_token_limit < limits.daily_token_limit:
        raise QuotaPolicyConfigurationError(
            f"Quota policy '{source_label}' monthly_token_limit cannot be less than daily_token_limit."
        )


def _row_to_defaults(row: QuotaPolicy) -> QuotaPolicyDefaults:
    return QuotaPolicyDefaults(
        rpm_limit=int(row.rpm_limit),
        tpm_limit=int(row.tpm_limit),
        daily_token_limit=int(row.daily_token_limit),
        monthly_token_limit=int(row.monthly_token_limit),
        max_output_tokens=int(row.max_output_tokens),
    )


async def _fetch_policies_by_scope_keys(
    db: AsyncSession,
    scope_keys: list[str],
) -> dict[str, QuotaPolicy]:
    rows = (
        await db.execute(
            select(QuotaPolicy).where(QuotaPolicy.scope_key.in_(scope_keys))
        )
    ).scalars().all()
    return {row.scope_key: row for row in rows}


def _select_first_active_policy(
    *,
    candidates: list[tuple[str, str]],
    policies_by_key: dict[str, QuotaPolicy],
    fallback: QuotaPolicyDefaults,
    fallback_label: str,
) -> tuple[QuotaPolicyDefaults, str]:
    for scope_key, label in candidates:
        row = policies_by_key.get(scope_key)
        if row is not None and row.is_enabled:
            return _row_to_defaults(row), label
    return fallback, fallback_label


async def resolve_caller_quota_scopes(
    caller: GatewayCallerContext,
    *,
    db: AsyncSession,
    settings: Settings,
) -> list[EffectiveQuotaScopePolicy]:
    """Resolve and safety-validate ordered quota scopes for Tier 1, Tier 2, or Portal JWT callers.

    Scope rules:
    - Tier 1 (`api_key_tier1`): enforces `[key:{api_key_id}]`.
    - Tier 2 (`api_key_tier2`): enforces BOTH `[key:{api_key_id}, user:{owner_user_id}]` atomically.
    - Portal JWT (`jwt`): enforces `[user:{user_id}]`.
    """
    settings.validate_step6_quota_settings()
    ceilings = settings.step6_safety_ceilings

    if caller.auth_method == "api_key_tier1":
        if caller.api_key is None or not caller.service_name:
            raise QuotaPolicyConfigurationError("Tier 1 caller context is missing API key identity.")
        key_scope_key = f"api_key:{caller.api_key.id}"
        tier_scope_key = "tier:tier1"
        by_key = await _fetch_policies_by_scope_keys(db, [key_scope_key, tier_scope_key])
        limits, source = _select_first_active_policy(
            candidates=[
                (key_scope_key, QuotaPolicyScopeType.API_KEY_OVERRIDE.value),
                (tier_scope_key, QuotaPolicyScopeType.TIER1_DEFAULT.value),
            ],
            policies_by_key=by_key,
            fallback=settings.tier1_default_quota,
            fallback_label="config_tier1_default",
        )
        validate_limits_against_ceilings(limits, ceilings=ceilings, source_label=source)
        return [
            EffectiveQuotaScopePolicy(
                scope_id=f"key:{caller.api_key.id}",
                scope_kind="service",
                policy_source=source,
                rpm_limit=limits.rpm_limit,
                tpm_limit=limits.tpm_limit,
                daily_token_limit=limits.daily_token_limit,
                monthly_token_limit=limits.monthly_token_limit,
                max_output_tokens=limits.max_output_tokens,
            )
        ]

    if caller.auth_method == "api_key_tier2":
        if caller.api_key is None or caller.user is None:
            raise QuotaPolicyConfigurationError("Tier 2 caller context is missing key or owner user.")
        role = caller.user.role
        if role not in settings.role_default_quotas:
            raise QuotaPolicyConfigurationError(f"Unsupported user role '{role}' for quota lookup.")
        key_scope_key = f"api_key:{caller.api_key.id}"
        tier2_scope_key = "tier:tier2"
        user_scope_key = f"user:{caller.user.id}"
        role_scope_key = f"role:{role}"
        by_key = await _fetch_policies_by_scope_keys(
            db, [key_scope_key, tier2_scope_key, user_scope_key, role_scope_key]
        )

        key_limits, key_source = _select_first_active_policy(
            candidates=[
                (key_scope_key, QuotaPolicyScopeType.API_KEY_OVERRIDE.value),
                (tier2_scope_key, QuotaPolicyScopeType.TIER2_DEFAULT.value),
            ],
            policies_by_key=by_key,
            fallback=settings.tier2_default_quota,
            fallback_label="config_tier2_default",
        )
        validate_limits_against_ceilings(key_limits, ceilings=ceilings, source_label=key_source)

        user_limits, user_source = _select_first_active_policy(
            candidates=[
                (user_scope_key, QuotaPolicyScopeType.USER_OVERRIDE.value),
                (role_scope_key, QuotaPolicyScopeType.ROLE_DEFAULT.value),
            ],
            policies_by_key=by_key,
            fallback=settings.role_default_quotas[role],
            fallback_label=f"config_role_{role}",
        )
        validate_limits_against_ceilings(user_limits, ceilings=ceilings, source_label=user_source)

        return [
            EffectiveQuotaScopePolicy(
                scope_id=f"key:{caller.api_key.id}",
                scope_kind="api_key",
                policy_source=key_source,
                rpm_limit=key_limits.rpm_limit,
                tpm_limit=key_limits.tpm_limit,
                daily_token_limit=key_limits.daily_token_limit,
                monthly_token_limit=key_limits.monthly_token_limit,
                max_output_tokens=key_limits.max_output_tokens,
            ),
            EffectiveQuotaScopePolicy(
                scope_id=f"user:{caller.user.id}",
                scope_kind="user",
                policy_source=user_source,
                rpm_limit=user_limits.rpm_limit,
                tpm_limit=user_limits.tpm_limit,
                daily_token_limit=user_limits.daily_token_limit,
                monthly_token_limit=user_limits.monthly_token_limit,
                max_output_tokens=user_limits.max_output_tokens,
            ),
        ]

    if caller.auth_method == "jwt":
        if caller.user is None:
            raise QuotaPolicyConfigurationError("JWT caller context is missing user identity.")
        role = caller.user.role
        if role not in settings.role_default_quotas:
            raise QuotaPolicyConfigurationError(f"Unsupported user role '{role}' for quota lookup.")
        user_scope_key = f"user:{caller.user.id}"
        role_scope_key = f"role:{role}"
        by_key = await _fetch_policies_by_scope_keys(db, [user_scope_key, role_scope_key])
        user_limits, user_source = _select_first_active_policy(
            candidates=[
                (user_scope_key, QuotaPolicyScopeType.USER_OVERRIDE.value),
                (role_scope_key, QuotaPolicyScopeType.ROLE_DEFAULT.value),
            ],
            policies_by_key=by_key,
            fallback=settings.role_default_quotas[role],
            fallback_label=f"config_role_{role}",
        )
        validate_limits_against_ceilings(user_limits, ceilings=ceilings, source_label=user_source)
        return [
            EffectiveQuotaScopePolicy(
                scope_id=f"user:{caller.user.id}",
                scope_kind="user",
                policy_source=user_source,
                rpm_limit=user_limits.rpm_limit,
                tpm_limit=user_limits.tpm_limit,
                daily_token_limit=user_limits.daily_token_limit,
                monthly_token_limit=user_limits.monthly_token_limit,
                max_output_tokens=user_limits.max_output_tokens,
            )
        ]

    raise QuotaPolicyConfigurationError(f"Unsupported caller auth_method '{caller.auth_method}'.")
