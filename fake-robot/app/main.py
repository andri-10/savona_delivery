"""Fake Tactile robot (one process per robot).

Phase 0 placeholder: serves `/status` with the same keys, order and types as the TR3
developer manual's example (values are those of an idle robot), accepts `say`/`stop_mission`,
and refuses missions (501) until the simulation is built in phase 3.
"""

import logging
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pydantic_settings import BaseSettings

logger = logging.getLogger("fake_robot")


class Settings(BaseSettings):
    robot_id: str = "tr3-1"
    robot_model: Literal["TR3", "TR4"] = "TR3"
    start_x: float = 0.0
    start_y: float = 0.0
    start_yaw: float = 0.0
    battery_pct: float = 100.0


class Destination(BaseModel):
    x: float
    y: float
    yaw: float
    name: str


class SayIn(BaseModel):
    message: str


settings = Settings()
app = FastAPI(title=f"Fake Tactile robot {settings.robot_id} ({settings.robot_model})")


@app.get("/status")
async def status() -> dict[str, Any]:
    # Same keys, order and types as the manual's example response.
    return {
        "current_mission_destinations": [],
        "x": settings.start_x,
        "y": settings.start_y,
        "yaw": settings.start_yaw,
        "battery_percentage": settings.battery_pct,
        "current_destination_index": 0,
        "wait_remaining_time": 0,
        "loop_mission": False,
        "last_mission_type": "",
        "last_mission_aborted": False,
        "occupied": False,
        "paused": False,
        "localization_received": True,
        "odom_received": True,
        "localization_is_fine": True,
        "navigation_is_fine": True,
        "configuration_is_fine": True,
        "network_is_fine": True,
        "cameras_are_fine": True,
        "cloud_is_fine": True,
        "error_message": "",
    }


@app.post("/execute_mission")
async def execute_mission() -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content={"detail": "Fake robot placeholder: missions are simulated from phase 3."},
    )


@app.post("/stop_mission")
async def stop_mission() -> dict[str, str]:
    return {"result": "ok"}


@app.post("/say")
async def say(body: SayIn) -> dict[str, str]:
    logger.info("[%s] say: %s", settings.robot_id, body.message)
    return {"result": "ok"}
