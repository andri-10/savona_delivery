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
        assert services[name]["environment"]["ROBOT_MODE"] == "fake", name


def test_only_the_real_override_takes_robot_mode_from_env() -> None:
    real = _load("docker-compose.real.yml")["services"]
    for name in ("backend", "worker"):
        mode = real[name]["environment"]["ROBOT_MODE"]
        assert mode.startswith("${ROBOT_MODE:?"), name  # refuses to start without it
        assert real[name]["environment"]["TELEMETRY_ROBOT_TIME_SCALE"] == "1"
    assert set(real) == {"backend", "worker"}  # no fake robots, nothing else changed
