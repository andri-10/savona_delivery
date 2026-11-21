import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import make_url

# Keys of the execute_mission body that the B1 access-code field must never overwrite.
_RESERVED_MISSION_KEYS = {"destinations", "mission_type", "loop_mission"}

# Development defaults production refuses (docker-compose.yml, .env.example, common choices).
_DEV_DB_PASSWORDS = {"", "savona", "postgres", "password", "changeme", "secret"}
_DEV_SMTP_HOSTS = {"localhost", "127.0.0.1", "mailpit"}

BACKEND_DIR = Path(__file__).resolve().parents[2]
REPO_DIR = BACKEND_DIR.parent


def plain_http_url(value: str) -> str | None:
    """The URL if it is plain http(s)://host[:port][/path], else None."""
    parts = urlsplit(value)
    try:
        parts.port  # noqa: B018  # raises on a bad port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    return value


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
    # FastAPI debug mode (tracebacks in error pages). Refused in prod.
    debug: bool = False
    # Set only by docker-compose.real.yml (never in a .env file): with APP_ENV=prod, ROBOT_MODE
    # lan/cloud is refused unless that override was used on purpose.
    real_robots_compose: bool = False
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
    smtp_starttls: bool = False  # upgrade with STARTTLS (port 587)
    smtp_tls: bool = False  # implicit TLS from the first byte (port 465)

    # robots
    robot_mode: Literal["fake", "lan", "cloud"] = "fake"
    robots_config: str = "config/robots.yaml"
    tactile_cloud_url: str = "https://cloud.tactilerobots.com"
    tactile_token_tr3_1: SecretStr = SecretStr("")
    tactile_token_tr3_2: SecretStr = SecretStr("")
    tactile_token_tr4_1: SecretStr = SecretStr("")
    tactile_access_code_field: str | None = None  # TODO(B1): unknown until the TR4 dev manual
    # Fake mode reaches only these hosts (fail closed if a real address is left in the DB).
    # No localhost by default: an SSH tunnel to a real robot would look like a fake one.
    fake_robot_hosts: str = "fake-robot-1,fake-robot-2,fake-robot-3"
    robot_http_timeout_s: float = 5
    # TODO(B3): set true once Tactile confirms that a parking mission to the charger docks.
    tactile_charge_via_parking: bool = False
    telemetry_poll_seconds: float = Field(default=2, ge=0.5)
    telemetry_offline_after_seconds: float = Field(default=15, ge=2)
    telemetry_sample_seconds: float = Field(default=10, ge=1)
    telemetry_position_event_seconds: float = Field(default=1, ge=1)  # live map throttle
    # A mission whose robot stays OFFLINE/ERROR this long is aborted; parcels go back to depot.
    telemetry_mission_give_up_seconds: float = Field(default=120, ge=10)
    # A DISPATCHING mission (no answer / crash) the robot is not running after this: aborted.
    telemetry_dispatch_resolve_seconds: float = Field(default=30, ge=5)
    telemetry_battery_low_pct: float = Field(default=20, ge=5, le=60)
    # TODO(B3): when charging counts as done (no charging flag in /status; rosbridge in P5).
    telemetry_charge_done_pct: float = Field(default=100, ge=50, le=100)
    telemetry_charger_radius_m: float = Field(default=0.5, gt=0)
    # TODO(B8): stop outcome heuristic. Robot seconds per real second (1 for real robots; the
    # docker fake robots run FAKE_ROBOT_TIME_SCALE times faster).
    telemetry_robot_time_scale: float = Field(default=1, ge=1)
    # "At the return point": a mission is only finished there, and deliveries start there.
    telemetry_return_radius_m: float = Field(default=1.0, gt=0, le=5)
    # A PLANNED mission never dispatched after this (its dispatch step failed): its parcels are
    # released back to the depot (never sent).
    telemetry_planned_timeout_seconds: float = Field(default=600, ge=60)
    # Watchdog: a mission sent to a robot with no progress (claimed, started, a stop reached or
    # left) for this long raises an admin alert. Never a robot command.
    telemetry_mission_stuck_seconds: float = Field(default=900, ge=60)
    # A robot online and healthy (neither OFFLINE nor ERROR) without a break for this long
    # resolves its robot_offline / robot_error alerts (by the system). Any relapse restarts it.
    telemetry_alert_clear_seconds: float = Field(default=60, ge=10)
    # rosbridge telemetry (subscribe only) next to /status polling: lan robots on
    # ROSBRIDGE_PORT, fake robots on their API port; never in cloud mode.
    rosbridge_enabled: bool = True
    rosbridge_port: int = Field(default=9090, ge=1, le=65535)
    # A topic silent this long gives no evidence (polling decides alone).
    rosbridge_stale_seconds: float = Field(default=10, ge=1, le=300)
    rosbridge_reconnect_max_seconds: float = Field(default=30, ge=1, le=600)
    # TODO(B8): a tap on input_at_waypoint/input confirms a stop the countdown timed out. None =
    # fake robots only, until a field test shows the real topic fires on the customer's tap only
    # (not on timeouts, the portal, or replayed on reconnect).
    rosbridge_tap_confirms_stop: bool | None = None
    # Taps arriving this soon after a (re)connect are ignored (a latched/replayed old message).
    rosbridge_tap_grace_seconds: float = Field(default=5, ge=0, le=60)

    # mission validation (planning/validation.py)
    parcels_per_shelf: int = Field(default=1, ge=1, le=3)  # paper: one parcel per shelf
    # TODO(B4): a TR4's open shelf for one standard stop; off until the shelf mapping is known.
    tr4_open_shelf_enabled: bool = False
    validation_speed_mps: float = Field(default=0.8, gt=0, le=1.2)  # paper; real max 1.2
    validation_drain_moving_wh_per_min: float = Field(default=1.4, ge=1.0)
    validation_drain_waiting_wh_per_min: float = Field(default=1.0, ge=0.5)
    # TODO(B8): the real wait timeout is a portal setting; assume the worst case per stop.
    validation_stop_wait_s: float = Field(default=120, ge=30)
    validation_route_factor: float = Field(default=1.3, ge=1.0)  # paths are longer than lines
    # Until the energy module (P5) knows the EMS level: e_min of the strictest level (Table I).
    validation_battery_reserve_pct: float = Field(default=20, ge=10, le=50)

    # planner
    planner_mode: Literal["reference", "http"] = "reference"
    planner_url: str = "http://localhost:8100"
    planner_timeout_s: float = Field(default=30, gt=0, le=300)
    planner_token: SecretStr = SecretStr("")  # optional bearer token for PLANNER_URL
    planner_debounce_s: float = 2
    # Planning may create missions (else every run is a dry run). None = only with fake robots:
    # with real robots someone must switch it on deliberately.
    planning_enabled: bool | None = None
    # Missions wait for an admin's "loaded" confirmation before dispatch (blocker B10).
    # None = required with real robots, not with fake robots.
    dispatch_require_loaded: bool | None = None
    # A delivery still waiting for that confirmation is released (never sent, parcels back to
    # the depot) after this; once confirmed, TELEMETRY_PLANNED_TIMEOUT_SECONDS counts from then.
    dispatch_loading_timeout_seconds: float = Field(default=3600, ge=600)
    # A robot is offered to the planner only after being IDLE (and healthy) this long.
    planning_idle_settle_seconds: float = Field(default=20, ge=0)
    # Run the planner again this often while parcels wait at the depot (windows open over time;
    # the paper's triggers alone would leave them waiting for an unrelated event).
    planning_rescan_minutes: float = Field(default=10, ge=1)
    # Charging decisions are recorded; sending robots to charge needs this AND B3 (validation).
    planning_auto_charge: bool = False
    planning_charging_power_w: float = Field(default=512, gt=0)  # paper
    # D18: parcels that failed this many delivery attempts wait for an admin.
    parcel_retry_limit: int = Field(default=2, ge=1)

    # energy
    energy_provider: Literal["static"] = "static"

    # demo accounts (`python -m app.seed`, never in prod). No DEMO_PASSWORD: a random password
    # per new account is printed once to the console and stored nowhere else.
    demo_password: SecretStr = SecretStr("")
    demo_customer_email: str = "savona-demo-customer@example.org"
    demo_courier_email: str = "savona-demo-courier@example.org"
    demo_admin_email: str = "savona-demo-admin@example.org"

    @field_validator(
        "test_database_url",
        "tactile_access_code_field",
        "smtp_user",
        "cookie_secure",
        "planning_enabled",
        "dispatch_require_loaded",
        "rosbridge_tap_confirms_stop",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # `KEY=` in .env means "not configured", not "configured as empty string".
        # docker compose reads `KEY=   # comment` as the value "# comment": also unset.
        if isinstance(value, str) and (not value.strip() or value.lstrip().startswith("#")):
            return None
        return value

    @field_validator("planner_url")
    @classmethod
    def _planner_url_is_http(cls, value: str) -> str:
        url = plain_http_url(value)
        if url is None:
            raise ValueError("PLANNER_URL must be an http(s) URL without credentials or query")
        return value.rstrip("/")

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
    def _dispatch_resolve_outlasts_a_dispatch(self) -> "Settings":
        # An unanswered dispatch may still land on the robot for a whole HTTP timeout: never
        # decide "it does not have it" before that is over.
        minimum = 3 * self.robot_http_timeout_s + self.telemetry_poll_seconds
        if self.telemetry_dispatch_resolve_seconds < minimum:
            raise ValueError(
                f"TELEMETRY_DISPATCH_RESOLVE_SECONDS must be at least {minimum:.0f} "
                "(3 x ROBOT_HTTP_TIMEOUT_S + TELEMETRY_POLL_SECONDS)"
            )
        return self

    @model_validator(mode="after")
    def _prod_needs_real_secrets(self) -> "Settings":
        # Real robots need real secrets too, whatever APP_ENV says (TR4 codes, admin tokens).
        if self.app_env != "prod" and self.robot_mode == "fake":
            return self
        jwt = self.jwt_secret.get_secret_value()
        if len(jwt) < 32 or jwt.startswith("change-me"):
            raise ValueError(
                "JWT_SECRET must be a generated value of 32+ characters in prod and with real "
                "robots (ROBOT_MODE=lan|cloud)"
            )
        try:
            Fernet(self.fernet_key.get_secret_value())
        except ValueError as exc:
            raise ValueError(
                "FERNET_KEY must be a valid Fernet key in prod and with real robots"
            ) from exc
        return self

    @model_validator(mode="after")
    def _one_smtp_tls_mode(self) -> "Settings":
        if self.smtp_tls and self.smtp_starttls:
            raise ValueError("Set SMTP_TLS (port 465) or SMTP_STARTTLS (port 587), not both")
        return self

    @model_validator(mode="after")
    def _prod_is_not_a_dev_setup(self) -> "Settings":
        """Production refuses development leftovers (see .env.production.example)."""
        if self.app_env != "prod":
            return self
        problems = []
        if self.debug:
            problems.append("DEBUG must be false")
        if self.robot_mode != "fake" and not self.real_robots_compose:
            problems.append(
                "ROBOT_MODE=lan|cloud needs docker-compose.real.yml on purpose "
                "(-f docker-compose.prod.yml -f docker-compose.real.yml); the hosted demo is fake"
            )
        db_password = str(make_url(self.database_url).password or "")
        if db_password.lower() in _DEV_DB_PASSWORDS or db_password.startswith("change-me"):
            problems.append("the database password is a development default (POSTGRES_PASSWORD)")
        if self.notify_email == "smtp":
            if self.smtp_host.lower() in _DEV_SMTP_HOSTS:
                problems.append(
                    "SMTP_HOST is the development Mailpit; set a real SMTP server or "
                    "NOTIFY_EMAIL=off"
                )
            if self.smtp_user and not (self.smtp_starttls or self.smtp_tls):
                problems.append("SMTP credentials need SMTP_STARTTLS=true or SMTP_TLS=true")
        if problems:
            raise ValueError("APP_ENV=prod refuses: " + "; ".join(problems))
        return self

    @property
    def planning_active(self) -> bool:
        return (
            self.planning_enabled
            if self.planning_enabled is not None
            else (self.robot_mode == "fake")
        )

    @property
    def rosbridge_taps_confirm(self) -> bool:
        if self.rosbridge_tap_confirms_stop is not None:
            return self.rosbridge_tap_confirms_stop
        return self.robot_mode == "fake"  # TODO(B8)

    @property
    def loading_confirmation_required(self) -> bool:
        if self.dispatch_require_loaded is not None:
            return self.dispatch_require_loaded
        return self.robot_mode != "fake"  # TODO(B10)

    @property
    def robot_time_scale(self) -> float:
        """Real robots run in real time, whatever the environment says."""
        return self.telemetry_robot_time_scale if self.robot_mode == "fake" else 1.0

    @property
    def fake_robot_host_set(self) -> frozenset[str]:
        return frozenset(h.strip().lower() for h in self.fake_robot_hosts.split(",") if h.strip())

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
            self.demo_password,
            self.planner_token,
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
