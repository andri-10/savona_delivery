"""Parcels follow their mission (outline §5, D18). Run by the worker, at least once: every
handler checks a parcel's current state before moving it, so a redelivery changes nothing.

    MissionDispatched                 ASSIGNED → OUT_FOR_DELIVERY
    RobotLeftStop (CONFIRMED)         OUT_FOR_DELIVERY → DELIVERED
    RobotLeftStop (TIMED_OUT)         stays on the robot until the mission ends
    MissionFinished (robot is back)   OUT_FOR_DELIVERY → FAILED → AT_DEPOT
    MissionAborted                    OUT_FOR_DELIVERY → FAILED, held: the parcel is still on the
                                      robot, wherever it stopped; ASSIGNED → AT_DEPOT
    ParcelsBackAtDepot                FAILED → AT_DEPOT (the robot is idle at its return point)
    MissionRejected / failed dispatch ASSIGNED → AT_DEPOT

No parcel stays OUT_FOR_DELIVERY or ASSIGNED once its mission is over, and none becomes
plannable (AT_DEPOT) while it may still be on a robot. A robot that never comes back leaves its
parcels FAILED with an admin alert, until an admin confirms they are back
(`POST /admin/missions/{id}/parcels-back`) or closes them. Back at the depot after
PARCEL_RETRY_LIMIT attempts, a parcel is held there for an admin (D18, `service.return_to_depot`).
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
    ParcelsBackAtDepot,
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
    "resolved_by_admin": "The delivery was closed by the campus staff",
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


async def _end_of_mission(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID], note: str, *, robot_is_back: bool
) -> None:
    for parcel in await repo.many(session, parcel_ids):
        if parcel.state is ParcelState.OUT_FOR_DELIVERY:
            service.fail(session, parcel, note)
        if parcel.state is ParcelState.FAILED and robot_is_back:
            service.return_to_depot(session, parcel)
        elif parcel.state is ParcelState.ASSIGNED:
            service.unassign(session, parcel)  # never left the depot


@handles(MissionFinished)
async def parcels_not_collected(
    session: AsyncSession, event: MissionFinished, ctx: HandlerContext
) -> None:
    await _end_of_mission(session, event.parcel_ids, NOT_COLLECTED, robot_is_back=True)


@handles(MissionAborted)
async def parcels_of_aborted_mission(
    session: AsyncSession, event: MissionAborted, ctx: HandlerContext
) -> None:
    note = ABORTED_NOTES.get(event.reason, DEFAULT_ABORT_NOTE)
    if event.reason == "resolved_by_admin":
        await _resolved_by_admin(session, event.parcel_ids, note, event.parcels_at_depot)
        return
    await _end_of_mission(session, event.parcel_ids, note, robot_is_back=False)


async def _resolved_by_admin(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID], note: str, at_depot: bool
) -> None:
    """The staff closed a mission the robot never answered about, and said where its parcels
    are: at the depot → planned again (a started attempt still counts as failed); with the
    robot → FAILED until it is back (even if the dispatch was never confirmed)."""
    if at_depot:
        await _end_of_mission(session, parcel_ids, note, robot_is_back=True)
        return
    for parcel in await repo.many(session, parcel_ids):
        if parcel.state is ParcelState.OUT_FOR_DELIVERY:
            service.fail(session, parcel, note)
        elif parcel.state is ParcelState.ASSIGNED:
            service.fail_unconfirmed(session, parcel, note)


@handles(MissionRejected)
async def parcels_of_rejected_mission(
    session: AsyncSession, event: MissionRejected, ctx: HandlerContext
) -> None:
    await _end_of_mission(session, event.parcel_ids, DEFAULT_ABORT_NOTE, robot_is_back=False)


@handles(ParcelsBackAtDepot)
async def parcels_back_with_their_robot(
    session: AsyncSession, event: ParcelsBackAtDepot, ctx: HandlerContext
) -> None:
    for parcel in await repo.many(session, event.parcel_ids):
        if parcel.state is ParcelState.FAILED:
            service.return_to_depot(session, parcel)


@handles(MissionDispatchFailed)
async def parcels_of_failed_dispatch(
    session: AsyncSession, event: MissionDispatchFailed, ctx: HandlerContext
) -> None:
    if event.uncertain:
        return  # the robot may have them: telemetry resolves the mission first
    await _end_of_mission(session, event.parcel_ids, DEFAULT_ABORT_NOTE, robot_is_back=False)
