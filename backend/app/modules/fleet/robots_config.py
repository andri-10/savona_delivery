"""The robots file (`ROBOTS_CONFIG`, default `config/robots.yaml`, else the committed example
with fake-robot addresses). Only read by the seed: afterwards robots live in the database."""

import logging
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from app.core.config import BACKEND_DIR

logger = logging.getLogger("app.fleet")

EXAMPLE = BACKEND_DIR / "config" / "robots.example.yaml"


class RobotConfig(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,49}$")
    model: Literal["TR3", "TR4"]
    namespace: str | None = None
    base_url: str | None = Field(default=None, pattern=r"^https?://[^\s/]+(:\d+)?/?$")
    open_shelves: int = Field(ge=0, le=3)
    locked_compartments: int = Field(ge=0, le=1)
    max_speed_mps: float = Field(default=1.2, gt=0, le=1.2)
    battery_capacity_wh: float = Field(default=576, gt=0)
    return_destination: str
    charging_destination: str | None = None


class RobotsFile(BaseModel):
    robots: list[RobotConfig]


def load_robots_config(path: str) -> list[RobotConfig]:
    file = Path(path)
    if not file.is_absolute():
        file = BACKEND_DIR / file
    if not file.exists():
        logger.info("%s not found; using the example fleet (fake robots)", file.name)
        file = EXAMPLE
    return RobotsFile.model_validate(yaml.safe_load(file.read_text(encoding="utf-8"))).robots
