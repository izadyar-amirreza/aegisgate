from functools import lru_cache

from cryptography.fernet import Fernet
from pydantic import AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def _generate_dev_fernet_key() -> SecretStr:
    return SecretStr(Fernet.generate_key().decode("ascii"))


class Settings(BaseSettings):
    app_name: str = "AegisGate"
    environment: str = "development"
    upstream_base_url: AnyHttpUrl = AnyHttpUrl("https://openrouter.ai/api/v1")
    upstream_api_key: SecretStr = SecretStr("test-key-replace-in-env")
    request_timeout_seconds: float = 60.0
    redis_url: str = "redis://localhost:6379/0"
    pii_redaction_enabled: bool = True
    pii_vault_ttl_seconds: int = 300
    pii_encryption_key: SecretStr = Field(default_factory=_generate_dev_fernet_key)
    rate_limit_enabled: bool = True
    rate_limit_requests: int = 60
    rate_limit_window_seconds: int = 60
    circuit_breaker_failure_threshold: int = 5
    circuit_breaker_recovery_seconds: float = 30.0
    database_url: str = "postgresql://aegis:aegis_dev_password@localhost:5432/aegisgate"
    audit_ledger_enabled: bool = True

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()