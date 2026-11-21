"""Admin actions on a robot. `stop` and `say` call the robot exactly once, synchronously, with
no database transaction open during the call, and are never retried automatically. `charge`
never calls the robot here: it plans a parking mission that `fleet/dispatch.py` validates and
sends (the only path to `execute_mission` / `go_charge`)."""

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotError, RobotGateway
from app.core.clock import clock
from app.core.config import get_settings
from app.core.errors import AppError
from app.modules.fleet import repository as repo
from app.modules.fleet import service
from app.modules.fleet.schemas import (
    MissionState,
    MissionType,
    RobotActionOut,
    RobotState,
    RobotStopOut,
)
from app.modules.fleet.views import robot_not_found
from app.modules.planning.validation import Limits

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


def _cannot_charge(code: str, message: str) -> AppError:
    return AppError(code, message, 409)


async def charge_robot(
    session: AsyncSession, robot_id: uuid.UUID, admin_id: uuid.UUID
) -> RobotActionOut:
    """Plan a parking mission to the robot's charger under the robot's row lock (the "one open
    mission per robot" index makes a double click a 409). The dispatcher validates it against
    the robot's live status and sends it once through `RobotGateway.go_charge`."""
    if not Limits.from_settings(get_settings()).charge_via_parking:
        # TODO(B3): unknown whether a parking mission to the charger docks a real robot.
        raise _cannot_charge(
            "not_supported", "Sending a real robot to charge needs blocker B3 answered"
        )
    robot = await repo.lock_robot(session, robot_id)
    if robot is None:
        raise robot_not_found()
    if robot.charging_destination_id is None:
        raise _cannot_charge("no_charging_destination", "The robot has no charging destination")
    if robot.on_hold:
        raise _cannot_charge("robot_on_hold", "The robot is on hold until an admin releases it")
    if robot.state is RobotState.OFFLINE:
        raise _cannot_charge("robot_offline", "The robot is offline")
    if robot.state is RobotState.ERROR:
        raise _cannot_charge("robot_unhealthy", "The robot reports a health problem")
    if robot.state is not RobotState.IDLE or await repo.open_mission_id(session, robot.id):
        raise _cannot_charge("robot_busy", "The robot has a mission or is charging")
    mission = await service.plan_mission(
        session,
        robot,
        MissionType.parking,
        [service.PlannedStop(robot.charging_destination_id, None, [])],
    )
    logger.info("Admin %s sent robot %s to charge (mission %s)", admin_id, robot.name, mission.id)
    return RobotActionOut(robot_id=robot_id, action="charge", accepted_at=clock.now())
