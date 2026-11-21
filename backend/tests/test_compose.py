"""docker compose: the default file can only drive fake robots (P0 safety review, P5B)."""

from typing import Any

import yaml

from app.core.config import REPO_DIR


def _load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((REPO_DIR / name).read_text(encoding="utf-8"))
    return data


def test_the_default_compose_pins_backend_and_worker_to_fake_robots() -> None:
    services = _load("docker-compose.yml")["services"]
    for name in ("backend", "worker"):
        env = services[name]["environment"]
        assert env["ROBOT_MODE"] == "fake", name
        assert env["FAKE_ROBOT_HOSTS"] == "fake-robot-1,fake-robot-2,fake-robot-3", name


def test_nothing_loads_the_real_override_by_itself() -> None:
    """COMPOSE_FILE in .env, or a docker-compose.override.yml (loaded automatically), would
    bring real robots into a plain `docker compose up`."""
    for name in (".env.example", "README.md", "AGENTS.md"):
        assert "COMPOSE_FILE" not in (REPO_DIR / name).read_text(encoding="utf-8"), name
    assert not (REPO_DIR / "docker-compose.override.yml").exists()
    assert not (REPO_DIR / "compose.override.yaml").exists()


def test_only_the_real_override_takes_robot_mode_from_env() -> None:
    real = _load("docker-compose.real.yml")["services"]
    for name in ("backend", "worker"):
        mode = real[name]["environment"]["ROBOT_MODE"]
        assert mode.startswith("${ROBOT_MODE:?"), name  # refuses to start without it
        assert real[name]["environment"]["TELEMETRY_ROBOT_TIME_SCALE"] == "1"
        assert real[name]["environment"]["REAL_ROBOTS_COMPOSE"] == "true"
    assert set(real) == {"backend", "worker"}  # no fake robots, nothing else changed


# ---------- production compose, env files, images (P6B) ----------

FAKES = {"fake-robot-1", "fake-robot-2", "fake-robot-3"}


def test_the_production_compose_runs_the_app_only_and_publishes_nginx_only() -> None:
    services = _load("docker-compose.prod.yml")["services"]
    assert set(services) == {"db", "backend", "worker", "frontend"} | FAKES
    for name in FAKES:
        assert services[name]["profiles"] == ["demo"], name
    published = {name for name, svc in services.items() if svc.get("ports")}
    assert published == {"frontend"}
    for name in ("backend", "worker"):
        env = services[name]["environment"]
        assert env["APP_ENV"] == "prod", name
        assert env["ROBOT_MODE"] == "fake", name
        assert env["FAKE_ROBOT_HOSTS"] == ",".join(sorted(FAKES)), name
        assert "REAL_ROBOTS_COMPOSE" not in env, name
    assert services["worker"]["healthcheck"]["test"][-1] == "app.workers.healthcheck"


def _documented(name: str) -> str:
    return (REPO_DIR / name).read_text(encoding="utf-8")


def test_every_setting_is_documented_in_both_env_examples() -> None:
    from app.core.config import Settings

    for name in (".env.example", ".env.production.example"):
        text = _documented(name)
        missing = [f.upper() for f in Settings.model_fields if f.upper() not in text]
        assert missing == [], name


def test_no_env_file_claims_the_real_robots_override() -> None:
    for name in (".env.example", ".env.production.example"):
        for line in _documented(name).splitlines():
            assert not line.strip().startswith("REAL_ROBOTS_COMPOSE="), name


def test_the_production_example_does_not_start_as_is() -> None:
    """Its placeholders are refused, so nobody deploys the example secrets."""
    import pytest
    from dotenv import dotenv_values
    from pydantic import ValidationError

    from app.core.config import Settings

    values = {k: v for k, v in dotenv_values(REPO_DIR / ".env.production.example").items() if v}
    url = "postgresql+asyncpg://{POSTGRES_USER}:{POSTGRES_PASSWORD}@db:5432/{POSTGRES_DB}"
    fields = {k.lower(): v for k, v in values.items() if k.lower() in Settings.model_fields}
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="prod", database_url=url.format(**values), **fields)


def test_images_are_pinned_and_run_as_non_root() -> None:
    for name in ("backend", "fake-robot", "planner-mock", "frontend"):
        text = (REPO_DIR / name / "Dockerfile").read_text(encoding="utf-8")
        images = [line.split()[1] for line in text.splitlines() if line.startswith("FROM ")]
        external = [i for i in images if "@sha256:" in i]
        assert external and all(":" in i.split("@")[0] for i in external), name
        assert all("@sha256:" in i or i in {"uv"} for i in images), (name, images)
        if name != "frontend":  # nginx-unprivileged runs as uid 101 by itself
            assert "\nUSER " in text, name
