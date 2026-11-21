"""Planning triggers (paper: event-triggered). Each handler only records a reason to plan; the
orchestrator coalesces whatever is pending into one run."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.events import HandlerContext, handles
from app.modules.customers.events import TimeWindowUpdated
from app.modules.energy.events import EnergySettingsChanged
from app.modules.fleet.events import (
    BatteryLow,
    ChargingCompleted,
    MissionAborted,
    MissionFinished,
    ParcelsBackAtDepot,
    RobotArrivedAtStop,
    RobotHoldChanged,
    RobotStateChanged,
)
from app.modules.logistics.events import ParcelsArrived
from app.modules.parcels.events import ParcelHoldChanged
from app.modules.planning import service
from app.modules.planning.schemas import PlanningTrigger

TRIGGERS = (
    ParcelsArrived,
    RobotArrivedAtStop,
    MissionFinished,
    MissionAborted,
    BatteryLow,
    ChargingCompleted,
    TimeWindowUpdated,
    ParcelsBackAtDepot,
    EnergySettingsChanged,
)


@handles(*TRIGGERS)
async def plan_after_event(session: AsyncSession, event: Any, ctx: HandlerContext) -> None:
    await service.add_trigger(session, PlanningTrigger(type(event).__name__))


@handles(RobotStateChanged)
async def plan_when_a_robot_becomes_idle(
    session: AsyncSession, event: RobotStateChanged, ctx: HandlerContext
) -> None:
    if event.to_state == "IDLE":
        await service.add_trigger(session, PlanningTrigger.RobotIdle)


@handles(ParcelHoldChanged)
async def plan_when_a_parcel_is_released(
    session: AsyncSession, event: ParcelHoldChanged, ctx: HandlerContext
) -> None:
    if not event.on_hold:
        await service.add_trigger(session, PlanningTrigger.ParcelReleased)


@handles(RobotHoldChanged)
async def plan_when_a_robot_is_released(
    session: AsyncSession, event: RobotHoldChanged, ctx: HandlerContext
) -> None:
    """A released robot is available again (it is offered only if IDLE, settled and at its
    depot, as always)."""
    if not event.on_hold:
        await service.add_trigger(session, PlanningTrigger.RobotIdle)
