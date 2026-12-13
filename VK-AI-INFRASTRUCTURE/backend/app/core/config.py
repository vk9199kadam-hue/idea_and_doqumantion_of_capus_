"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
