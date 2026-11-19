"""Read model: which robot, mission, stop and shelf a parcel is on, and when it should arrive.

Used by the parcels views (customer detail, admin list). Imports no other module's service, so
the parcels module can use it without an import cycle.

ETA (an estimate, not a promise): from the robot's last known position along the stops it has
not left yet, at the planning speed with the route factor, plus the worst-case wait at every
stop before the parcel's (same assumptions as mission validation; B8 for the real wait time).
"""

import math
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fleet.models import (
    OPEN_MISSION_STATES,
    Mission,
    MissionStop,
    MissionStopParcel,
    Robot,
    RobotDestination,
)
from app.modules.fleet.schemas import MissionState, RobotModel, Shelf

DEPARTED = (MissionState.DISPATCHED, MissionState.IN_PROGRESS)


@dataclass(frozen=True)
class EtaModel:
    speed_mps: float
    route_factor: float
    stop_wait_s: float


@dataclass(frozen=True)
class Assignment:
    parcel_id: uuid.UUID
    robot_id: uuid.UUID
    robot_name: str
    robot_model: RobotModel
    robot_x: float | None
    robot_y: float | None
    robot_battery_pct: float | None
    mission_id: uuid.UUID
    mission_state: MissionState
    stop_seq: int
    shelf: Shelf | None
    arrived_at: datetime | None
    left_at: datetime | None
    eta: datetime | None

    @property
    def departed(self) -> bool:
        return self.mission_state in DEPARTED


async def for_parcels(
    session: AsyncSession,
    parcel_ids: Sequence[uuid.UUID],
    *,
    now: datetime,
    eta: EtaModel | None = None,
    open_only: bool = True,
) -> dict[uuid.UUID, Assignment]:
    """The parcel's open mission (`open_only`), else its most recent one."""
    if not parcel_ids:
        return {}
    query = (
        select(MissionStopParcel.parcel_id, MissionStop, Mission, Robot)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .join(Mission, Mission.id == MissionStop.mission_id)
        .join(Robot, Robot.id == Mission.robot_id)
        .where(MissionStopParcel.parcel_id.in_(parcel_ids))
        .order_by(MissionStopParcel.parcel_id, Mission.created_at.desc(), Mission.id)
    )
    if open_only:
        query = query.where(Mission.state.in_(OPEN_MISSION_STATES))
    latest: dict[uuid.UUID, tuple[MissionStop, Mission, Robot]] = {}
    for parcel_id, stop, mission, robot in await session.execute(query):
        latest.setdefault(parcel_id, (stop, mission, robot))
    if not latest:
        return {}

    moving = {m.id for _, m, _ in latest.values() if m.state in DEPARTED}
    routes = await _routes(session, moving) if eta is not None else {}
    out: dict[uuid.UUID, Assignment] = {}
    for parcel_id, (stop, mission, robot) in latest.items():
        out[parcel_id] = Assignment(
            parcel_id=parcel_id,
            robot_id=robot.id,
            robot_name=robot.name,
            robot_model=robot.model,
            robot_x=robot.x,
            robot_y=robot.y,
            robot_battery_pct=robot.battery_pct,
            mission_id=mission.id,
            mission_state=mission.state,
            stop_seq=stop.seq,
            shelf=stop.shelf,
            arrived_at=stop.arrived_at,
            left_at=stop.left_at,
            eta=_eta(stop, robot, routes.get(mission.id, []), now, eta)
            if eta is not None and mission.id in moving
            else None,
        )
    return out


def parcels_on_robot(robot_id: uuid.UUID) -> Select[uuid.UUID]:
    """Subquery: parcels on the robot's open mission (admin filter)."""
    return (
        select(MissionStopParcel.parcel_id)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .join(Mission, Mission.id == MissionStop.mission_id)
        .where(Mission.robot_id == robot_id, Mission.state.in_(OPEN_MISSION_STATES))
    )


_Point = tuple[int, float, float, datetime | None]  # seq, x, y, left_at


async def _routes(
    session: AsyncSession, mission_ids: set[uuid.UUID]
) -> dict[uuid.UUID, list[_Point]]:
    if not mission_ids:
        return {}
    rows = await session.execute(
        select(
            MissionStop.mission_id,
            MissionStop.seq,
            RobotDestination.x,
            RobotDestination.y,
            MissionStop.left_at,
        )
        .join(RobotDestination, RobotDestination.id == MissionStop.destination_id)
        .where(MissionStop.mission_id.in_(mission_ids))
        .order_by(MissionStop.mission_id, MissionStop.seq)
    )
    routes: dict[uuid.UUID, list[_Point]] = defaultdict(list)
    for mission_id, seq, x, y, left_at in rows:
        routes[mission_id].append((seq, x, y, left_at))
    return routes


def _eta(
    stop: MissionStop, robot: Robot, route: list[_Point], now: datetime, model: EtaModel
) -> datetime | None:
    if stop.arrived_at is not None:
        return stop.arrived_at
    if stop.left_at is not None or robot.x is None or robot.y is None:
        return None
    speed = min(model.speed_mps, robot.max_speed_mps) or model.speed_mps
    ahead = [p for p in route if p[0] <= stop.seq and p[3] is None]
    meters, waits = 0.0, 0
    x, y = robot.x, robot.y
    for seq, px, py, _ in ahead:
        meters += math.hypot(px - x, py - y)
        x, y = px, py
        if seq < stop.seq:
            waits += 1
    seconds = meters * model.route_factor / speed + waits * model.stop_wait_s
    return now + timedelta(seconds=round(seconds))
