import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """One fake robot. Defaults follow the paper's Savona case study (docs/context/02)."""

    robot_id: str = "tr3-1"
    robot_model: Literal["TR3", "TR4"] = "TR3"
    start_x: float = 0.0
    start_y: float = 0.0
    start_yaw: float = 0.0
    battery_pct: float = 100.0  # at start
    speed_mps: float = 0.8  # paper value; the real maximum is 1.2
    wait_timeout_s: float = 60.0  # wait at each stop (a portal setting on the real robot)
    time_scale: float = 10.0  # 10 = ten times faster than real time
    tick_s: float = 0.1  # real seconds between simulation steps
    battery_wh: float = 576.0  # 24 V x 24 Ah (manual)
    drain_moving_wh_per_min: float = 1.4
    drain_waiting_wh_per_min: float = 1.0
    charge_w: float = 512.0
    charging_destination: str = "CHARGER_1"
    destinations_file: str | None = None  # campus map or Directus-shaped list
    auto_tap_probability: float = 0.8  # chance a simulated customer taps at a stop
    seed: int | None = None  # reproducible taps
    debug_endpoints: bool = True
    # rosbridge simulation (WebSocket on the API port, path /): topics under /<ns>/...
    ros_namespace: str | None = None  # default: robot_id with "-" → "_" (tr3-1 → tr3_1)
    rosbridge_battery_hz: float = 1.0
    rosbridge_odom_hz: float = 5.0


class Destination(BaseModel):
    x: float
    y: float
    yaw: float
    name: str


def load_destinations(path: str | None) -> list[Destination]:
    """Accepts the campus map (`{"destinations": [...]}`), Directus (`{"data": [...]}`) or a
    bare list of `{x, y, yaw, name}` items."""
    if not path:
        return []
    raw: Any = json.loads(Path(path).read_text(encoding="utf-8"))
    items: list[dict[str, Any]] = (
        raw.get("destinations") or raw.get("data") or [] if isinstance(raw, dict) else raw
    )
    return [Destination(x=d["x"], y=d["y"], yaw=d["yaw"], name=d["name"]) for d in items]


@lru_cache
def get_settings() -> Settings:
    return Settings()
