"""Fake Tactile robot (one process per robot): the REST API of the TR3 developer manual
(docs/context/03-robots.md §4) on port 18080, backed by a simulation (`app/sim.py`).

Only the manual's endpoints exist (`execute_mission`, `stop_mission`, `status`, `say`) plus the
Directus-shaped `GET /items/Destination` of the cloud, a read-only rosbridge simulation on the
WebSocket path `/` (`app/rosbridge.py`), and `/debug/*` for tests and demos (never used by
backend code paths). Request bodies are strict: unknown fields are refused, like
anything else outside the manual's API.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Query, Request, Response, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.config import Destination, Settings, get_settings, load_destinations
from app.rosbridge import Mode as RosbridgeMode
from app.rosbridge import RosbridgeSim
from app.sim import FakeRobot, MissionRefused

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("fake_robot")


class MissionDestination(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    x: float
    y: float
    yaw: float
    name: str = Field(min_length=1)


class ExecuteMissionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    destinations: list[MissionDestination]
    mission_type: Literal["delivery", "clear", "parking"]
    loop_mission: bool
    # TODO(B1): the real field name is unknown; the fake accepts "access_code" (TR4 only).
    access_code: str | None = Field(default=None, pattern=r"^\d{4,8}$")


class SayIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    message: str = Field(min_length=1, max_length=500)


class TapIn(BaseModel):
    """Debug only: what a customer types on the TR4 keypad before tapping."""

    model_config = ConfigDict(extra="forbid", strict=True)

    code: str | None = Field(default=None, pattern=r"^\d{4,8}$")


class OfflineWindow:
    """`/debug/offline`: the robot stops answering its API for a while (503)."""

    def __init__(self) -> None:
        self.until = 0.0

    @property
    def active(self) -> bool:
        return time.monotonic() < self.until


def create_app(settings: Settings | None = None, *, simulate: bool = True) -> FastAPI:
    settings = settings or get_settings()
    robot = FakeRobot.create(settings, load_destinations(settings.destinations_file))
    offline = OfflineWindow()
    ros = RosbridgeSim(robot, settings, offline=offline)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        tasks = [asyncio.create_task(ros.run())]
        if simulate:
            tasks.append(asyncio.create_task(_simulate(robot, settings)))
        yield
        await ros.disconnect_all()
        for task in tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(
        title=f"Fake Tactile robot {settings.robot_id} ({settings.robot_model})",
        lifespan=lifespan,
    )
    app.state.robot = robot
    app.state.offline = offline
    app.state.rosbridge = ros

    @app.middleware("http")
    async def unreachable_while_offline(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if offline.active and not request.url.path.startswith("/debug"):
            return JSONResponse(status_code=503, content={"detail": "robot offline (simulated)"})
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def bad_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # The manual documents no error format; 400 with a short reason is enough for tests.
        reasons = [{"loc": [str(p) for p in e["loc"]], "msg": e["msg"]} for e in exc.errors()[:3]]
        return JSONResponse(status_code=400, content={"detail": reasons})

    @app.get("/status")
    async def status() -> dict[str, Any]:
        return robot.status()

    @app.post("/execute_mission")
    async def execute_mission(body: ExecuteMissionIn) -> JSONResponse:
        destinations = [Destination(**d.model_dump()) for d in body.destinations]
        try:
            robot.execute_mission(
                destinations, body.mission_type, body.loop_mission, body.access_code
            )
        except MissionRefused as exc:
            logger.info("[%s] execute_mission refused: %s", settings.robot_id, exc.detail)
            return JSONResponse(status_code=exc.status, content={"detail": exc.detail})
        logger.info(
            "[%s] execute_mission %s: %s%s",
            settings.robot_id,
            body.mission_type,
            " → ".join(d.name for d in destinations),
            " (with access code)" if body.access_code else "",  # never the code itself
        )
        return JSONResponse(status_code=200, content={"result": "ok"})

    @app.post("/stop_mission")
    async def stop_mission() -> dict[str, str]:
        robot.stop_mission()
        logger.info("[%s] stop_mission", settings.robot_id)
        return {"result": "ok"}

    @app.post("/say")
    async def say(body: SayIn) -> dict[str, str]:
        logger.info("[%s] say: %s", settings.robot_id, body.message)
        return {"result": "ok"}

    @app.websocket("/")
    async def rosbridge(ws: WebSocket) -> None:
        """rosbridge v2 (read-only topics; see app/rosbridge.py)."""
        await ros.serve(ws)

    @app.get("/items/Destination")
    async def cloud_destinations() -> dict[str, list[dict[str, Any]]]:
        """The cloud's Directus listing (read-only), so cloud-mode code can be tested."""
        return {"data": [d.model_dump() for d in robot.known_destinations]}

    if settings.debug_endpoints:
        _add_debug_routes(app, robot, offline, ros)
    return app


def _add_debug_routes(
    app: FastAPI, robot: FakeRobot, offline: OfflineWindow, ros: RosbridgeSim
) -> None:
    @app.post("/debug/tap")
    async def tap(body: TapIn | None = None) -> dict[str, bool]:
        """`{"code": ...}` in the body (never the URL, which lands in access logs)."""
        return {"tapped": robot.tap(body.code if body else None)}

    @app.post("/debug/no_show")
    async def no_show(
        destination: Annotated[str, Query(min_length=1, max_length=100)],
    ) -> dict[str, list[str]]:
        """Nobody comes at the robot's next visit to `destination`: that stop times out."""
        robot.no_show.add(destination)
        return {"no_show": sorted(robot.no_show)}

    @app.delete("/debug/no_show")
    async def clear_no_show() -> dict[str, list[str]]:
        robot.no_show.clear()
        return {"no_show": []}

    @app.post("/debug/offline")
    async def go_offline(seconds: Annotated[float, Query(gt=0, le=3600)] = 30) -> dict[str, float]:
        offline.until = time.monotonic() + seconds
        return {"offline_for_s": seconds}

    @app.post("/debug/online")
    async def go_online() -> dict[str, bool]:
        offline.until = 0.0
        return {"online": True}

    @app.post("/debug/fail")
    async def fail(message: str = "Navigation failure (simulated)") -> dict[str, bool]:
        robot.fail(message)
        return {"failed": True}

    @app.post("/debug/recover")
    async def recover() -> dict[str, bool]:
        robot.recover()
        return {"recovered": True}

    @app.post("/debug/battery")
    async def battery(pct: Annotated[float, Query(ge=0, le=100)]) -> dict[str, float]:
        robot.set_battery(pct)
        return {"battery_percentage": robot.battery_percentage}

    @app.post("/debug/occupied")
    async def occupied(value: bool = True) -> dict[str, bool]:
        """Busy without a mission from us (e.g. someone started one on the robot's screen)."""
        robot.forced_occupied = value
        return {"occupied": robot.busy}

    @app.post("/debug/step")
    async def step(seconds: Annotated[float, Query(gt=0, le=36000)]) -> dict[str, Any]:
        """Advance simulated time at once (tests, demos)."""
        _advance(robot, seconds)
        return robot.status()

    @app.post("/debug/auto_tap")
    async def auto_tap(
        probability: Annotated[float, Query(ge=0, le=1)],
        after_s: Annotated[float | None, Query(ge=0, le=3600)] = None,
    ) -> dict[str, float | None]:
        """Chance that a simulated customer taps at each stop (0 = only /debug/tap);
        `after_s`: they tap exactly that long (simulated) after the robot arrived."""
        robot.auto_tap_probability = probability
        robot.auto_tap_after_s = after_s
        return {"auto_tap_probability": probability, "auto_tap_after_s": after_s}

    @app.post("/debug/time_scale")
    async def time_scale(value: Annotated[float, Query(ge=0, le=1000)]) -> dict[str, float]:
        """Speed of the background clock; 0 freezes it (tests then drive time with /debug/step)."""
        robot.time_scale = value
        return {"time_scale": value}

    @app.post("/debug/reset")
    async def reset() -> dict[str, bool]:
        robot.reset()
        offline.until = 0.0
        ros.replay_tap = False
        await ros.set_mode("up")  # the record of refused ops is kept
        return {"reset": True}

    @app.post("/debug/rosbridge")
    async def rosbridge_mode(mode: RosbridgeMode, replay_tap: bool = False) -> dict[str, Any]:
        """up | silent (stale topics, sockets open) | down (sockets closed, refused);
        `replay_tap`: each new input subscription first gets one old tap (latched topic)."""
        ros.replay_tap = replay_tap
        await ros.set_mode(mode)
        return ros.debug_state()

    @app.get("/debug/state")
    async def state() -> dict[str, Any]:
        return {**robot.debug_state(), "rosbridge": ros.debug_state()}


def _advance(robot: FakeRobot, seconds: float, chunk: float = 0.5) -> None:
    while seconds > 0:
        dt = min(chunk, seconds)
        robot.step(dt)
        seconds -= dt


async def _simulate(robot: FakeRobot, settings: Settings) -> None:
    last = time.monotonic()
    while True:
        await asyncio.sleep(settings.tick_s)
        now = time.monotonic()
        _advance(robot, (now - last) * robot.time_scale)
        last = now


app = create_app()
