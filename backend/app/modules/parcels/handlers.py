"""Parcels follow their mission (outline §5, D18). Run by the worker, at least once: every
handler checks a parcel's current state before moving it, so a redelivery changes nothing.

    MissionDispatched                ASSIGNED → OUT_FOR_DELIVERY
    RobotLeftStop (CONFIRMED)        OUT_FOR_DELIVERY → DELIVERED
    RobotLeftStop (TIMED_OUT)        stays on the robot until the mission ends
    MissionFinished / MissionAborted OUT_FOR_DELIVERY → FAILED → AT_DEPOT; ASSIGNED → AT_DEPOT
    MissionRejected / failed dispatch ASSIGNED → AT_DEPOT

No parcel stays OUT_FOR_DELIVERY or ASSIGNED once its mission is over. The retry limit after
failed deliveries is enforced by planning (D18, P6).
"""

import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import HandlerContext, handles
from app.modules.fleet.events import (
    MissionAborted,
    MissionDispatched,
    MissionDispatchFailed,
    MissionFinished,
    MissionRejected,
    RobotLeftStop,
)
from app.modules.parcels import repository as repo
from app.modules.parcels import service
from app.modules.parcels.schemas import ParcelState

# Timeline notes are shown to the customer: fixed, plain texts.
NOT_COLLECTED = "Not collected at the stop; it came back with the robot"
ABORTED_NOTES = {
    "stopped_by_admin": "The delivery was stopped by the campus staff",
    "stopped_on_robot": "The delivery was stopped on the robot",
    "robot_error": "The robot had a technical problem",
    "robot_offline": "The robot lost its connection",
}
DEFAULT_ABORT_NOTE = "The delivery could not be completed"


@handles(MissionDispatched)
async def parcels_out_for_delivery(
    session: AsyncSession, event: MissionDispatched, ctx: HandlerContext
) -> None:
    for parcel in await repo.many(session, event.parcel_ids):
        if parcel.state is ParcelState.ASSIGNED:
            service.start_delivery(session, parcel)


@handles(RobotLeftStop)
async def parcels_collected(
    session: AsyncSession, event: RobotLeftStop, ctx: HandlerContext
) -> None:
    if event.outcome != "CONFIRMED":
        return  # TIMED_OUT: still on board; failed when the mission ends
    for parcel in await repo.many(session, event.parcel_ids):
        if parcel.state is ParcelState.OUT_FOR_DELIVERY:
            service.deliver(session, parcel)


async def _back_to_depot(session: AsyncSession, parcel_ids: Sequence[uuid.UUID], note: str) -> None:
    for parcel in await repo.many(session, parcel_ids):
        if parcel.state is ParcelState.OUT_FOR_DELIVERY:
            service.fail(session, parcel, note)
        if parcel.state is ParcelState.FAILED:
            service.return_to_depot(session, parcel)
        elif parcel.state is ParcelState.ASSIGNED:
            service.unassign(session, parcel)


@handles(MissionFinished)
async def parcels_not_collected(
    session: AsyncSession, event: MissionFinished, ctx: HandlerContext
) -> None:
    await _back_to_depot(session, event.parcel_ids, NOT_COLLECTED)


@handles(MissionAborted)
async def parcels_of_aborted_mission(
    session: AsyncSession, event: MissionAborted, ctx: HandlerContext
) -> None:
    await _back_to_depot(
        session, event.parcel_ids, ABORTED_NOTES.get(event.reason, DEFAULT_ABORT_NOTE)
    )


@handles(MissionRejected)
async def parcels_of_rejected_mission(
    session: AsyncSession, event: MissionRejected, ctx: HandlerContext
) -> None:
    await _back_to_depot(session, event.parcel_ids, DEFAULT_ABORT_NOTE)


@handles(MissionDispatchFailed)
async def parcels_of_failed_dispatch(
    session: AsyncSession, event: MissionDispatchFailed, ctx: HandlerContext
) -> None:
    if event.uncertain:
        return  # the robot may have them: telemetry resolves the mission first
    await _back_to_depot(session, event.parcel_ids, DEFAULT_ABORT_NOTE)
