import re
from functools import lru_cache
from pathlib import Path
from typing import Literal

from cryptography.fernet import Fernet
from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import make_url

# Keys of the execute_mission body that the B1 access-code field must never overwrite.
_RESERVED_MISSION_KEYS = {"destinations", "mission_type", "loop_mission"}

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
    refresh_reuse_grace_seconds: int = 10
    stream_token_seconds: int = 60
    cookie_secure: bool | None = None  # None = secure in prod only
    verify_code_hours: int = 24
    reset_code_minutes: int = 30
    code_max_attempts: int = 5
    auth_window_minutes: int = 15
    login_max_failures_per_email: int = 5
    login_max_failures_per_ip: int = 20
    reset_max_requests_per_email: int = 3
    fernet_key: SecretStr = SecretStr("")
    cors_origins: str = "http://localhost:5173"

    # events and SSE
    outbox_poll_seconds: float = 0.5
    outbox_max_attempts: int = 5
    outbox_retry_base_seconds: float = 5
    stream_max_seconds: float = 900
    stream_poll_seconds: float = 15
    stream_replay_minutes: float = 60

    # email
    notify_email: Literal["off", "smtp"] = "smtp"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_from: str = "no-reply@savona-delivery.local"
    smtp_user: str | None = None
    smtp_password: SecretStr = SecretStr("")
    smtp_starttls: bool = False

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

    @field_validator(
        "test_database_url",
        "tactile_access_code_field",
        "smtp_user",
        "cookie_secure",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # `KEY=` in .env means "not configured", not "configured as empty string".
        # docker compose reads `KEY=   # comment` as the value "# comment": also unset.
        if isinstance(value, str) and (not value.strip() or value.lstrip().startswith("#")):
            return None
        return value

    @field_validator("tactile_access_code_field")
    @classmethod
    def _safe_access_code_field(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not re.fullmatch(r"[a-z][a-z0-9_]*", value) or value in _RESERVED_MISSION_KEYS:
            raise ValueError(
                "TACTILE_ACCESS_CODE_FIELD must be a snake_case key that is not a core "
                f"execute_mission key ({', '.join(sorted(_RESERVED_MISSION_KEYS))})"
            )
        return value

    @model_validator(mode="after")
    def _prod_needs_real_secrets(self) -> "Settings":
        if self.app_env != "prod":
            return self
        jwt = self.jwt_secret.get_secret_value()
        if len(jwt) < 32 or jwt.startswith("change-me"):
            raise ValueError("JWT_SECRET must be a generated value of 32+ characters in prod")
        try:
            Fernet(self.fernet_key.get_secret_value())
        except ValueError as exc:
            raise ValueError("FERNET_KEY must be a valid Fernet key in prod") from exc
        return self

    @property
    def secure_cookies(self) -> bool:
        return self.cookie_secure if self.cookie_secure is not None else self.app_env == "prod"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def secret_values(self) -> list[str]:
        """Non-empty secret values, used by the log redaction filter."""
        secrets = [
            self.jwt_secret,
            self.fernet_key,
            self.smtp_password,
            self.tactile_token_tr3_1,
            self.tactile_token_tr3_2,
            self.tactile_token_tr4_1,
        ]
        values = [s.get_secret_value() for s in secrets if s.get_secret_value()]
        db_password = make_url(self.database_url).password
        if db_password:
            values.append(str(db_password))
        return values


@lru_cache
def get_settings() -> Settings:
    return Settings()
