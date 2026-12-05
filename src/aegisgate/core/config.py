from functools import lru_cache

from pydantic import AnyHttpUrl, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "AegisGate"
    environment: str = "development"
    upstream_base_url: AnyHttpUrl = AnyHttpUrl("https://openrouter.ai/api/v1")
    upstream_api_key: SecretStr = SecretStr("test-key-replace-in-env")
    request_timeout_seconds: float = 60.0

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()