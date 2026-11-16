"""Admin actions on a robot. Each one calls the robot exactly once, synchronously, with no
database transaction open during the call, and is never retried automatically."""

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotError, RobotGateway
from app.core.clock import clock
from app.core.errors import AppError
from app.modules.fleet import repository as repo
from app.modules.fleet import service
from app.modules.fleet.schemas import MissionState, RobotActionOut, RobotStopOut
from app.modules.fleet.views import robot_not_found

logger = logging.getLogger("app.fleet.actions")


def _no_answer() -> AppError:
    return AppError("robot_unreachable", "The robot did not acknowledge the command", 502)


async def stop_robot(
    session: AsyncSession, gateway: RobotGateway, robot_id: uuid.UUID, admin_id: uuid.UUID
) -> RobotStopOut:
    """Always forwarded, whatever our records say (they can lag behind the robot). The mission
    is marked ABORTED by telemetry when the robot reports it (`stopped_by_admin`)."""
    robot = await repo.get_robot(session, robot_id)
    if robot is None:
        raise robot_not_found()
    ref = await service.robot_ref(session, robot)
    mission_id = await repo.active_mission_id(session, robot_id)
    await session.commit()  # nothing held open while waiting for the robot
    try:
        await gateway.stop_mission(ref)
    except RobotError as exc:
        logger.warning("Stop for %s not acknowledged (%s)", robot.name, type(exc).__name__)
        raise _no_answer() from exc
    acknowledged = clock.now()
    if mission_id is not None:
        mission = await repo.lock_mission(session, mission_id)
        if mission is not None and mission.state in (
            MissionState.DISPATCHING,
            MissionState.DISPATCHED,
            MissionState.IN_PROGRESS,
        ):
            mission.stop_requested_at = acknowledged
    logger.info("Admin %s stopped robot %s (mission %s)", admin_id, robot.name, mission_id)
    return RobotStopOut(
        robot_id=robot_id,
        acknowledged_at=acknowledged,
        had_active_mission=mission_id is not None,
    )


async def say(
    session: AsyncSession,
    gateway: RobotGateway,
    robot_id: uuid.UUID,
    message: str,
    admin_id: uuid.UUID,
) -> RobotActionOut:
    robot = await repo.get_robot(session, robot_id)
    if robot is None:
        raise robot_not_found()
    ref = await service.robot_ref(session, robot)
    await session.commit()
    try:
        await gateway.say(ref, message)
    except RobotError as exc:
        logger.warning("Say on %s failed (%s)", robot.name, type(exc).__name__)
        raise _no_answer() from exc
    logger.info("Admin %s made robot %s speak", admin_id, robot.name)  # not the text
    return RobotActionOut(robot_id=robot_id, action="say", accepted_at=clock.now())
