import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import Destination, RobotRef
from app.core import outbox
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.pagination import PageParams
from app.core.state_machine import StateMachine
from app.modules.fleet import repository as repo
from app.modules.fleet.events import MissionPlanned
from app.modules.fleet.models import (
    Mission,
    MissionStop,
    MissionStopParcel,
    Robot,
    RobotDestination,
)
from app.modules.fleet.robots_config import RobotConfig
from app.modules.fleet.schemas import (
    DestinationKind,
    MissionState,
    MissionType,
    RobotModel,
    RobotState,
    Shelf,
)


async def get_destination(
    session: AsyncSession, destination_id: uuid.UUID
) -> RobotDestination | None:
    return await repo.get_destination(session, destination_id)


async def destinations_by_id(
    session: AsyncSession, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, RobotDestination]:
    return await repo.destinations_by_id(session, ids)


async def page_destinations(
    session: AsyncSession, params: PageParams, kind: DestinationKind | None
) -> tuple[list[RobotDestination], int]:
    return await repo.page_destinations(session, params, kind)


async def upsert_destination(
    session: AsyncSession, *, name: str, x: float, y: float, yaw: float, kind: DestinationKind
) -> RobotDestination:
    """Seed/sync helper: match by name, update coordinates."""
    destination = await repo.get_destination_by_name(session, name)
    if destination is None:
        destination = RobotDestination(name=name, x=x, y=y, yaw=yaw, kind=kind, stale=False)
        session.add(destination)
    else:
        destination.x, destination.y, destination.yaw, destination.kind = x, y, yaw, kind
        destination.stale = False
    await session.flush()
    return destination


# ---------- state machines (outline §3) ----------

R = RobotState
ROBOT_FLOW = StateMachine[RobotState](
    "robot",
    {
        # A robot that reappears can be in any state; telemetry tells which.
        R.OFFLINE: frozenset(
            {R.IDLE, R.DELIVERING, R.RETURNING, R.GOING_TO_CHARGE, R.CHARGING, R.ERROR}
        ),
        R.IDLE: frozenset({R.DELIVERING, R.GOING_TO_CHARGE, R.OFFLINE, R.ERROR}),
        R.DELIVERING: frozenset({R.RETURNING, R.IDLE, R.OFFLINE, R.ERROR}),
        R.RETURNING: frozenset({R.IDLE, R.OFFLINE, R.ERROR}),
        R.GOING_TO_CHARGE: frozenset({R.CHARGING, R.IDLE, R.OFFLINE, R.ERROR}),
        R.CHARGING: frozenset({R.IDLE, R.OFFLINE, R.ERROR}),
        R.ERROR: frozenset({R.IDLE, R.OFFLINE}),
    },
)

M = MissionState
MISSION_FLOW = StateMachine[MissionState](
    "mission",
    {
        M.PLANNED: frozenset({M.DISPATCHING, M.ABORTED}),
        # Uncertain dispatches are resolved by telemetry or an admin, never by resending.
        M.DISPATCHING: frozenset({M.DISPATCHED, M.ABORTED}),
        M.DISPATCHED: frozenset({M.IN_PROGRESS, M.COMPLETED, M.ABORTED}),
        M.IN_PROGRESS: frozenset({M.COMPLETED, M.ABORTED}),
    },
)


def set_robot_state(robot: Robot, target: RobotState) -> None:
    if robot.state is not target:
        ROBOT_FLOW.check(robot.state, target)
        robot.state = target


def set_mission_state(mission: Mission, target: MissionState) -> None:
    MISSION_FLOW.check(mission.state, target)
    mission.state = target


# ---------- robots ----------


async def ensure_robot(session: AsyncSession, cfg: RobotConfig) -> tuple[Robot, bool]:
    """Seed helper: create the robot if no robot has this name; never overwrite admin edits."""
    existing = await repo.get_robot_by_name(session, cfg.name)
    if existing is not None:
        return existing, False
    destinations = {
        d.name: d
        for d in [
            await repo.get_destination_by_name(session, cfg.return_destination),
            await repo.get_destination_by_name(session, cfg.charging_destination or ""),
        ]
        if d is not None
    }
    if cfg.return_destination not in destinations:
        raise ValueError(f"robot {cfg.name}: unknown return destination {cfg.return_destination}")
    robot = Robot(
        name=cfg.name,
        model=RobotModel(cfg.model),
        namespace=cfg.namespace,
        base_url=cfg.base_url,
        open_shelves=cfg.open_shelves,
        locked_compartments=cfg.locked_compartments,
        max_speed_mps=cfg.max_speed_mps,
        battery_capacity_wh=cfg.battery_capacity_wh,
        return_destination_id=destinations[cfg.return_destination].id,
        charging_destination_id=(
            destinations[cfg.charging_destination].id
            if cfg.charging_destination in destinations
            else None
        ),
        state=RobotState.OFFLINE,
    )
    session.add(robot)
    await session.flush()
    return robot, True


def _point(d: RobotDestination | None) -> Destination | None:
    return Destination(x=d.x, y=d.y, yaw=d.yaw, name=d.name) if d else None


def cloud_token_for(robot_name: str) -> SecretStr | None:
    """`TACTILE_TOKEN_<NAME>` from the environment (B7); never stored in the database."""
    value = getattr(get_settings(), f"tactile_token_{robot_name.replace('-', '_')}", None)
    if isinstance(value, SecretStr) and value.get_secret_value():
        return value
    return None


async def robot_ref(session: AsyncSession, robot: Robot) -> RobotRef:
    charger = (
        await repo.get_destination(session, robot.charging_destination_id)
        if robot.charging_destination_id
        else None
    )
    return RobotRef(
        id=robot.id,
        name=robot.name,
        model=robot.model.value,
        namespace=robot.namespace,
        base_url=robot.base_url,
        cloud_token=cloud_token_for(robot.name),
        charging_destination=_point(charger),
    )


# ---------- missions ----------


@dataclass(frozen=True)
class PlannedStop:
    destination_id: uuid.UUID
    shelf: Shelf | None
    parcel_ids: list[uuid.UUID]


async def plan_mission(
    session: AsyncSession,
    robot: Robot,
    mission_type: MissionType,
    stops: Sequence[PlannedStop],
    *,
    planning_run_id: uuid.UUID | None = None,
) -> Mission:
    """Store a mission (delivery: the robot's return point is appended as the last stop) and
    emit `MissionPlanned`. Nothing reaches the robot here: dispatch validates and claims it."""
    mission = Mission(
        robot_id=robot.id,
        planning_run_id=planning_run_id,
        type=mission_type,
        state=MissionState.PLANNED,
    )
    session.add(mission)
    await session.flush()
    seq = 0
    for stop in stops:
        seq += 1
        row = MissionStop(
            mission_id=mission.id, seq=seq, destination_id=stop.destination_id, shelf=stop.shelf
        )
        session.add(row)
        await session.flush()
        session.add_all(MissionStopParcel(stop_id=row.id, parcel_id=p) for p in stop.parcel_ids)
    if mission_type is MissionType.delivery:
        if robot.return_destination_id is None:
            raise AppError("no_return_destination", "The robot has no return destination", 409)
        session.add(
            MissionStop(
                mission_id=mission.id,
                seq=seq + 1,
                destination_id=robot.return_destination_id,
                is_return=True,
            )
        )
    await session.flush()
    outbox.add(session, MissionPlanned(mission_id=mission.id, robot_id=robot.id))
    return mission
