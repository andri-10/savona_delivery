import logging

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.core.logging import QueryTokenFilter, RedactingFormatter


def test_cors_origins_are_split_on_commas() -> None:
    settings = Settings(cors_origins="http://a.test, http://b.test,")

    assert settings.cors_origin_list == ["http://a.test", "http://b.test"]


def test_secrets_are_not_shown_in_settings_repr() -> None:
    settings = Settings(jwt_secret=SecretStr("jwt-very-secret"), fernet_key=SecretStr("fernet-key"))

    assert "jwt-very-secret" not in repr(settings)
    assert "fernet-key" not in repr(settings)
    assert set(settings.secret_values()) >= {"jwt-very-secret", "fernet-key"}


def test_access_code_field_is_unset_by_default() -> None:
    # TODO(B1): stays None until the TR4 developer manual names the field.
    assert Settings(_env_file=None).tactile_access_code_field is None


@pytest.mark.parametrize("raw", ["  ", "# blocker B1: unknown until the TR4 manual"])
def test_blank_or_comment_access_code_field_counts_as_unset(raw: str) -> None:
    # docker compose passes `KEY=   # comment` through as "# comment".
    settings = Settings(_env_file=None, tactile_access_code_field=raw)

    assert settings.tactile_access_code_field is None


@pytest.mark.parametrize("field", ["loop_mission", "destinations", "mission_type", "Code-1"])
def test_access_code_field_cannot_overwrite_mission_keys(field: str) -> None:
    # TODO(B1): the real field name is unknown; it must never clobber loop_mission & co.
    with pytest.raises(ValidationError):
        Settings(_env_file=None, tactile_access_code_field=field)


def test_prod_refuses_placeholder_secrets() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            app_env="prod",
            jwt_secret=SecretStr("change-me-generate-with-openssl-rand-hex-32"),
            fernet_key=SecretStr(Fernet.generate_key().decode()),
        )
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None, app_env="prod", jwt_secret=SecretStr("x" * 64), fernet_key=SecretStr("")
        )


@pytest.mark.parametrize("mode", ["lan", "cloud"])
def test_real_robots_refuse_placeholder_secrets_even_in_dev(mode: str) -> None:
    """A field-test machine left on APP_ENV=dev must not run with derivable secrets."""
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            app_env="dev",
            robot_mode=mode,
            jwt_secret=SecretStr("x" * 64),
            fernet_key=SecretStr("change-me-generate-with-python-cryptography-fernet"),
        )


def test_the_dev_fernet_fallback_is_for_fake_robots_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import crypto

    dev = Settings(_env_file=None, app_env="dev", fernet_key=SecretStr("not-a-key"))
    real = dev.model_copy(update={"robot_mode": "lan"})  # as if validation were bypassed
    try:
        monkeypatch.setattr(crypto, "get_settings", lambda: dev)
        crypto._key.cache_clear()
        assert crypto.decrypt(crypto.encrypt("123456")) == "123456"
        monkeypatch.setattr(crypto, "get_settings", lambda: real)
        crypto._key.cache_clear()
        with pytest.raises(ValueError):
            crypto.encrypt("123456")
    finally:
        crypto._key.cache_clear()


def _format(record: logging.LogRecord, secrets: list[str]) -> str:
    return RedactingFormatter("%(message)s", secrets).format(record)


def test_log_formatter_redacts_secret_values_in_messages() -> None:
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "token=%s for %s", ("tok-123456", "tr3-1"), None
    )

    assert _format(record, ["tok-123456"]) == "token=*** for tr3-1"


def test_log_formatter_redacts_secret_values_in_tracebacks() -> None:
    try:
        raise RuntimeError("GET /items/Destination?access_token=tok-123456 failed")
    except RuntimeError as exc:
        record = logging.LogRecord(
            "x", logging.ERROR, __file__, 1, "cloud call failed", None, (type(exc), exc, None)
        )

    text = _format(record, ["tok-123456"])

    assert "tok-123456" not in text
    assert "access_token=***" in text


def test_access_log_hides_stream_tokens() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", "/api/v1/customer/stream?token=eyJabc.def&x=1", "1.1", 200),
        None,
    )

    QueryTokenFilter().filter(record)

    assert "eyJabc" not in record.getMessage()
    assert "token=***&x=1" in record.getMessage()


def test_the_database_password_is_redacted_in_logs_too() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://savona:db-pass-123@db:5432/savona",
    )
    assert "db-pass-123" in settings.secret_values()


# ---------- production refuses a development setup (P6B) ----------

PROD_DB = "postgresql+asyncpg://savona:s3cr3t-db-password-xyz@db:5432/savona"


def _prod(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": "prod",
        "jwt_secret": SecretStr("a" * 64),
        "fernet_key": SecretStr(Fernet.generate_key().decode()),
        "database_url": PROD_DB,
        "notify_email": "off",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def test_a_production_setup_starts() -> None:
    assert _prod().app_env == "prod"
    smtp = _prod(
        notify_email="smtp",
        smtp_host="smtp.example.org",
        smtp_port=587,
        smtp_user="mailer",
        smtp_password=SecretStr("pw"),
        smtp_starttls=True,
    )
    assert smtp.notify_email == "smtp"


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"debug": True}, "DEBUG must be false"),
        ({"robot_mode": "lan"}, "docker-compose.real.yml"),
        ({"robot_mode": "cloud"}, "docker-compose.real.yml"),
        (
            {"database_url": "postgresql+asyncpg://savona:savona@db:5432/savona"},
            "database password",
        ),
        ({"notify_email": "smtp", "smtp_host": "mailpit"}, "Mailpit"),
        ({"notify_email": "smtp", "smtp_host": "localhost"}, "Mailpit"),
        (
            {"notify_email": "smtp", "smtp_host": "smtp.example.org", "smtp_user": "mailer"},
            "SMTP_STARTTLS",
        ),
    ],
)
def test_production_refuses_development_leftovers(
    overrides: dict[str, object], problem: str
) -> None:
    with pytest.raises(ValidationError, match=problem):
        _prod(**overrides)


def test_real_robots_in_production_only_through_the_real_override() -> None:
    settings = _prod(robot_mode="lan", real_robots_compose=True)
    assert settings.robot_mode == "lan"


def test_development_keeps_its_defaults() -> None:
    settings = Settings(
        _env_file=None, app_env="dev", debug=True, notify_email="smtp", smtp_host="mailpit"
    )
    assert settings.debug and settings.smtp_host == "mailpit"


def test_one_smtp_tls_mode_at_a_time() -> None:
    with pytest.raises(ValidationError, match="not both"):
        Settings(_env_file=None, smtp_tls=True, smtp_starttls=True)


# ---------- secrets that are not settings (P6C) ----------


@pytest.fixture
def fresh_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    from collections import OrderedDict

    from app.core import logging as app_logging

    monkeypatch.setattr(app_logging, "_registered", OrderedDict())
    monkeypatch.setattr(app_logging, "_by_length", ())


def _line(message: str, secrets: list[str] | None = None) -> str:
    record = logging.LogRecord("x", logging.INFO, __file__, 1, message, None, None)
    return _format(record, secrets or [])


def test_registered_secrets_are_masked_longest_first(fresh_registry: None) -> None:
    from app.core.logging import register_secret

    register_secret("10.20.30.40")
    register_secret("10.20.30.40:18080")
    register_secret("12345")  # too short to mask safely
    register_secret(None)

    url = _line("GET http://10.20.30.40:18080/status timed out")
    assert url == "GET http://***/status timed out"
    assert _line("robot at 10.20.30.40 says 12345") == "robot at *** says 12345"


def test_the_registry_is_bounded(fresh_registry: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import logging as app_logging

    monkeypatch.setattr(app_logging, "_MAX_REGISTERED", 3)
    for value in ("code-0001", "code-0002", "code-0003", "code-0004"):
        app_logging.register_secret(value)

    assert app_logging.registered_secrets() == ["code-0002", "code-0003", "code-0004"]


def test_robot_and_planner_tokens_from_settings_are_masked() -> None:
    settings = Settings(
        _env_file=None,
        tactile_token_tr3_1=SecretStr("cloud-token-abcdef123"),
        planner_token=SecretStr("planner-token-xyz789"),
    )
    message = (
        "GET https://cloud.tactilerobots.com/items/Destination?access_token=cloud-token-abcdef123"
        " failed; planner said Bearer planner-token-xyz789"
    )

    text = _line(message, settings.secret_values())

    assert "cloud-token-abcdef123" not in text and "planner-token-xyz789" not in text


async def test_real_robots_addresses_and_namespaces_are_masked(
    fresh_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.fleet import service as fleet_service
    from app.modules.fleet.models import Robot

    lan = Settings(
        _env_file=None,
        robot_mode="lan",
        jwt_secret=SecretStr("j" * 64),
        fernet_key=SecretStr(Fernet.generate_key().decode()),
    )
    monkeypatch.setattr(fleet_service, "get_settings", lambda: lan)
    robot = Robot(name="tr3-1", base_url="http://192.168.40.17:18080", namespace="tr3_campus")

    fleet_service._register_robot_secrets(robot)

    text = _line("tr3-1 (192.168.40.17:18080, ns tr3_campus) did not answer")
    assert text == "tr3-1 (***, ns ***) did not answer"


def test_fake_robot_host_names_stay_readable(
    fresh_registry: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.logging import registered_secrets
    from app.modules.fleet import service as fleet_service
    from app.modules.fleet.models import Robot

    monkeypatch.setattr(fleet_service, "get_settings", lambda: Settings(_env_file=None))
    fleet_service._register_robot_secrets(
        Robot(name="tr3-1", base_url="http://fake-robot-1:18080", namespace="tr3_1")
    )

    assert registered_secrets() == []
