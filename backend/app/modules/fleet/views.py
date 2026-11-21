"""Admin read models for robots and missions (no addresses or tokens ever leave here)."""

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import clock
from app.core.errors import AppError, require_aware
from app.core.pagination import Page, PageParams
from app.modules.customers import service as customers_service
from app.modules.fleet import repository as repo
from app.modules.fleet.models import (
    ACTIVE_MISSION_STATES,
    Mission,
    MissionStop,
    MissionStopParcel,
    Robot,
    RobotSample,
)
from app.modules.fleet.schemas import (
    MissionDetailOut,
    MissionOut,
    MissionState,
    MissionStopOut,
    MissionType,
    PointOut,
    RobotDetailOut,
    RobotHealthOut,
    RobotOut,
    RobotSampleOut,
    StopOutcome,
    TelemetryOut,
)

MAX_TELEMETRY_POINTS = 1000
MAX_TELEMETRY_RANGE = timedelta(days=7)


def robot_not_found() -> AppError:
    return AppError("not_found", "Robot not found", 404)


async def _active_missions(
    session: AsyncSession, robot_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, Mission]:
    if not robot_ids:
        return {}
    rows = await session.scalars(
        select(Mission)
        .where(Mission.robot_id.in_(robot_ids), Mission.state.in_(ACTIVE_MISSION_STATES))
        .execution_options(populate_existing=True)
    )
    return {m.robot_id: m for m in rows}


def _robot_out(robot: Robot, mission: Mission | None) -> RobotOut:
    return RobotOut(
        id=robot.id,
        name=robot.name,
        model=robot.model,
        state=robot.state,
        battery_pct=robot.battery_pct,
        speed_mps=robot.speed_mps,
        x=robot.x,
        y=robot.y,
        yaw=robot.yaw,
        open_shelves=robot.open_shelves,
        locked_compartments=robot.locked_compartments,
        current_mission_id=mission.id if mission else None,
        last_seen_at=robot.last_seen_at,
        on_hold=robot.on_hold,
        hold_reason=robot.hold_reason,
    )


async def robot_out(session: AsyncSession, robot_id: uuid.UUID) -> RobotOut | None:
    robot = await session.get(Robot, robot_id, populate_existing=True)
    if robot is None:
        return None
    return _robot_out(robot, (await _active_missions(session, [robot.id])).get(robot.id))


async def page_robots(session: AsyncSession, params: PageParams) -> Page[RobotOut]:
    total = int(await session.scalar(select(func.count()).select_from(Robot)) or 0)
    robots = list(
        await session.scalars(
            select(Robot)
            .order_by(Robot.name)
            .offset(params.offset)
            .limit(params.size)
            .execution_options(populate_existing=True)
        )
    )
    active = await _active_missions(session, [r.id for r in robots])
    return Page(
        items=[_robot_out(r, active.get(r.id)) for r in robots],
        total=total,
        page=params.page,
        size=params.size,
    )


async def robot_detail(session: AsyncSession, robot_id: uuid.UUID) -> RobotDetailOut:
    robot = await session.get(Robot, robot_id, populate_existing=True)
    if robot is None:
        raise robot_not_found()
    mission = (await _active_missions(session, [robot.id])).get(robot.id)
    stops = await repo.stops_of(session, mission.id) if mission else []
    points = await repo.destinations_by_id(
        session,
        [
            *(s.destination_id for s in stops),
            *(d for d in (robot.return_destination_id, robot.charging_destination_id) if d),
        ],
    )
    health = RobotHealthOut.model_validate(robot.health) if robot.health else None
    return RobotDetailOut(
        **_robot_out(robot, mission).model_dump(),
        health=health,
        max_speed_mps=robot.max_speed_mps,
        battery_capacity_wh=robot.battery_capacity_wh,
        charging=robot.charging,
        wait_remaining_s=robot.wait_remaining_s,
        current_mission=(await _mission_outs(session, [mission]))[0] if mission else None,
        route=[
            PointOut(
                name=points[s.destination_id].name,
                x=points[s.destination_id].x,
                y=points[s.destination_id].y,
                yaw=points[s.destination_id].yaw,
            )
            for s in stops
            if s.destination_id in points
        ],
        return_destination_name=(
            points[robot.return_destination_id].name
            if robot.return_destination_id in points
            else None
        ),
        charging_destination_name=(
            points[robot.charging_destination_id].name
            if robot.charging_destination_id in points
            else None
        ),
    )


async def telemetry(
    session: AsyncSession, robot_id: uuid.UUID, start: datetime | None, end: datetime | None
) -> TelemetryOut:
    if await repo.get_robot(session, robot_id) is None:
        raise robot_not_found()
    require_aware(start, end)
    end = end or clock.now()
    start = start or end - timedelta(hours=1)
    if start >= end:
        raise AppError("invalid_range", "`from` must be before `to`", 422)
    if end - start > MAX_TELEMETRY_RANGE:
        raise AppError("invalid_range", "At most 7 days per request", 422)
    rows = list(
        await session.scalars(
            select(RobotSample)
            .where(RobotSample.robot_id == robot_id, RobotSample.ts >= start, RobotSample.ts <= end)
            .order_by(RobotSample.ts)
        )
    )
    step = max(1, -(-len(rows) // MAX_TELEMETRY_POINTS))  # ceil: thin out long ranges
    return TelemetryOut(
        robot_id=robot_id,
        **{"from": start},
        to=end,
        samples=[
            RobotSampleOut(
                ts=r.ts,
                x=r.x,
                y=r.y,
                yaw=r.yaw,
                battery_pct=r.battery_pct,
                speed_mps=r.speed_mps,
                state=r.state,
            )
            for r in rows[::step]
        ],
    )


# ---------- missions ----------


async def _mission_outs(session: AsyncSession, missions: Sequence[Mission]) -> list[MissionOut]:
    if not missions:
        return []
    ids = [m.id for m in missions]
    names = dict(
        (
            await session.execute(
                select(Robot.id, Robot.name).where(Robot.id.in_({m.robot_id for m in missions}))
            )
        ).all()
    )
    stop_counts = dict(
        (
            await session.execute(
                select(MissionStop.mission_id, func.count())
                .where(MissionStop.mission_id.in_(ids), MissionStop.is_return.is_(False))
                .group_by(MissionStop.mission_id)
            )
        ).all()
    )
    parcel_counts = dict(
        (
            await session.execute(
                select(MissionStop.mission_id, func.count())
                .join(MissionStopParcel, MissionStopParcel.stop_id == MissionStop.id)
                .where(MissionStop.mission_id.in_(ids))
                .group_by(MissionStop.mission_id)
            )
        ).all()
    )
    return [
        MissionOut(
            id=m.id,
            robot_id=m.robot_id,
            robot_name=names.get(m.robot_id, ""),
            planning_run_id=m.planning_run_id,
            type=m.type,
            state=m.state,
            stop_count=int(stop_counts.get(m.id, 0)),
            parcel_count=int(parcel_counts.get(m.id, 0)),
            created_at=m.created_at,
            loaded_at=m.loaded_at,
            started_at=m.started_at,
            finished_at=m.finished_at,
        )
        for m in missions
    ]


async def mission_out(session: AsyncSession, mission_id: uuid.UUID) -> MissionOut | None:
    mission = await repo.get_mission(session, mission_id)
    return (await _mission_outs(session, [mission]))[0] if mission else None


async def page_missions(
    session: AsyncSession,
    params: PageParams,
    *,
    robot_id: uuid.UUID | None,
    states: Sequence[MissionState] | None,
) -> Page[MissionOut]:
    query = select(Mission)
    if robot_id is not None:
        query = query.where(Mission.robot_id == robot_id)
    if states:
        query = query.where(Mission.state.in_(states))
    total = int(await session.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = list(
        await session.scalars(
            query.order_by(Mission.created_at.desc(), Mission.id)
            .offset(params.offset)
            .limit(params.size)
        )
    )
    return Page(
        items=await _mission_outs(session, rows), total=total, page=params.page, size=params.size
    )


async def mission_detail(session: AsyncSession, mission_id: uuid.UUID) -> MissionDetailOut:
    mission = await repo.get_mission(session, mission_id)
    if mission is None:
        raise AppError("not_found", "Mission not found", 404)
    stops = await repo.stops_of(session, mission.id)
    points = await repo.destinations_by_id(session, [s.destination_id for s in stops])
    buildings = await customers_service.buildings_for_destinations(
        session, [s.destination_id for s in stops]
    )
    parcels = await repo.parcels_by_stop(session, [s.id for s in stops])
    (summary,) = await _mission_outs(session, [mission])
    return MissionDetailOut(
        **summary.model_dump(),
        aborted_reason=mission.aborted_reason,
        stops=[
            MissionStopOut(
                seq=s.seq,
                destination_id=s.destination_id,
                destination_name=points[s.destination_id].name
                if s.destination_id in points
                else "",
                building_name=buildings[s.destination_id][1]
                if s.destination_id in buildings
                else None,
                is_return=s.is_return,
                shelf=s.shelf,
                parcel_ids=parcels.get(s.id, []),
                arrived_at=s.arrived_at,
                left_at=s.left_at,
                # Only delivery stops hand something over; the return point and a parking
                # mission's destination (charger or depot) have no outcome.
                outcome=None
                if s.is_return or mission.type is MissionType.parking
                else (s.outcome or StopOutcome.PENDING),
            )
            for s in stops
        ],
    )
