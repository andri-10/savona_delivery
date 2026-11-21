"""Admin actions on a robot. `stop` and `say` call the robot exactly once, synchronously, with
no database transaction open during the call, and are never retried automatically. `charge`
never calls the robot here: it plans a parking mission that `fleet/dispatch.py` validates and
sends (the only path to `execute_mission` / `go_charge`).

Mission recovery (`resolve_mission`, `parcels_back`) only changes our records: it never sends
anything to a robot and never resends a mission."""

import logging
import math
import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotError, RobotGateway
from app.core import outbox
from app.core.clock import clock
from app.core.config import get_settings
from app.core.errors import AppError
from app.modules.fleet import repository as repo
from app.modules.fleet import service
from app.modules.fleet.events import (
    MissionAborted,
    ParcelsBackAtDepot,
    RobotDestinationsChanged,
)
from app.modules.fleet.models import Mission, Robot
from app.modules.fleet.schemas import (
    AbortReason,
    MissionState,
    MissionType,
    ParcelsBackOut,
    RobotActionOut,
    RobotState,
    RobotStopOut,
    RobotUpdateIn,
)
from app.modules.fleet.views import robot_not_found
from app.modules.parcels import service as parcels_service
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


LOADED_NOT_SENT = "loaded, not sent"  # hold reason set by telemetry.release_stale_planned


def _refuse(code: str, message: str) -> AppError:
    return AppError(code, message, 409)


async def charge_robot(
    session: AsyncSession, robot_id: uuid.UUID, admin_id: uuid.UUID
) -> RobotActionOut:
    """Plan a parking mission to the robot's charger. The dispatcher validates it against the
    robot's live status and sends it once through `RobotGateway.go_charge`."""
    robot = await _idle_robot_for_parking(session, robot_id, allow_held=False)
    if robot.charging_destination_id is None:
        raise _refuse("no_charging_destination", "The robot has no charging destination")
    mission = await service.plan_mission(
        session,
        robot,
        MissionType.parking,
        [service.PlannedStop(robot.charging_destination_id, None, [])],
    )
    logger.info("Admin %s sent robot %s to charge (mission %s)", admin_id, robot.name, mission.id)
    return RobotActionOut(robot_id=robot_id, action="charge", accepted_at=clock.now())


async def send_home(
    session: AsyncSession, robot_id: uuid.UUID, admin_id: uuid.UUID
) -> RobotActionOut:
    """Plan a parking mission to the robot's return point (e.g. after charging, or after an
    admin stop left it on campus). The dispatcher validates it (battery included) and sends it
    once with `execute_mission`; nothing is sent from here. Allowed for a held robot (the usual
    case after a stop); it stays on hold at home, so planning still needs the admin's release."""
    robot = await _idle_robot_for_parking(session, robot_id, allow_held=True)
    if robot.on_hold and (robot.hold_reason or "").startswith(LOADED_NOT_SENT):
        raise _refuse(
            "robot_loaded",
            "The robot may still carry parcels of a trip that was never sent: unload it and "
            "release it first",
        )
    if robot.return_destination_id is None:
        raise _refuse("no_return_destination", "The robot has no return destination")
    home = await repo.get_destination(session, robot.return_destination_id)
    if (
        home is not None
        and robot.x is not None
        and robot.y is not None
        and math.hypot(robot.x - home.x, robot.y - home.y)
        <= get_settings().telemetry_return_radius_m
    ):
        raise _refuse("robot_at_home", "The robot is already at its return point")
    mission = await service.plan_mission(
        session,
        robot,
        MissionType.parking,
        [service.PlannedStop(robot.return_destination_id, None, [])],
    )
    logger.info("Admin %s sent robot %s home (mission %s)", admin_id, robot.name, mission.id)
    return RobotActionOut(robot_id=robot_id, action="home", accepted_at=clock.now())


async def _idle_robot_for_parking(
    session: AsyncSession, robot_id: uuid.UUID, *, allow_held: bool
) -> Robot:
    """The checks charge and send-home share, under the robot's row lock (the "one open
    mission per robot" index makes a double click a 409 too). Only send-home accepts a held
    robot."""
    if not Limits.from_settings(get_settings()).charge_via_parking:
        # TODO(B3): unknown whether a parking mission docks/undocks a real robot.
        raise _refuse("not_supported", "Parking missions on real robots need blocker B3 answered")
    robot = await repo.lock_robot(session, robot_id)
    if robot is None:
        raise robot_not_found()
    if robot.on_hold and not allow_held:
        raise _refuse("robot_on_hold", "The robot is on hold until an admin releases it")
    if robot.state is RobotState.OFFLINE:
        raise _refuse("robot_offline", "The robot is offline")
    if robot.state is RobotState.ERROR:
        raise _refuse("robot_unhealthy", "The robot reports a health problem")
    if robot.state is not RobotState.IDLE or await repo.open_mission_id(session, robot.id):
        raise _refuse("robot_busy", "The robot has a mission or is charging")
    return robot


# ---------- robot settings (records only) ----------


async def update_destinations(
    session: AsyncSession, robot_id: uuid.UUID, body: RobotUpdateIn, admin_id: uuid.UUID
) -> None:
    """Point the robot at another return point and/or charger (e.g. the real map's after the
    destination sync). Never while a mission is open or the robot drives: a mission's last
    destination and the "back home" check use them. Takes effect on the next telemetry poll
    and mission (RobotRef and validation read them from the database every time)."""
    robot = await repo.lock_robot(session, robot_id)
    if robot is None:
        raise robot_not_found()
    if (
        await repo.open_mission_id(session, robot.id)
        or robot.state in ROBOT_DRIVING
        or robot.state is RobotState.CHARGING  # docked at the current charger
    ):
        raise _refuse("robot_busy", "The robot has an open mission, is driving or charging")
    fields = body.model_fields_set
    new_return = body.return_destination_id if "return_destination_id" in fields else None
    new_charger = body.charging_destination_id
    for destination_id in (new_return, new_charger):
        if destination_id is not None:
            await _usable_destination(session, destination_id)
    after_return = new_return if new_return is not None else robot.return_destination_id
    after_charger = (
        new_charger if "charging_destination_id" in fields else robot.charging_destination_id
    )
    if after_charger is not None and after_charger == after_return:
        raise AppError(
            "same_destination",
            "The return point and the charger must be different destinations",
            422,
        )
    before = (robot.return_destination_id, robot.charging_destination_id)
    if new_return is not None:
        robot.return_destination_id = new_return
    if "charging_destination_id" in fields:
        robot.charging_destination_id = new_charger
    if (robot.return_destination_id, robot.charging_destination_id) == before:
        return
    outbox.add(
        session,
        RobotDestinationsChanged(
            robot_id=robot.id,
            admin_id=admin_id,
            return_destination_id=robot.return_destination_id,
            charging_destination_id=robot.charging_destination_id,
            previous_return_destination_id=before[0],
            previous_charging_destination_id=before[1],
        ),
    )
    logger.warning(
        "Admin %s changed robot %s destinations: return %s -> %s, charger %s -> %s",
        admin_id,
        robot.name,
        before[0],
        robot.return_destination_id,
        before[1],
        robot.charging_destination_id,
    )


async def _usable_destination(session: AsyncSession, destination_id: uuid.UUID) -> None:
    destination = await repo.get_destination(session, destination_id)
    if destination is None:
        raise AppError(
            "unknown_destination",
            "This robot destination does not exist",
            422,
            {"destination_id": str(destination_id)},
        )
    if destination.stale:
        raise AppError(
            "destination_stale",
            "This robot destination is no longer on the Tactile cloud map",
            422,
            {"destination_id": str(destination_id)},
        )


# ---------- mission recovery (records only) ----------

RUNNING_MISSION_STATES = (
    MissionState.DISPATCHING,
    MissionState.DISPATCHED,
    MissionState.IN_PROGRESS,
)
ROBOT_DRIVING = (RobotState.DELIVERING, RobotState.RETURNING, RobotState.GOING_TO_CHARGE)


def _may_still_drive(robot: Robot) -> bool:
    """Telemetry shows the robot on a mission, or it reports a health problem and is still
    answering (ERROR comes before the mission in telemetry: a robot whose cloud link flaps is
    ERROR while it keeps driving). Telemetry settles those itself (give-up after
    TELEMETRY_MISSION_GIVE_UP_SECONDS once it no longer drives our route), or an admin stops it."""
    if robot.state in ROBOT_DRIVING:
        return True
    if robot.state is not RobotState.ERROR or robot.last_seen_at is None:
        return False
    recent = timedelta(seconds=get_settings().telemetry_offline_after_seconds)
    return clock.now() - robot.last_seen_at <= recent


def _still_driving() -> AppError:
    return AppError(
        "robot_reports_mission",
        "The robot is still answering and may be driving: stop it "
        "(POST /admin/robots/{id}/stop) or let telemetry settle the mission",
        409,
    )


def _mission_not_found() -> AppError:
    return AppError("not_found", "Mission not found", 404)


async def resolve_mission(
    session: AsyncSession, mission_id: uuid.UUID, admin_id: uuid.UUID, *, parcels_at_depot: bool
) -> Mission:
    """Close a mission stuck in DISPATCHING / DISPATCHED / IN_PROGRESS that the robot gives no
    answer about. Records only: ABORTED (`resolved_by_admin`), parcels where the admin says
    they are, robot on hold until released. Refused while a dispatch may still be in flight or
    while telemetry shows the robot driving (then stop it instead)."""
    mission = await repo.lock_mission(session, mission_id)
    if mission is None:
        raise _mission_not_found()
    if mission.state not in RUNNING_MISSION_STATES:
        raise AppError(
            "mission_not_running",
            "Only a mission that left PLANNED and has not ended can be resolved",
            409,
            {"state": mission.state.value},
        )
    settings = get_settings()
    if mission.state is MissionState.DISPATCHING and (
        mission.dispatch_claimed_at is None
        or clock.now() - mission.dispatch_claimed_at
        < timedelta(seconds=settings.telemetry_dispatch_resolve_seconds)
    ):
        raise AppError(
            "dispatch_in_progress",
            "The mission is being sent; telemetry settles it shortly. Try again later",
            409,
        )
    robot = await repo.lock_robot(session, mission.robot_id)
    assert robot is not None  # FK
    if _may_still_drive(robot):
        raise _still_driving()
    service.set_mission_state(mission, MissionState.ABORTED)
    mission.aborted_reason = AbortReason.resolved_by_admin
    mission.finished_at = clock.now()
    outbox.add(
        session,
        MissionAborted(
            robot_id=robot.id,
            mission_id=mission.id,
            reason=AbortReason.resolved_by_admin.value,
            parcel_ids=await repo.parcel_ids_of_mission(session, mission.id),
            parcels_at_depot=parcels_at_depot,
        ),
    )
    # Someone must check the robot before planning uses it again.
    await service.hold_robot(session, robot.id, "mission resolved", by_admin=True)
    logger.warning(
        "Admin %s resolved mission %s (%s, parcels %s)",
        admin_id,
        mission.id,
        robot.name,
        "at the depot" if parcels_at_depot else "with the robot",
    )
    return mission


async def parcels_back(
    session: AsyncSession, mission_id: uuid.UUID, admin_id: uuid.UUID
) -> ParcelsBackOut:
    """The staff confirm the FAILED parcels of an aborted mission are at the depot (the robot
    never reported back at its return point, which would have done this). Records only."""
    mission = await repo.get_mission(session, mission_id)
    if mission is None:
        raise _mission_not_found()
    if mission.state is not MissionState.ABORTED:
        raise AppError(
            "mission_not_aborted",
            "Only the parcels of an aborted mission are held for their robot",
            409,
            {"state": mission.state.value},
        )
    robot = await repo.get_robot(session, mission.robot_id)
    if robot is not None and _may_still_drive(robot):
        raise _still_driving()  # e.g. on its way home with the load: it brings them itself
    candidates = await repo.parcels_whose_latest_mission_is(session, mission.id)
    if await parcels_service.on_board_among(session, candidates):
        # The mission just ended: its parcels become FAILED in a moment (worker).
        raise AppError(
            "parcels_not_settled", "The mission's parcels are still being updated; retry", 409
        )
    moved = await parcels_service.back_at_depot(session, candidates)
    if moved:
        outbox.add(session, ParcelsBackAtDepot(robot_id=mission.robot_id, parcel_ids=moved))
    logger.info("Admin %s: %d parcel(s) of mission %s back", admin_id, len(moved), mission.id)
    return ParcelsBackOut(mission_id=mission.id, parcel_ids=moved)
