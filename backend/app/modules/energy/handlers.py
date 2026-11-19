"""Charging sessions from robot state changes (CHARGING in → open, out → closed)."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import clock
from app.core.events import HandlerContext, handles
from app.modules.energy import service
from app.modules.fleet.events import RobotStateChanged

CHARGING = "CHARGING"


@handles(RobotStateChanged)
async def record_charging_session(
    session: AsyncSession, event: RobotStateChanged, ctx: HandlerContext
) -> None:
    at = event.at or clock.now()
    if event.to_state == CHARGING:
        await service.charging_started(session, event.robot_id, at, event.battery_pct)
    elif event.from_state == CHARGING:
        await service.charging_ended(session, event.robot_id, at, event.battery_pct)
