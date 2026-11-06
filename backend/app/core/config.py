from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = BACKEND_DIR.parent


class Settings(BaseSettings):
    """All runtime configuration. Every field has a matching line in `.env.example`."""

    model_config = SettingsConfigDict(
        # The repo-root .env is shared with docker compose; backend/.env may override it.
        env_file=(REPO_DIR / ".env", BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # core
    app_env: Literal["dev", "test", "prod"] = "dev"
    app_timezone: str = "Europe/Rome"
    log_level: str = "INFO"
    database_url: str = "postgresql+asyncpg://savona:savona@localhost:5432/savona"
    test_database_url: str | None = None
    jwt_secret: SecretStr = SecretStr("")
    access_token_minutes: int = 15
    refresh_token_days: int = 7
    fernet_key: SecretStr = SecretStr("")
    cors_origins: str = "http://localhost:5173"

    # email
    notify_email: Literal["off", "smtp"] = "smtp"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_from: str = "no-reply@savona-delivery.local"

    # robots
    robot_mode: Literal["fake", "lan", "cloud"] = "fake"
    robots_config: str = "config/robots.yaml"
    tactile_cloud_url: str = "https://cloud.tactilerobots.com"
    tactile_token_tr3_1: SecretStr = SecretStr("")
    tactile_token_tr3_2: SecretStr = SecretStr("")
    tactile_token_tr4_1: SecretStr = SecretStr("")
    tactile_access_code_field: str | None = None  # TODO(B1): unknown until the TR4 dev manual
    telemetry_poll_seconds: float = 2
    telemetry_offline_after_seconds: float = 15
    rosbridge_enabled: bool = True

    # planner
    planner_mode: Literal["reference", "http"] = "reference"
    planner_url: str = "http://localhost:8100"
    planner_timeout_s: float = 30
    planner_debounce_s: float = 2

    # energy
    energy_provider: Literal["static"] = "static"

    @field_validator("test_database_url", "tactile_access_code_field", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # `KEY=` in .env means "not configured", not "configured as empty string".
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def secret_values(self) -> list[str]:
        """Non-empty secret values, used by the log redaction filter."""
        secrets = [
            self.jwt_secret,
            self.fernet_key,
            self.tactile_token_tr3_1,
            self.tactile_token_tr3_2,
            self.tactile_token_tr4_1,
        ]
        return [s.get_secret_value() for s in secrets if s.get_secret_value()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
