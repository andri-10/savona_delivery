"""Fleet event handlers (run by the worker)."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotGateway
from app.adapters.robots.factory import get_robot_gateway
from app.core.config import get_settings
from app.core.events import HandlerContext, handles
from app.modules.fleet import dispatch
from app.modules.fleet.events import MissionPlanned
from app.modules.planning.validation import Limits

# Replaced in tests; the worker uses the gateway for ROBOT_MODE.
gateway_provider = get_robot_gateway


def _gateway() -> RobotGateway:
    return gateway_provider()


@handles(MissionPlanned, retry=False)
async def dispatch_planned_mission(
    session: AsyncSession, event: MissionPlanned, ctx: HandlerContext
) -> None:
    """retry=False: a failure here is never retried (it could resend `execute_mission`). The
    mission is claimed in its own committed transaction inside `dispatch_mission`, so even a
    redelivered event cannot send it twice."""
    await dispatch.dispatch_mission(
        ctx.sessions, _gateway(), event.mission_id, Limits.from_settings(get_settings())
    )
