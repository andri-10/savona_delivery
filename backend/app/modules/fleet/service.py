import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import Destination, RobotRef
from app.core import outbox
from app.core.clock import clock
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import register_secret
from app.core.pagination import PageParams
from app.core.state_machine import StateMachine
from app.modules.fleet import access_codes
from app.modules.fleet import repository as repo
from app.modules.fleet.events import (
    MissionLoaded,
    MissionPlanned,
    RobotHoldChanged,
    RobotStateChanged,
)
from app.modules.fleet.models import (
    Mission,
    MissionStop,
    MissionStopParcel,
    Robot,
    RobotDestination,
    RobotSample,
)
from app.modules.fleet.robots_config import RobotConfig
from app.modules.fleet.schemas import (
    DestinationKind,
    MissionState,
    MissionType,
    RobotModel,
    RobotState,
    Shelf,
    StopOutcome,
)
from app.modules.parcels import service as parcels_service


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
        R.IDLE: frozenset({R.DELIVERING, R.RETURNING, R.GOING_TO_CHARGE, R.OFFLINE, R.ERROR}),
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


def _robot_path(current: RobotState, target: RobotState) -> list[RobotState] | None:
    """Shortest chain of allowed transitions (e.g. ERROR → IDLE → DELIVERING)."""
    frontier: list[list[RobotState]] = [[current]]
    seen = {current}
    while frontier:
        path = frontier.pop(0)
        for nxt in ROBOT_FLOW.transitions.get(path[-1], frozenset()):
            if nxt in seen:
                continue
            if nxt is target:
                return [*path[1:], nxt]
            seen.add(nxt)
            frontier.append([*path, nxt])
    return None


def set_robot_state(
    session: AsyncSession,
    robot: Robot,
    target: RobotState,
    at: datetime | None = None,
    *,
    observed: bool = False,
) -> bool:
    """Move the robot to `target` and emit `RobotStateChanged`; returns whether it changed.

    One allowed transition, else 409. `observed=True` (telemetry only: the robot *is* in that
    state) accepts a chain of allowed transitions, e.g. ERROR → IDLE → DELIVERING."""
    if robot.state is target:
        return False
    if observed:
        if _robot_path(robot.state, target) is None:
            ROBOT_FLOW.check(robot.state, target)  # raises invalid_transition
    else:
        ROBOT_FLOW.check(robot.state, target)
    previous = robot.state
    robot.state = target
    robot.state_since = at or clock.now()
    outbox.add(
        session,
        RobotStateChanged(
            robot_id=robot.id,
            from_state=previous.value,
            to_state=target.value,
            at=robot.state_since,
            battery_pct=robot.battery_pct,
        ),
    )
    return True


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


def _register_robot_secrets(robot: Robot) -> None:
    """Real robots' addresses and namespaces (B7: from robots.yaml / the database) are secrets
    for the logs. The docker fake robots' host names are not."""
    if get_settings().robot_mode == "fake":
        return
    if robot.base_url:
        parts = urlsplit(robot.base_url)
        register_secret(parts.hostname)
        register_secret(parts.netloc)
    register_secret(robot.namespace)


async def robot_ref(session: AsyncSession, robot: Robot) -> RobotRef:
    _register_robot_secrets(robot)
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
    """Store a mission (delivery: the robot's return point is appended as the last stop), assign
    its parcels (AT_DEPOT → ASSIGNED; 409 if one is not at the depot) and emit `MissionPlanned`.
    Nothing reaches the robot here: dispatch validates and claims it."""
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
        if stop.shelf is Shelf.locked:
            access_codes.issue(session, row)  # TR4 door code (D13); sent by dispatch only
        session.add_all(MissionStopParcel(stop_id=row.id, parcel_id=p) for p in stop.parcel_ids)
        await parcels_service.assign_all(session, stop.parcel_ids)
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


# ---------- KPIs ----------


@dataclass(frozen=True)
class MissionTimes:
    robot_id: uuid.UUID
    robot_name: str
    state: MissionState
    started_at: datetime | None
    finished_at: datetime | None


async def missions_started_between(
    session: AsyncSession, start: datetime, end: datetime
) -> list[MissionTimes]:
    rows = await session.execute(
        select(Mission, Robot.name)
        .join(Robot, Robot.id == Mission.robot_id)
        .where(Mission.started_at >= start, Mission.started_at < end)
    )
    return [
        MissionTimes(m.robot_id, name, m.state, m.started_at, m.finished_at) for m, name in rows
    ]


async def stop_arrivals_between(
    session: AsyncSession, start: datetime, end: datetime
) -> list[tuple[uuid.UUID, datetime]]:
    """(parcel id, when its robot reached the parcel's stop) for stops reached in the period."""
    rows = await session.execute(
        select(MissionStopParcel.parcel_id, MissionStop.arrived_at)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .where(MissionStop.arrived_at >= start, MissionStop.arrived_at < end)
    )
    return [(pid, at) for pid, at in rows if at is not None]


async def deliveries_between(
    session: AsyncSession, start: datetime, end: datetime
) -> list[tuple[uuid.UUID, datetime]]:
    """(parcel id, robot arrival at its stop) for stops left CONFIRMED (collected) and reached
    in the period."""
    rows = await session.execute(
        select(MissionStopParcel.parcel_id, MissionStop.arrived_at)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .where(
            MissionStop.arrived_at >= start,
            MissionStop.arrived_at < end,
            MissionStop.outcome == StopOutcome.CONFIRMED,
        )
    )
    return [(pid, at) for pid, at in rows if at is not None]


@dataclass(frozen=True)
class RobotTimes:
    robot_id: uuid.UUID
    robot_name: str
    mission_s: float  # time on missions (dispatch → finish), clipped to the period
    missions: int  # missions overlapping the period
    online_s: float  # from telemetry samples


async def robot_times(
    session: AsyncSession, start: datetime, end: datetime, sample_s: float
) -> list[RobotTimes]:
    """Per robot: mission time and online time in [start, end). Open missions count up to now.
    Online = consecutive telemetry samples (one per `sample_s` while polled) not OFFLINE; gaps
    longer than three sample periods (worker down) are not counted."""
    now = clock.now()
    robots = await repo.list_robots(session)
    missions = await session.execute(
        select(Mission.robot_id, Mission.started_at, Mission.finished_at).where(
            Mission.started_at.is_not(None),
            Mission.started_at < end,
            (Mission.finished_at.is_(None)) | (Mission.finished_at > start),
        )
    )
    mission_s: dict[uuid.UUID, float] = {}
    counts: dict[uuid.UUID, int] = {}
    for robot_id, started, finished in missions:
        if started is None:
            continue
        a, b = max(started, start), min(finished or now, end)
        mission_s[robot_id] = mission_s.get(robot_id, 0.0) + max(0.0, (b - a).total_seconds())
        counts[robot_id] = counts.get(robot_id, 0) + 1
    prev_ts = func.lag(RobotSample.ts).over(
        partition_by=RobotSample.robot_id, order_by=RobotSample.ts
    )
    prev_state = func.lag(RobotSample.state).over(
        partition_by=RobotSample.robot_id, order_by=RobotSample.ts
    )
    samples = (
        select(
            RobotSample.robot_id,
            RobotSample.ts,
            prev_ts.label("prev_ts"),
            prev_state.label("prev_state"),
        )
        .where(RobotSample.ts >= start, RobotSample.ts < end)
        .subquery()
    )
    gap = func.extract("epoch", samples.c.ts - samples.c.prev_ts)
    online: dict[uuid.UUID, float] = dict(
        (
            await session.execute(
                select(samples.c.robot_id, func.sum(gap))
                .where(
                    samples.c.prev_ts.is_not(None),
                    samples.c.prev_state != RobotState.OFFLINE,
                    gap <= 3 * sample_s,
                )
                .group_by(samples.c.robot_id)
            )
        ).all()
    )
    return [
        RobotTimes(
            r.id,
            r.name,
            mission_s.get(r.id, 0.0),
            counts.get(r.id, 0),
            float(online.get(r.id) or 0.0),
        )
        for r in robots
    ]


# ---------- holds and loading (planning safety) ----------


async def hold_robot(
    session: AsyncSession, robot_id: uuid.UUID, reason: str, *, by_admin: bool = False
) -> bool:
    robot = await repo.lock_robot(session, robot_id)
    if robot is None:
        return False
    changed = not robot.on_hold
    robot.on_hold = True
    robot.hold_reason = ("admin: " if by_admin else "") + reason[:30]
    if changed:
        outbox.add(session, RobotHoldChanged(robot_id=robot.id, on_hold=True))
    return changed


async def release_robot(session: AsyncSession, robot_id: uuid.UUID) -> bool:
    robot = await repo.lock_robot(session, robot_id)
    if robot is None:
        return False
    changed = robot.on_hold
    robot.on_hold, robot.hold_reason = False, None
    if changed:
        outbox.add(session, RobotHoldChanged(robot_id=robot.id, on_hold=False))
    return changed


async def confirm_loaded(session: AsyncSession, mission_id: uuid.UUID) -> Mission:
    """Depot staff loaded the shelves of a PLANNED mission (B10): it may now be dispatched
    (dispatch still validates and claims it)."""
    mission = await repo.lock_mission(session, mission_id)
    if mission is None:
        raise AppError("not_found", "Mission not found", 404)
    if mission.state is not MissionState.PLANNED:
        raise AppError("mission_not_planned", "Only a planned mission waits for loading", 409)
    if mission.loaded_at is None:
        mission.loaded_at = clock.now()
        outbox.add(session, MissionLoaded(mission_id=mission.id, robot_id=mission.robot_id))
    return mission


async def open_mission_id(session: AsyncSession, robot_id: uuid.UUID) -> uuid.UUID | None:
    """PLANNED or active: a robot with one gets no other (planning, dispatch)."""
    return await repo.open_mission_id(session, robot_id)


@dataclass(frozen=True)
class RobotBattery:
    id: uuid.UUID
    name: str
    model: RobotModel
    state: RobotState
    battery_pct: float | None
    battery_capacity_wh: float
    charging: bool
    charging_destination: str | None


async def robot_batteries(session: AsyncSession) -> list[RobotBattery]:
    robots = await repo.list_robots(session)
    chargers = await repo.destinations_by_id(
        session, [r.charging_destination_id for r in robots if r.charging_destination_id]
    )
    return [
        RobotBattery(
            r.id,
            r.name,
            r.model,
            r.state,
            r.battery_pct,
            r.battery_capacity_wh,
            r.charging or r.state is RobotState.CHARGING,
            chargers[r.charging_destination_id].name
            if r.charging_destination_id in chargers
            else None,
        )
        for r in robots
    ]


async def get_robot_exists(session: AsyncSession, robot_id: uuid.UUID) -> bool:
    return await repo.get_robot(session, robot_id) is not None


async def robot_name(session: AsyncSession, robot_id: uuid.UUID) -> str | None:
    robot = await repo.get_robot(session, robot_id)
    return robot.name if robot else None
