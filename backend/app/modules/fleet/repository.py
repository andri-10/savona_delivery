import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import PageParams
from app.modules.fleet.models import (
    ACTIVE_MISSION_STATES,
    OPEN_MISSION_STATES,
    DestinationSync,
    Mission,
    MissionStop,
    MissionStopParcel,
    Robot,
    RobotDestination,
)
from app.modules.fleet.schemas import DestinationKind, MissionType


async def get_destination(
    session: AsyncSession, destination_id: uuid.UUID
) -> RobotDestination | None:
    return await session.get(RobotDestination, destination_id)


async def destinations_by_id(
    session: AsyncSession, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, RobotDestination]:
    if not ids:
        return {}
    rows = await session.scalars(select(RobotDestination).where(RobotDestination.id.in_(ids)))
    return {d.id: d for d in rows}


async def get_destination_by_name(session: AsyncSession, name: str) -> RobotDestination | None:
    return await session.scalar(select(RobotDestination).where(RobotDestination.name == name))


async def all_destinations(session: AsyncSession) -> list[RobotDestination]:
    return list(await session.scalars(select(RobotDestination).order_by(RobotDestination.name)))


async def lock_destinations(
    session: AsyncSession, ids: Sequence[uuid.UUID]
) -> list[RobotDestination]:
    rows = await session.scalars(
        select(RobotDestination)
        .where(RobotDestination.id.in_(ids))
        .order_by(RobotDestination.id)
        .with_for_update()
    )
    return list(rows)


async def destinations_used_by_fleet(
    session: AsyncSession, ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    """Destinations a robot (return/charging point) or any mission stop refers to."""
    if not ids:
        return set()
    robots = await session.execute(
        select(Robot.return_destination_id, Robot.charging_destination_id).where(
            or_(Robot.return_destination_id.in_(ids), Robot.charging_destination_id.in_(ids))
        )
    )
    used = {d for row in robots for d in row if d is not None}
    stops = await session.scalars(
        select(MissionStop.destination_id).where(MissionStop.destination_id.in_(ids)).distinct()
    )
    return (used | set(stops)) & set(ids)


async def latest_destination_sync(session: AsyncSession) -> DestinationSync | None:
    return await session.scalar(
        select(DestinationSync).order_by(DestinationSync.started_at.desc()).limit(1)
    )


async def page_destinations(
    session: AsyncSession, params: PageParams, kind: DestinationKind | None
) -> tuple[list[RobotDestination], int]:
    query = select(RobotDestination)
    if kind is not None:
        query = query.where(RobotDestination.kind == kind)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(
        query.order_by(RobotDestination.name).offset(params.offset).limit(params.size)
    )
    return list(rows), int(total or 0)


# ---------- robots ----------


async def get_robot(session: AsyncSession, robot_id: uuid.UUID) -> Robot | None:
    return await session.get(Robot, robot_id)


async def get_robot_by_name(session: AsyncSession, name: str) -> Robot | None:
    return await session.scalar(select(Robot).where(Robot.name == name))


async def lock_robot(session: AsyncSession, robot_id: uuid.UUID) -> Robot | None:
    return await session.scalar(
        select(Robot)
        .where(Robot.id == robot_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def list_robots(session: AsyncSession) -> list[Robot]:
    return list(await session.scalars(select(Robot).order_by(Robot.name)))


# ---------- missions ----------


async def lock_mission(
    session: AsyncSession, mission_id: uuid.UUID, *, skip_locked: bool = False
) -> Mission | None:
    """`skip_locked`: None if another transaction holds it (for background sweeps that must
    not wait behind dispatch or telemetry)."""
    return await session.scalar(
        select(Mission)
        .where(Mission.id == mission_id)
        .with_for_update(skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )


async def get_mission(session: AsyncSession, mission_id: uuid.UUID) -> Mission | None:
    return await session.get(Mission, mission_id, populate_existing=True)


async def stops_of(session: AsyncSession, mission_id: uuid.UUID) -> list[MissionStop]:
    return list(
        await session.scalars(
            select(MissionStop)
            .where(MissionStop.mission_id == mission_id)
            .order_by(MissionStop.seq)
        )
    )


async def parcels_by_stop(
    session: AsyncSession, stop_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[uuid.UUID]]:
    if not stop_ids:
        return {}
    rows = await session.execute(
        select(MissionStopParcel.stop_id, MissionStopParcel.parcel_id).where(
            MissionStopParcel.stop_id.in_(stop_ids)
        )
    )
    result: dict[uuid.UUID, list[uuid.UUID]] = {sid: [] for sid in stop_ids}
    for stop_id, parcel_id in rows:
        result[stop_id].append(parcel_id)
    return result


async def parcels_on_other_active_missions(
    session: AsyncSession, mission_id: uuid.UUID, parcel_ids: Sequence[uuid.UUID]
) -> set[uuid.UUID]:
    if not parcel_ids:
        return set()
    rows = await session.scalars(
        select(MissionStopParcel.parcel_id)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .join(Mission, Mission.id == MissionStop.mission_id)
        .where(
            MissionStopParcel.parcel_id.in_(parcel_ids),
            Mission.id != mission_id,
            Mission.state.in_(ACTIVE_MISSION_STATES),
        )
    )
    return set(rows)


async def active_mission_id(session: AsyncSession, robot_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(Mission.id).where(
            Mission.robot_id == robot_id, Mission.state.in_(ACTIVE_MISSION_STATES)
        )
    )


async def parcel_ids_of_mission(session: AsyncSession, mission_id: uuid.UUID) -> list[uuid.UUID]:
    rows = await session.scalars(
        select(MissionStopParcel.parcel_id)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .where(MissionStop.mission_id == mission_id)
        .order_by(MissionStop.seq)
    )
    return list(rows)


async def planned_older_than(
    session: AsyncSession,
    age: timedelta,
    loading_age: timedelta | None = None,
    *,
    loaded_before: datetime | None = None,
    mission_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """PLANNED missions older than `age` (database time, like `created_at`). With `loading_age`
    (B10: deliveries wait for the staff's "loaded"), a delivery not loaded yet gets
    `loading_age` from its creation instead, and a loaded one is due once `loaded_at` (app
    clock, like the confirmation that wrote it) is before `loaded_before`. `mission_id`: check
    that one mission only (again, under its row lock)."""
    now = func.now()
    if loading_age is None:
        due = Mission.created_at < now - age
    else:
        delivery = Mission.type == MissionType.delivery
        due = or_(
            and_(~delivery, Mission.created_at < now - age),
            and_(delivery, Mission.loaded_at.is_(None), Mission.created_at < now - loading_age),
            and_(
                delivery,
                Mission.loaded_at.is_not(None),
                Mission.loaded_at < (loaded_before if loaded_before is not None else now - age),
            ),
        )
    query = select(Mission.id).where(Mission.state == "PLANNED", due)
    if mission_id is not None:
        query = query.where(Mission.id == mission_id)
    return list(await session.scalars(query))


async def parcels_last_aborted_on(
    session: AsyncSession, robot_id: uuid.UUID, since: datetime
) -> list[uuid.UUID]:
    """Parcels whose most recent mission is an aborted mission of this robot (since `since`).
    A parcel later put on another robot's mission is that robot's business."""
    latest = (
        select(
            MissionStopParcel.parcel_id,
            Mission.robot_id,
            Mission.state,
            Mission.finished_at,
        )
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .join(Mission, Mission.id == MissionStop.mission_id)
        .order_by(MissionStopParcel.parcel_id, Mission.created_at.desc(), Mission.id.desc())
        .ext(distinct_on(MissionStopParcel.parcel_id))
        .subquery()
    )
    rows = await session.scalars(
        select(latest.c.parcel_id).where(
            latest.c.robot_id == robot_id,
            latest.c.state == "ABORTED",
            latest.c.finished_at >= since,
        )
    )
    return list(rows)


async def active_mission_progress(
    session: AsyncSession, mission_id: uuid.UUID | None = None
) -> list[tuple[uuid.UUID, datetime, datetime | None]]:
    """(mission id, last progress, stuck_alerted_at) of every mission sent to a robot. Progress =
    the latest of claimed, started, a stop reached or left."""
    progress = func.coalesce(
        func.greatest(  # ignores NULLs; a sent mission always has dispatch_claimed_at
            Mission.dispatch_claimed_at,
            Mission.started_at,
            func.max(MissionStop.arrived_at),
            func.max(MissionStop.left_at),
        ),
        Mission.created_at,
    )
    rows = await session.execute(
        select(Mission.id, progress, Mission.stuck_alerted_at)
        .outerjoin(MissionStop, MissionStop.mission_id == Mission.id)
        .where(
            Mission.state.in_(ACTIVE_MISSION_STATES),
            *([Mission.id == mission_id] if mission_id is not None else []),
        )
        .group_by(Mission.id)
    )
    return [(mid, at, alerted) for mid, at, alerted in rows]


async def parcels_whose_latest_mission_is(
    session: AsyncSession, mission_id: uuid.UUID
) -> list[uuid.UUID]:
    """The mission's parcels that were not put on a later mission since."""
    mine = (
        select(MissionStopParcel.parcel_id)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .where(MissionStop.mission_id == mission_id)
    )
    latest = (
        select(MissionStopParcel.parcel_id, Mission.id.label("mission_id"))
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .join(Mission, Mission.id == MissionStop.mission_id)
        .where(MissionStopParcel.parcel_id.in_(mine))
        .order_by(MissionStopParcel.parcel_id, Mission.created_at.desc(), Mission.id.desc())
        .ext(distinct_on(MissionStopParcel.parcel_id))
        .subquery()
    )
    rows = await session.scalars(
        select(latest.c.parcel_id).where(latest.c.mission_id == mission_id)
    )
    return list(rows)


async def open_mission_id(
    session: AsyncSession, robot_id: uuid.UUID, *, other_than: uuid.UUID | None = None
) -> uuid.UUID | None:
    query = select(Mission.id).where(
        Mission.robot_id == robot_id, Mission.state.in_(OPEN_MISSION_STATES)
    )
    if other_than is not None:
        query = query.where(Mission.id != other_than)
    return await session.scalar(query.limit(1))
