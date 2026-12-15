"""Application configuration loaded from environment variables."""

from functools import lru_cache
import ipaddress
from pydantic import SecretStr, field_validator, model_validator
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
