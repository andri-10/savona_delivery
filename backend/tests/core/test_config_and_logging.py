import logging

from pydantic import SecretStr

from app.core.config import Settings
from app.core.logging import SecretRedactingFilter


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


def test_blank_access_code_field_counts_as_unset() -> None:
    settings = Settings(_env_file=None, tactile_access_code_field="  ")

    assert settings.tactile_access_code_field is None


def test_log_filter_redacts_secret_values() -> None:
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "token=%s for %s", ("tok-123456", "tr3-1"), None
    )

    SecretRedactingFilter(["tok-123456"]).filter(record)

    assert record.getMessage() == "token=*** for tr3-1"
