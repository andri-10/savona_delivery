"""Fleet event handlers (run by the worker)."""

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotGateway
from app.adapters.robots.factory import get_robot_gateway
from app.core.clock import clock
from app.core.config import get_settings
from app.core.events import HandlerContext, handles
from app.modules.fleet import access_codes, dispatch, service
from app.modules.fleet import repository as repo
from app.modules.fleet.events import (
    MissionAborted,
    MissionDispatchFailed,
    MissionFinished,
    MissionLoaded,
    MissionPlanned,
    MissionRejected,
    RobotLeftStop,
)
from app.modules.planning.validation import Limits

# Replaced in tests; the worker uses the gateway for ROBOT_MODE.
gateway_provider = get_robot_gateway


def _gateway() -> RobotGateway:
    return gateway_provider()


@handles(MissionPlanned, MissionLoaded, retry=False)
async def dispatch_planned_mission(
    session: AsyncSession, event: MissionPlanned | MissionLoaded, ctx: HandlerContext
) -> None:
    """retry=False: a failure here is never retried (it could resend `execute_mission`). The
    mission is claimed in its own committed transaction inside `dispatch_mission`, so even a
    redelivered event cannot send it twice."""
    settings = get_settings()
    await dispatch.dispatch_mission(
        ctx.sessions,
        _gateway(),
        event.mission_id,
        Limits.from_settings(settings),
        require_loaded=settings.loading_confirmation_required,
    )


@handles(MissionAborted, MissionDispatchFailed)
async def hold_robot_after_a_bad_ending(
    session: AsyncSession, event: MissionAborted | MissionDispatchFailed, ctx: HandlerContext
) -> None:
    """A mission that may have reached the robot ended badly (stopped, error, offline, lost or
    refused dispatch): someone must look at the robot before planning uses it again. Missions
    that never left (validation, never claimed) do not hold the robot."""
    mission = await repo.get_mission(session, event.mission_id)
    if mission is None or mission.dispatch_claimed_at is None:
        return
    if isinstance(event, MissionAborted) and event.reason == "resolved_by_admin":
        return  # already held by the admin's action (keeps its reason)
    reason = event.reason if isinstance(event, MissionAborted) else "dispatch_failed"
    await service.hold_robot(session, event.robot_id, reason)


_MissionEnd = (
    RobotLeftStop | MissionFinished | MissionAborted | MissionRejected | MissionDispatchFailed
)


@handles(RobotLeftStop, MissionFinished, MissionAborted, MissionRejected, MissionDispatchFailed)
async def retire_access_codes(
    session: AsyncSession,
    event: _MissionEnd,
    ctx: HandlerContext,
) -> None:
    """The TR4 code expires when its stop ends (D13): the ciphertext is wiped. The customer
    endpoint checks the stop and mission itself as well, so this only shortens how long the
    code is stored. An uncertain dispatch keeps it: the robot may be on its way with it."""
    if isinstance(event, MissionDispatchFailed) and event.uncertain:
        return
    seq = event.stop_seq if isinstance(event, RobotLeftStop) else None
    await access_codes.retire(session, event.mission_id, clock.now(), stop_seq=seq)
