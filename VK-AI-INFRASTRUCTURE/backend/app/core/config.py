"""Application configuration loaded from environment variables."""

from dataclasses import dataclass
from functools import lru_cache
import ipaddress
import math
import re
from pydantic import SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_API_KEY_HMAC_SECRET_BYTES = 32
_EXACT_PLACEHOLDER_SECRETS = frozenset(
    {
        "secret",
        "changeme",
        "placeholder",
        "default",
        "dev",
        "development",
        "none",
        "null",
        "empty",
    }
)
_PLACEHOLDER_SECRET_MARKERS = (
    "change_me",
    "change-me",
    "changeme",
    "placeholder",
    "replace_with",
    "replace-with",
    "never_use",
    "dev_secret",
    "dev-secret",
    "your_secret",
    "your-secret",
    "dummy",
    "insecure",
    "example",
)


def validate_hmac_secret_value(
    raw_secret: str, env_name: str, *, required: bool = False
) -> bytes:
    """Validate API key HMAC secret bytes, rejecting missing, short, or placeholder values."""
    secret = raw_secret.strip()
    if not secret:
        if required:
            raise ValueError(f"{env_name} must be configured.")
        return b""

    lowered = secret.lower()
    if (
        lowered in _EXACT_PLACEHOLDER_SECRETS
        or any(marker in lowered for marker in _PLACEHOLDER_SECRET_MARKERS)
        or len(set(secret)) < 6
    ):
        raise ValueError(
            f"{env_name} contains a known placeholder or insufficient character variety."
        )

    secret_bytes = secret.encode("utf-8")
    if len(secret_bytes) < MIN_API_KEY_HMAC_SECRET_BYTES:
        raise ValueError(
            f"{env_name} must contain at least {MIN_API_KEY_HMAC_SECRET_BYTES} bytes of secret material."
        )
    return secret_bytes


_BASE10_INT_RE = re.compile(r"^[+-]?\d+$")

# Absolute finite hard bounds preventing unbounded quota/ceiling configuration.
MAX_BOUND_RPM = 1_000_000
MAX_BOUND_TPM = 1_000_000_000
MAX_BOUND_DAILY_TOKENS = 10_000_000_000
MAX_BOUND_MONTHLY_TOKENS = 100_000_000_000
MAX_BOUND_OUTPUT_TOKENS = 32_768

_PROMETHEUS_DURATION_RE = re.compile(r"^([1-9]\d*)([hdwy])$")
_DOCKER_MEMORY_RE = re.compile(r"^([1-9]\d*)([mMgG])$")
_PG_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_FORBIDDEN_METRICS_PORTS = frozenset({8000, 3000, 3001, 4000, 5432, 6379, 8080, 9090})
_FORBIDDEN_EXPORTER_ROLES = frozenset(
    {"postgres", "vk_postgres_admin", "vk_migrator", "vk_app_user", "litellm_user"}
)
_FORBIDDEN_GRAFANA_USERS = frozenset({"admin", "root", "grafana", "user", "test", "postgres"})
MIN_MONITORING_SECRET_BYTES = 16


def validate_monitoring_secret_value(
    raw_secret: str, env_name: str, *, required: bool = False
) -> str:
    """Validate optional/required monitoring secret without logging or echoing secret material."""
    secret = raw_secret.strip()
    if not secret:
        if required:
            raise ValueError(f"{env_name} must be configured.")
        return ""

    lowered = secret.lower()
    if (
        lowered in _EXACT_PLACEHOLDER_SECRETS
        or any(marker in lowered for marker in _PLACEHOLDER_SECRET_MARKERS)
        or len(set(secret)) < 6
    ):
        raise ValueError(
            f"{env_name} contains a known placeholder or insufficient character variety."
        )
    if len(secret.encode("utf-8")) < MIN_MONITORING_SECRET_BYTES:
        raise ValueError(
            f"{env_name} must contain at least {MIN_MONITORING_SECRET_BYTES} bytes of secret material."
        )
    return secret


def parse_strict_cpu_limit_env(value: object, field_name: str) -> float:
    """Parse a positive finite Docker CPU limit (0.05..16.0), rejecting bools and NaN/Inf."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a numeric CPU limit, not a boolean.")
    if isinstance(value, (int, float)):
        parsed = float(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} must not be empty.")
        try:
            parsed = float(stripped)
        except ValueError as exc:
            raise ValueError(f"{field_name} must be a valid number.") from exc
    else:
        raise ValueError(f"{field_name} must be a valid number.")

    if not math.isfinite(parsed) or parsed < 0.05 or parsed > 16.0:
        raise ValueError(f"{field_name} must be finite and between 0.05 and 16.0 CPUs.")
    return parsed


def parse_docker_memory_limit_env(value: object, field_name: str) -> str:
    """Parse a Docker Compose memory limit (e.g. '32m', '512m', '1g') within 16m..16384m."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a Docker memory size string (e.g. '256m').")
    stripped = value.strip()
    match = _DOCKER_MEMORY_RE.fullmatch(stripped)
    if match is None:
        raise ValueError(
            f"{field_name} must be formatted like '128m' or '1g' with a positive integer."
        )
    amount = int(match.group(1), 10)
    unit = match.group(2).lower()
    megabytes = amount if unit == "m" else amount * 1024
    if megabytes < 16 or megabytes > 16384:
        raise ValueError(f"{field_name} must be between 16m and 16384m (16g).")
    return f"{amount}{unit}"


def parse_prometheus_retention_env(value: object, field_name: str) -> str:
    """Parse Prometheus TSDB retention duration (1h..365d, e.g. '15d')."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a duration string (e.g. '15d').")
    stripped = value.strip().lower()
    match = _PROMETHEUS_DURATION_RE.fullmatch(stripped)
    if match is None:
        raise ValueError(
            f"{field_name} must be a positive duration using h, d, w, or y units (e.g. '15d')."
        )
    amount = int(match.group(1), 10)
    unit = match.group(2)
    hours = amount * {"h": 1, "d": 24, "w": 168, "y": 8760}[unit]
    if hours < 1 or hours > 8760:
        raise ValueError(f"{field_name} must be between 1h and 365d (1y).")
    return stripped


@dataclass(frozen=True)
class QuotaPolicyDefaults:
    """Validated finite quota policy bundle for a role, tier, or safety ceiling."""

    rpm_limit: int
    tpm_limit: int
    daily_token_limit: int
    monthly_token_limit: int
    max_output_tokens: int


def parse_strict_int_env(value: object, field_name: str) -> int:
    """Parse an integer setting strictly, rejecting bools, floats, blanks, and non-integers."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be an integer, not a boolean.")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or _BASE10_INT_RE.fullmatch(stripped) is None:
            raise ValueError(f"{field_name} must be a valid base-10 integer.")
        return int(stripped, 10)
    raise ValueError(f"{field_name} must be a valid integer.")


def parse_strict_bool_env(value: object, field_name: str) -> bool:
    """Parse a boolean setting strictly without silently coercing arbitrary values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    raise ValueError(f"{field_name} must be a valid boolean (true or false).")


def parse_trusted_proxy_cidrs(
    raw_cidrs: str,
) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Parse comma-separated trusted proxy CIDRs/IPs; reject invalid non-empty entries."""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in raw_cidrs.split(","):
        raw = entry.strip()
        if not raw:
            continue
        try:
            networks.append(ipaddress.ip_network(raw, strict=False))
        except ValueError as exc:
            raise ValueError(
                f"Invalid TRUSTED_PROXY_CIDRS entry '{raw}': {exc}"
            ) from exc
    return networks


class Settings(BaseSettings):
    """Runtime settings for the VK Control Plane."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "VK AI Control Plane"
    app_version: str = "0.1.0"
    app_env: str = "development"
    log_level: str = "INFO"

    cors_origins: str = ""
    health_check_timeout_seconds: float = 2.0

    database_url: SecretStr
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle: int = 1800
    db_pool_pre_ping: bool = True

    redis_url: SecretStr

    # Step 2: Internal LiteLLM AI Gateway client
    litellm_base_url: str = "http://litellm:4000"
    litellm_gateway_key: SecretStr = SecretStr("")
    litellm_connect_timeout_seconds: float = 5.0
    litellm_read_timeout_seconds: float = 60.0
    litellm_write_timeout_seconds: float = 10.0
    litellm_pool_timeout_seconds: float = 5.0
    litellm_default_max_tokens: int = 1024
    allowed_gateway_models: str = "vk-campus-default,vk-campus-fast,vk-campus-reasoning"
    enable_dev_gateway_route: bool = False

    # Step 4: Centralized Authentication, RBAC & Portal Settings
    jwt_secret_key: SecretStr = SecretStr("")
    jwt_previous_secret_key: SecretStr = SecretStr("")
    csrf_secret_key: SecretStr = SecretStr("")
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7
    jwt_issuer: str = "vk-campus-ai"
    jwt_audience: str = "vk-campus-portal"
    argon2_time_cost: int = 3
    argon2_memory_cost_kib: int = 65536
    argon2_parallelism: int = 1
    auth_ip_rate_limit_max: int = 10
    auth_ip_rate_limit_window_seconds: int = 60
    auth_ip_email_fail_max: int = 5
    auth_ip_email_fail_window_seconds: int = 300
    auth_distributed_cooldown_fail_max: int = 15
    auth_cooldown_seconds: int = 120
    auth_revocation_fail_closed: bool = True
    auth_cookie_secure: bool = False
    trusted_proxy_cidrs: str = ""
    frontend_origins: str = "http://localhost:3001,http://127.0.0.1:3001"
    student_allow_reasoning: bool = False

    # Step 5: Centralized Tier 1 / Tier 2 API Key HMAC Settings
    api_key_hmac_secret: SecretStr = SecretStr("")
    api_key_hmac_key_version: int = 1
    api_key_hmac_previous_secret: SecretStr = SecretStr("")
    api_key_hmac_previous_version: int | None = None
    # Step 5.7: Redis Invalid API-Key Brute-Force Throttling
    api_key_fail_limit_max: int = 10
    api_key_fail_window_seconds: int = 300
    api_key_throttle_fail_closed: bool = True

    # Step 6: Deployment-Wide Quota Safety Ceilings (finite upper bounds)
    step6_ceiling_max_rpm: int = 1000
    step6_ceiling_max_tpm: int = 1_000_000
    step6_ceiling_max_daily_tokens: int = 10_000_000
    step6_ceiling_max_monthly_tokens: int = 100_000_000
    step6_ceiling_max_output_tokens: int = 8192

    # Step 6: Quota Reservation Lease, Heartbeat, Failure & Outbox Settings
    quota_fail_closed: bool = True
    quota_reservation_lease_seconds: int = 300
    quota_lease_heartbeat_interval_seconds: int = 30
    quota_outbox_batch_size: int = 50
    quota_outbox_retry_base_seconds: int = 5
    quota_outbox_retry_max_seconds: int = 300
    quota_outbox_max_attempts: int = 10
    quota_outbox_poll_interval_seconds: int = 10
    quota_redis_reconcile_lock_ttl_seconds: int = 30
    quota_redis_reconcile_interval_seconds: int = 300

    # Step 6: Configurable Starting Quota Defaults — Tier 1 & Tier 2 API Keys
    quota_tier1_default_rpm: int = 600
    quota_tier1_default_tpm: int = 300_000
    quota_tier1_default_daily_tokens: int = 2_000_000
    quota_tier1_default_monthly_tokens: int = 30_000_000
    quota_tier1_default_max_output_tokens: int = 4096

    quota_tier2_default_rpm: int = 10
    quota_tier2_default_tpm: int = 15_000
    quota_tier2_default_daily_tokens: int = 50_000
    quota_tier2_default_monthly_tokens: int = 500_000
    quota_tier2_default_max_output_tokens: int = 1024

    # Step 6: Configurable Starting Quota Defaults — Role User Ceilings
    quota_role_student_rpm: int = 20
    quota_role_student_tpm: int = 20_000
    quota_role_student_daily_tokens: int = 50_000
    quota_role_student_monthly_tokens: int = 500_000
    quota_role_student_max_output_tokens: int = 1024

    quota_role_teacher_rpm: int = 60
    quota_role_teacher_tpm: int = 60_000
    quota_role_teacher_daily_tokens: int = 200_000
    quota_role_teacher_monthly_tokens: int = 2_000_000
    quota_role_teacher_max_output_tokens: int = 2048

    quota_role_admin_rpm: int = 120
    quota_role_admin_tpm: int = 120_000
    quota_role_admin_daily_tokens: int = 500_000
    quota_role_admin_monthly_tokens: int = 5_000_000
    quota_role_admin_max_output_tokens: int = 4096

    # Step 7 (Phase 7.1): Monitoring, Observability & Exporter Settings
    prometheus_retention_time: str = "15d"
    metrics_enabled: bool = True
    metrics_bind_host: str = "0.0.0.0"
    metrics_internal_port: int = 9101
    metrics_file_path: str = "/var/lib/vk-metrics/metrics.prom"
    metrics_freshness_seconds: int = 30
    postgres_exporter_user: str = "vk_monitoring_user"
    postgres_exporter_password: SecretStr = SecretStr("")
    grafana_admin_user: str = "vk_grafana_admin"
    grafana_admin_password: SecretStr = SecretStr("")
    grafana_proxy_session_ttl_seconds: int = 900
    vk_gpu_monitoring_enabled: bool = False

    # Phase H2: Dynamic Model Registry & External vLLM SSRF/Egress Guard
    external_vllm_allowed_cidrs: str = ""
    external_vllm_allowed_ports: str = "443,8000,8080,8443"
    external_vllm_allow_http: bool = True
    model_health_check_timeout_seconds: float = 3.0
    model_health_check_min_interval_seconds: int = 10
    llm_egress_proxy_url: str = "http://llm_egress_proxy:8098"
    llm_egress_proxy_cpu_limit: float = 0.25
    llm_egress_proxy_memory_limit: str = "64m"
    litellm_sync_interval_seconds: int = 5
    litellm_sync_cpu_limit: float = 0.25
    litellm_sync_memory_limit: str = "128m"

    metrics_bridge_cpu_limit: float = 0.10
    metrics_bridge_memory_limit: str = "32m"
    prometheus_cpu_limit: float = 0.50
    prometheus_memory_limit: str = "512m"
    grafana_cpu_limit: float = 0.50
    grafana_memory_limit: str = "384m"
    alertmanager_cpu_limit: float = 0.25
    alertmanager_memory_limit: str = "128m"
    postgres_exporter_cpu_limit: float = 0.25
    postgres_exporter_memory_limit: str = "128m"
    redis_exporter_cpu_limit: float = 0.25
    redis_exporter_memory_limit: str = "96m"
    dcgm_exporter_cpu_limit: float = 0.50
    dcgm_exporter_memory_limit: str = "256m"

    @property
    def parsed_cors_origins(self) -> list[str]:
        """Return explicit CORS origins, excluding wildcards."""
        if not self.cors_origins.strip():
            return []
        return [
            origin.strip()
            for origin in self.cors_origins.split(",")
            if origin.strip() and origin.strip() != "*"
        ]

    @property
    def parsed_allowed_gateway_models(self) -> set[str]:
        """Return explicit gateway model aliases permitted for runtime calls (no wildcards)."""
        if not self.allowed_gateway_models.strip():
            return set()
        return {
            model.strip()
            for model in self.allowed_gateway_models.split(",")
            if model.strip() and model.strip() != "*"
        }

    @field_validator("trusted_proxy_cidrs")
    @classmethod
    def validate_trusted_proxy_cidrs(cls, value: str) -> str:
        """Fail fast on startup when any non-empty TRUSTED_PROXY_CIDRS entry is invalid."""
        parse_trusted_proxy_cidrs(value)
        return value

    @field_validator("external_vllm_allowed_cidrs")
    @classmethod
    def validate_external_vllm_allowed_cidrs(cls, value: str) -> str:
        """Validate EXTERNAL_VLLM_ALLOWED_CIDRS; reject wildcards, loopback, link-local, or multicast."""
        for raw in value.split(","):
            entry = raw.strip()
            if not entry:
                continue
            net = ipaddress.ip_network(entry, strict=False)
            if net.prefixlen == 0 or net.is_loopback or net.is_link_local or net.is_multicast or net.is_unspecified:
                raise ValueError(
                    f"EXTERNAL_VLLM_ALLOWED_CIDRS entry '{entry}' is forbidden."
                )
            metadata_net = ipaddress.ip_network("169.254.0.0/16")
            if isinstance(net, ipaddress.IPv4Network) and net.overlaps(metadata_net):
                raise ValueError(
                    f"EXTERNAL_VLLM_ALLOWED_CIDRS entry '{entry}' overlaps prohibited link-local/metadata space."
                )
        return value

    @field_validator("model_health_check_timeout_seconds")
    @classmethod
    def validate_model_health_check_timeout_seconds(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0.0 or value > 3.0:
            raise ValueError(
                "MODEL_HEALTH_CHECK_TIMEOUT_SECONDS must be > 0.0 and <= 3.0 seconds."
            )
        return float(value)

    @field_validator("model_health_check_min_interval_seconds")
    @classmethod
    def validate_model_health_check_min_interval_seconds(cls, value: int) -> int:
        if value < 0 or value > 3600:
            raise ValueError(
                "MODEL_HEALTH_CHECK_MIN_INTERVAL_SECONDS must be between 0 and 3600."
            )
        return int(value)

    @property
    def parsed_external_vllm_networks(
        self,
    ) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        """Return validated allowed CIDRs for external_vllm destinations."""
        nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in self.external_vllm_allowed_cidrs.split(","):
            entry = raw.strip()
            if entry:
                nets.append(ipaddress.ip_network(entry, strict=False))
        return nets

    @property
    def parsed_external_vllm_ports(self) -> set[int]:
        """Return explicitly allowed destination TCP ports for external_vllm."""
        ports: set[int] = set()
        for raw in self.external_vllm_allowed_ports.split(","):
            item = raw.strip()
            if not item:
                continue
            p = int(item)
            if p < 1 or p > 65535:
                raise ValueError(f"Invalid EXTERNAL_VLLM_ALLOWED_PORTS port '{item}'.")
            ports.add(p)
        return ports

    @field_validator("api_key_hmac_previous_version", mode="before")
    @classmethod
    def _empty_previous_hmac_version_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("api_key_hmac_key_version")
    @classmethod
    def validate_api_key_hmac_key_version(cls, value: int) -> int:
        if value < 1:
            raise ValueError("API_KEY_HMAC_KEY_VERSION must be >= 1.")
        return value

    @field_validator("api_key_hmac_previous_version")
    @classmethod
    def validate_api_key_hmac_previous_version(cls, value: int | None) -> int | None:
        if value is not None and value < 1:
            raise ValueError("API_KEY_HMAC_PREVIOUS_VERSION must be >= 1.")
        return value

    @field_validator("api_key_fail_limit_max", "api_key_fail_window_seconds")
    @classmethod
    def validate_positive_api_key_throttle_bounds(cls, value: int) -> int:
        if value < 1:
            raise ValueError("API key throttle limit and window must be >= 1.")
        return value

    @model_validator(mode="after")
    def validate_production_cookie_security(self) -> "Settings":
        """Require secure cookies whenever running in a production environment."""
        if self.app_env.strip().lower() in {"production", "prod"} and not self.auth_cookie_secure:
            raise ValueError(
                "AUTH_COOKIE_SECURE must be true when APP_ENV is set to production."
            )
        return self

    @model_validator(mode="after")
    def validate_api_key_hmac_settings(self) -> "Settings":
        """Reject short, placeholder, or inconsistent API key HMAC settings."""
        active_secret = self.api_key_hmac_secret.get_secret_value().strip()
        prev_secret = self.api_key_hmac_previous_secret.get_secret_value().strip()
        prev_version = self.api_key_hmac_previous_version

        if active_secret:
            validate_hmac_secret_value(
                active_secret, "API_KEY_HMAC_SECRET", required=True
            )

        if prev_secret:
            if not active_secret:
                raise ValueError(
                    "API_KEY_HMAC_SECRET must be set when API_KEY_HMAC_PREVIOUS_SECRET is set."
                )
            validate_hmac_secret_value(
                prev_secret, "API_KEY_HMAC_PREVIOUS_SECRET", required=True
            )
            if prev_version is None:
                raise ValueError(
                    "API_KEY_HMAC_PREVIOUS_VERSION must be set when API_KEY_HMAC_PREVIOUS_SECRET is set."
                )
            if prev_version >= self.api_key_hmac_key_version:
                raise ValueError(
                    "API_KEY_HMAC_PREVIOUS_VERSION must be strictly less than API_KEY_HMAC_KEY_VERSION."
                )
            if prev_secret == active_secret:
                raise ValueError(
                    "API_KEY_HMAC_PREVIOUS_SECRET must differ from API_KEY_HMAC_SECRET."
                )
        elif prev_version is not None:
            raise ValueError(
                "API_KEY_HMAC_PREVIOUS_SECRET must be set when API_KEY_HMAC_PREVIOUS_VERSION is set."
            )
        return self

    def validate_production_hmac_security(self) -> None:
        """Require a valid API_KEY_HMAC_SECRET at startup when APP_ENV is production."""
        if self.app_env.strip().lower() in {"production", "prod"}:
            validate_hmac_secret_value(
                self.api_key_hmac_secret.get_secret_value(),
                "API_KEY_HMAC_SECRET",
                required=True,
            )

    @field_validator(
        "step6_ceiling_max_rpm",
        "step6_ceiling_max_tpm",
        "step6_ceiling_max_daily_tokens",
        "step6_ceiling_max_monthly_tokens",
        "step6_ceiling_max_output_tokens",
        "quota_reservation_lease_seconds",
        "quota_lease_heartbeat_interval_seconds",
        "quota_outbox_batch_size",
        "quota_outbox_retry_base_seconds",
        "quota_outbox_retry_max_seconds",
        "quota_outbox_max_attempts",
        "quota_outbox_poll_interval_seconds",
        "quota_redis_reconcile_lock_ttl_seconds",
        "quota_redis_reconcile_interval_seconds",
        "quota_tier1_default_rpm",
        "quota_tier1_default_tpm",
        "quota_tier1_default_daily_tokens",
        "quota_tier1_default_monthly_tokens",
        "quota_tier1_default_max_output_tokens",
        "quota_tier2_default_rpm",
        "quota_tier2_default_tpm",
        "quota_tier2_default_daily_tokens",
        "quota_tier2_default_monthly_tokens",
        "quota_tier2_default_max_output_tokens",
        "quota_role_student_rpm",
        "quota_role_student_tpm",
        "quota_role_student_daily_tokens",
        "quota_role_student_monthly_tokens",
        "quota_role_student_max_output_tokens",
        "quota_role_teacher_rpm",
        "quota_role_teacher_tpm",
        "quota_role_teacher_daily_tokens",
        "quota_role_teacher_monthly_tokens",
        "quota_role_teacher_max_output_tokens",
        "quota_role_admin_rpm",
        "quota_role_admin_tpm",
        "quota_role_admin_daily_tokens",
        "quota_role_admin_monthly_tokens",
        "quota_role_admin_max_output_tokens",
        mode="before",
    )
    @classmethod
    def _parse_step6_integers_strictly(cls, value: object, info: ValidationInfo) -> int:
        return parse_strict_int_env(value, (info.field_name or "step6_setting").upper())

    @field_validator("quota_fail_closed", mode="before")
    @classmethod
    def _parse_quota_fail_closed_strictly(cls, value: object) -> bool:
        return parse_strict_bool_env(value, "QUOTA_FAIL_CLOSED")

    @model_validator(mode="after")
    def validate_step6_quota_settings(self) -> "Settings":
        """Validate all Step 6 ceilings, configurable defaults, lease/outbox bounds, and invariants."""
        ceilings = self.step6_safety_ceilings
        ceiling_specs = (
            ("STEP6_CEILING_MAX_RPM", ceilings.rpm_limit, MAX_BOUND_RPM),
            ("STEP6_CEILING_MAX_TPM", ceilings.tpm_limit, MAX_BOUND_TPM),
            ("STEP6_CEILING_MAX_DAILY_TOKENS", ceilings.daily_token_limit, MAX_BOUND_DAILY_TOKENS),
            (
                "STEP6_CEILING_MAX_MONTHLY_TOKENS",
                ceilings.monthly_token_limit,
                MAX_BOUND_MONTHLY_TOKENS,
            ),
            (
                "STEP6_CEILING_MAX_OUTPUT_TOKENS",
                ceilings.max_output_tokens,
                MAX_BOUND_OUTPUT_TOKENS,
            ),
        )
        for env_name, val, hard_cap in ceiling_specs:
            if val < 1 or val > hard_cap:
                raise ValueError(f"{env_name} must be between 1 and {hard_cap}.")
        if ceilings.monthly_token_limit < ceilings.daily_token_limit:
            raise ValueError(
                "STEP6_CEILING_MAX_MONTHLY_TOKENS must be >= STEP6_CEILING_MAX_DAILY_TOKENS."
            )

        runtime_bounds = (
            ("QUOTA_RESERVATION_LEASE_SECONDS", self.quota_reservation_lease_seconds, 30, 3600),
            (
                "QUOTA_LEASE_HEARTBEAT_INTERVAL_SECONDS",
                self.quota_lease_heartbeat_interval_seconds,
                5,
                600,
            ),
            ("QUOTA_OUTBOX_BATCH_SIZE", self.quota_outbox_batch_size, 1, 1000),
            ("QUOTA_OUTBOX_RETRY_BASE_SECONDS", self.quota_outbox_retry_base_seconds, 1, 3600),
            ("QUOTA_OUTBOX_RETRY_MAX_SECONDS", self.quota_outbox_retry_max_seconds, 1, 86400),
            ("QUOTA_OUTBOX_MAX_ATTEMPTS", self.quota_outbox_max_attempts, 1, 100),
            ("QUOTA_OUTBOX_POLL_INTERVAL_SECONDS", self.quota_outbox_poll_interval_seconds, 1, 3600),
            (
                "QUOTA_REDIS_RECONCILE_LOCK_TTL_SECONDS",
                self.quota_redis_reconcile_lock_ttl_seconds,
                5,
                600,
            ),
            (
                "QUOTA_REDIS_RECONCILE_INTERVAL_SECONDS",
                self.quota_redis_reconcile_interval_seconds,
                10,
                86400,
            ),
        )
        for env_name, val, min_v, max_v in runtime_bounds:
            if val < min_v or val > max_v:
                raise ValueError(f"{env_name} must be between {min_v} and {max_v}.")

        if (
            self.quota_lease_heartbeat_interval_seconds * 2
            > self.quota_reservation_lease_seconds
        ):
            raise ValueError(
                "QUOTA_LEASE_HEARTBEAT_INTERVAL_SECONDS * 2 must be <= QUOTA_RESERVATION_LEASE_SECONDS."
            )
        if self.quota_outbox_retry_max_seconds < self.quota_outbox_retry_base_seconds:
            raise ValueError(
                "QUOTA_OUTBOX_RETRY_MAX_SECONDS must be >= QUOTA_OUTBOX_RETRY_BASE_SECONDS."
            )

        policy_groups: dict[str, QuotaPolicyDefaults] = {
            "QUOTA_TIER1_DEFAULT": self.tier1_default_quota,
            "QUOTA_TIER2_DEFAULT": self.tier2_default_quota,
            "QUOTA_ROLE_STUDENT": self.role_default_quotas["student"],
            "QUOTA_ROLE_TEACHER": self.role_default_quotas["teacher"],
            "QUOTA_ROLE_ADMIN": self.role_default_quotas["admin"],
        }
        ceiling_limits = (
            ("RPM", ceilings.rpm_limit, "rpm_limit"),
            ("TPM", ceilings.tpm_limit, "tpm_limit"),
            ("DAILY_TOKENS", ceilings.daily_token_limit, "daily_token_limit"),
            ("MONTHLY_TOKENS", ceilings.monthly_token_limit, "monthly_token_limit"),
            ("MAX_OUTPUT_TOKENS", ceilings.max_output_tokens, "max_output_tokens"),
        )
        for prefix, policy in policy_groups.items():
            for suffix, ceiling_val, attr_name in ceiling_limits:
                val = getattr(policy, attr_name)
                if val < 1:
                    raise ValueError(f"{prefix}_{suffix} must be >= 1.")
                if val > ceiling_val:
                    raise ValueError(
                        f"{prefix}_{suffix} ({val}) must not exceed deployment ceiling ({ceiling_val})."
                    )
            if policy.monthly_token_limit < policy.daily_token_limit:
                raise ValueError(
                    f"{prefix}_MONTHLY_TOKENS must be >= {prefix}_DAILY_TOKENS."
                )
        return self

    @field_validator("prometheus_retention_time", mode="before")
    @classmethod
    def _validate_prometheus_retention(cls, value: object) -> str:
        return parse_prometheus_retention_env(value, "PROMETHEUS_RETENTION_TIME")

    @field_validator("metrics_enabled", "vk_gpu_monitoring_enabled", mode="before")
    @classmethod
    def _parse_step7_bools_strictly(cls, value: object, info: ValidationInfo) -> bool:
        return parse_strict_bool_env(value, (info.field_name or "step7_bool").upper())

    @field_validator("metrics_internal_port", "metrics_freshness_seconds", "grafana_proxy_session_ttl_seconds", mode="before")
    @classmethod
    def _parse_step7_ints_strictly(cls, value: object, info: ValidationInfo) -> int:
        return parse_strict_int_env(value, (info.field_name or "step7_int").upper())

    @field_validator("metrics_file_path")
    @classmethod
    def _validate_metrics_file_path(cls, value: str) -> str:
        path = value.strip()
        if not path.startswith("/") or any(ch.isspace() for ch in path) or ".." in path.split("/"):
            raise ValueError(
                "METRICS_FILE_PATH must be an absolute POSIX file path without '..' segments."
            )
        if not path.endswith(".prom"):
            raise ValueError("METRICS_FILE_PATH must point to a .prom file.")
        return path

    @field_validator("metrics_freshness_seconds")
    @classmethod
    def _validate_metrics_freshness_seconds(cls, value: int) -> int:
        if value < 5 or value > 300:
            raise ValueError("METRICS_FRESHNESS_SECONDS must be between 5 and 300.")
        return value

    @field_validator("metrics_bind_host")
    @classmethod
    def _validate_metrics_bind_host(cls, value: str) -> str:
        host = value.strip()
        if not host or any(ch.isspace() for ch in host) or "://" in host or "/" in host:
            raise ValueError("METRICS_BIND_HOST must be a valid host or IP bind address.")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", host):
                raise ValueError("METRICS_BIND_HOST must be a valid IP address or hostname.")
        return host

    @field_validator("metrics_internal_port")
    @classmethod
    def _validate_metrics_internal_port(cls, value: int) -> int:
        if value < 1024 or value > 65535:
            raise ValueError("METRICS_INTERNAL_PORT must be between 1024 and 65535.")
        if value in _FORBIDDEN_METRICS_PORTS:
            raise ValueError(
                f"METRICS_INTERNAL_PORT ({value}) conflicts with reserved application or host port."
            )
        return value

    @field_validator("grafana_proxy_session_ttl_seconds")
    @classmethod
    def _validate_grafana_proxy_session_ttl(cls, value: int) -> int:
        if value < 60 or value > 3600:
            raise ValueError("GRAFANA_PROXY_SESSION_TTL_SECONDS must be between 60 and 3600.")
        return value

    @field_validator("postgres_exporter_user")
    @classmethod
    def _validate_postgres_exporter_user(cls, value: str) -> str:
        role = value.strip()
        if _PG_IDENT_RE.fullmatch(role) is None:
            raise ValueError("POSTGRES_EXPORTER_USER must be a lowercase PostgreSQL identifier.")
        if role in _FORBIDDEN_EXPORTER_ROLES:
            raise ValueError(
                f"POSTGRES_EXPORTER_USER must be a dedicated monitoring role, not '{role}'."
            )
        return role

    @field_validator("grafana_admin_user")
    @classmethod
    def _validate_grafana_admin_user(cls, value: str) -> str:
        user = value.strip()
        if len(user) < 4 or any(ch.isspace() for ch in user):
            raise ValueError("GRAFANA_ADMIN_USER must be at least 4 characters with no spaces.")
        if user.lower() in _FORBIDDEN_GRAFANA_USERS:
            raise ValueError(
                f"GRAFANA_ADMIN_USER must not use unsafe default username '{user}'."
            )
        return user

    @field_validator(
        "metrics_bridge_cpu_limit",
        "prometheus_cpu_limit",
        "grafana_cpu_limit",
        "alertmanager_cpu_limit",
        "postgres_exporter_cpu_limit",
        "redis_exporter_cpu_limit",
        "dcgm_exporter_cpu_limit",
        mode="before",
    )
    @classmethod
    def _validate_monitoring_cpu_limits(cls, value: object, info: ValidationInfo) -> float:
        return parse_strict_cpu_limit_env(value, (info.field_name or "cpu_limit").upper())

    @field_validator(
        "metrics_bridge_memory_limit",
        "prometheus_memory_limit",
        "grafana_memory_limit",
        "alertmanager_memory_limit",
        "postgres_exporter_memory_limit",
        "redis_exporter_memory_limit",
        "dcgm_exporter_memory_limit",
        mode="before",
    )
    @classmethod
    def _validate_monitoring_memory_limits(cls, value: object, info: ValidationInfo) -> str:
        return parse_docker_memory_limit_env(value, (info.field_name or "memory_limit").upper())

    @model_validator(mode="after")
    def validate_step7_monitoring_settings(self) -> "Settings":
        """Validate Step 7 monitoring settings and reject weak non-empty monitoring secrets."""
        pg_pw = self.postgres_exporter_password.get_secret_value()
        if pg_pw.strip():
            validate_monitoring_secret_value(
                pg_pw, "POSTGRES_EXPORTER_PASSWORD", required=True
            )
        gf_pw = self.grafana_admin_password.get_secret_value()
        if gf_pw.strip():
            validate_monitoring_secret_value(
                gf_pw, "GRAFANA_ADMIN_PASSWORD", required=True
            )
        return self

    def validate_monitoring_credentials(
        self,
        *,
        require_postgres_exporter: bool = False,
        require_grafana_admin: bool = False,
    ) -> None:
        """Enforce non-empty strong secrets when monitoring components are activated."""
        validate_monitoring_secret_value(
            self.postgres_exporter_password.get_secret_value(),
            "POSTGRES_EXPORTER_PASSWORD",
            required=require_postgres_exporter,
        )
        validate_monitoring_secret_value(
            self.grafana_admin_password.get_secret_value(),
            "GRAFANA_ADMIN_PASSWORD",
            required=require_grafana_admin,
        )

    @property
    def step6_safety_ceilings(self) -> QuotaPolicyDefaults:
        """Return deployment-wide hard safety ceilings for Step 6 policies."""
        return QuotaPolicyDefaults(
            rpm_limit=self.step6_ceiling_max_rpm,
            tpm_limit=self.step6_ceiling_max_tpm,
            daily_token_limit=self.step6_ceiling_max_daily_tokens,
            monthly_token_limit=self.step6_ceiling_max_monthly_tokens,
            max_output_tokens=self.step6_ceiling_max_output_tokens,
        )

    @property
    def tier1_default_quota(self) -> QuotaPolicyDefaults:
        """Return configurable starting quota defaults for Tier 1 service API keys."""
        return QuotaPolicyDefaults(
            rpm_limit=self.quota_tier1_default_rpm,
            tpm_limit=self.quota_tier1_default_tpm,
            daily_token_limit=self.quota_tier1_default_daily_tokens,
            monthly_token_limit=self.quota_tier1_default_monthly_tokens,
            max_output_tokens=self.quota_tier1_default_max_output_tokens,
        )

    @property
    def tier2_default_quota(self) -> QuotaPolicyDefaults:
        """Return configurable starting quota defaults for Tier 2 personal API keys."""
        return QuotaPolicyDefaults(
            rpm_limit=self.quota_tier2_default_rpm,
            tpm_limit=self.quota_tier2_default_tpm,
            daily_token_limit=self.quota_tier2_default_daily_tokens,
            monthly_token_limit=self.quota_tier2_default_monthly_tokens,
            max_output_tokens=self.quota_tier2_default_max_output_tokens,
        )

    @property
    def role_default_quotas(self) -> dict[str, QuotaPolicyDefaults]:
        """Return configurable starting role quota defaults keyed by role name."""
        return {
            "student": QuotaPolicyDefaults(
                rpm_limit=self.quota_role_student_rpm,
                tpm_limit=self.quota_role_student_tpm,
                daily_token_limit=self.quota_role_student_daily_tokens,
                monthly_token_limit=self.quota_role_student_monthly_tokens,
                max_output_tokens=self.quota_role_student_max_output_tokens,
            ),
            "teacher": QuotaPolicyDefaults(
                rpm_limit=self.quota_role_teacher_rpm,
                tpm_limit=self.quota_role_teacher_tpm,
                daily_token_limit=self.quota_role_teacher_daily_tokens,
                monthly_token_limit=self.quota_role_teacher_monthly_tokens,
                max_output_tokens=self.quota_role_teacher_max_output_tokens,
            ),
            "admin": QuotaPolicyDefaults(
                rpm_limit=self.quota_role_admin_rpm,
                tpm_limit=self.quota_role_admin_tpm,
                daily_token_limit=self.quota_role_admin_daily_tokens,
                monthly_token_limit=self.quota_role_admin_monthly_tokens,
                max_output_tokens=self.quota_role_admin_max_output_tokens,
            ),
        }

    @property
    def parsed_trusted_proxy_networks(
        self,
    ) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        """Return validated trusted proxy CIDRs/IPs (empty entries ignored)."""
        return parse_trusted_proxy_cidrs(self.trusted_proxy_cidrs)

    @property
    def parsed_frontend_origins(self) -> list[str]:
        """Return explicit allowed frontend origins for Origin/Referer CSRF validation."""
        return [
            origin.strip().rstrip("/")
            for origin in self.frontend_origins.split(",")
            if origin.strip() and origin.strip() != "*"
        ]


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
