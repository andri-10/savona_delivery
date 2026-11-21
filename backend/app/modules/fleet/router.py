import logging
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, status

from app.adapters.robots.factory import RobotGatewayDep
from app.core.api import reqs
from app.core.clock import clock
from app.core.db import SessionDep
from app.core.errors import error_responses, not_implemented
from app.core.pagination import Page, PageDep
from app.modules.customers import service as customers_service
from app.modules.fleet import actions, destination_sync, service, views
from app.modules.fleet.schemas import (
    DestinationKind,
    DestinationOut,
    DestinationSyncOut,
    MapConfigOut,
    MissionDetailOut,
    MissionOut,
    MissionResolveIn,
    MissionState,
    ParcelsBackOut,
    RobotActionOut,
    RobotDetailOut,
    RobotHoldIn,
    RobotOut,
    RobotStopOut,
    RobotUpdateIn,
    SayIn,
    TelemetryOut,
)
from app.modules.identity.deps import ALL_ROLES, CurrentUser, require_role, role_router
from app.modules.identity.schemas import Role

robots_router = role_router(Role.admin, prefix="/admin/robots", tag="admin")
AdminDep = Annotated[CurrentUser, Depends(require_role(Role.admin))]
logger = logging.getLogger("app.fleet")
missions_router = role_router(Role.admin, prefix="/admin/missions", tag="admin")
destinations_router = role_router(Role.admin, prefix="/admin/destinations", tag="admin")
config_router = role_router(*ALL_ROLES, prefix="/config", tag="config")


@robots_router.get(
    "",
    response_model=Page[RobotOut],
    summary="Fleet: status, battery, speed, position, mission",
    openapi_extra=reqs("AD-4"),
)
async def list_robots(page: PageDep, session: SessionDep) -> Page[RobotOut]:
    return await views.page_robots(session, page)


@robots_router.get(
    "/{robot_id}",
    response_model=RobotDetailOut,
    responses=error_responses(404),
    summary="Robot detail: health flags, current mission and route",
    openapi_extra=reqs("AD-3", "AD-4"),
)
async def get_robot(robot_id: UUID, session: SessionDep) -> RobotDetailOut:
    return await views.robot_detail(session, robot_id)


@robots_router.patch(
    "/{robot_id}",
    response_model=RobotDetailOut,
    responses=error_responses(404, 409),
    summary="Set the robot's return point and/or charger (no robot command)",
    description="Only these two settings; each must be an existing destination that is not "
    "stale (e.g. from the real map after `POST /admin/destinations/sync`), and not the same "
    "one for both (422 `same_destination`). 409 `robot_busy` while the robot has an open "
    "mission, drives or is charging. Used from the next mission and telemetry poll on; "
    "recorded as a `RobotDestinationsChanged` event (who, before, after).",
    openapi_extra=reqs("AD-4", added="Real robots: return point and charger from the real map"),
)
async def update_robot(
    robot_id: UUID, body: RobotUpdateIn, session: SessionDep, admin: AdminDep
) -> RobotDetailOut:
    await actions.update_destinations(session, robot_id, body, admin.id)
    return await views.robot_detail(session, robot_id)


@robots_router.get(
    "/{robot_id}/telemetry",
    response_model=TelemetryOut,
    responses=error_responses(404),
    summary="Telemetry history for charts (default: last hour)",
    openapi_extra=reqs("AD-3", "AD-4"),
)
async def get_robot_telemetry(
    robot_id: UUID,
    session: SessionDep,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
) -> TelemetryOut:
    return await views.telemetry(session, robot_id, from_, to)


@robots_router.post(
    "/{robot_id}/stop",
    response_model=RobotStopOut,
    responses=error_responses(404, 502),
    summary="Stop the robot now (robot `stop_mission`), synchronously",
    description="Always forwarded to the robot, whatever our records say (they can lag behind "
    "a mission started on the robot or a restart); harmless on an idle robot. 200 only after "
    "the robot acknowledged; 502 if it did not answer. Never retried automatically.",
    openapi_extra=reqs("AD-4"),
)
async def stop_robot(
    robot_id: UUID, session: SessionDep, gateway: RobotGatewayDep, admin: AdminDep
) -> RobotStopOut:
    return await actions.stop_robot(session, gateway, robot_id, admin.id)


@robots_router.post(
    "/{robot_id}/charge",
    response_model=RobotActionOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(404, 409, 502),
    summary="Send an idle robot to its charging base (moves the robot)",
    description="Plans a `parking` mission to the robot's charging destination (blocker B3) "
    "under a per-robot lock; one open mission per robot, so a double click is a 409. The "
    "worker's dispatcher validates it against the robot's live status like every mission "
    "(planning/validation.py, parking branch: online, healthy, own charger, `loop_mission` "
    "false) and sends it once through `RobotGateway.go_charge`; a refusal there aborts the "
    "mission (`validation_failed`). Never retried automatically. 409 `robot_busy` / "
    "`robot_offline` / `robot_unhealthy` / `robot_on_hold` / `no_charging_destination`; 409 "
    "`not_supported` on real robots until B3 is resolved (`TACTILE_CHARGE_VIA_PARKING`). "
    "Once charged (battery_state on rosbridge, else the battery heuristic) at e_max(L) or more, "
    "planning sends the robot back to its return point.",
    openapi_extra=reqs("AD-3", "AD-4"),
)
async def charge_robot(robot_id: UUID, session: SessionDep, admin: AdminDep) -> RobotActionOut:
    return await actions.charge_robot(session, robot_id, admin.id)


@robots_router.post(
    "/{robot_id}/home",
    response_model=RobotActionOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(404, 409),
    summary="Send an idle robot back to its return point (moves the robot)",
    description="Plans a `parking` mission to the robot's return point (depot), e.g. after "
    "charging (once it reports IDLE at its charger) or after a stop left it on campus. Unlike "
    "Charge it accepts a robot **on hold** (the usual case after a stop): the robot stays on "
    "hold when it arrives, so planning still waits for the admin's release. One open mission "
    "per robot, validated by the dispatcher against the robot's live status (battery for the "
    "trip included) and sent once with `execute_mission`; never retried. 409 `robot_busy` / "
    "`robot_offline` / `robot_unhealthy` / `no_return_destination` / `robot_at_home` / "
    "`robot_loaded` (held because a loaded trip was never sent: unload and release first); 409 "
    "`not_supported` on real robots until B3 is resolved (`TACTILE_CHARGE_VIA_PARKING`).",
    openapi_extra=reqs("AD-3", "AD-4", added="Admin send-home action (P6)"),
)
async def send_robot_home(robot_id: UUID, session: SessionDep, admin: AdminDep) -> RobotActionOut:
    return await actions.send_home(session, robot_id, admin.id)


@robots_router.post(
    "/{robot_id}/say",
    response_model=RobotActionOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(404, 502),
    summary="Make the robot speak (robot `say`); never retried automatically",
    openapi_extra=reqs("AD-4", added="Admin say action from the feature list"),
)
async def say_robot(
    robot_id: UUID, body: SayIn, session: SessionDep, gateway: RobotGatewayDep, admin: AdminDep
) -> RobotActionOut:
    return await actions.say(session, gateway, robot_id, body.message, admin.id)


@robots_router.post(
    "/{robot_id}/hold",
    response_model=RobotActionOut,
    responses=error_responses(404),
    summary="Take a robot out of planning until released (no robot command)",
    description="Planning does not offer a held robot and dispatch refuses missions for it. "
    "Robots are also held automatically after a mission that may have reached them ended "
    "badly (stop, error, offline, lost or refused dispatch).",
    openapi_extra=reqs("AD-4", added="Out-of-service flag before planning re-sends robots"),
)
async def hold_robot(
    robot_id: UUID, body: RobotHoldIn, session: SessionDep, admin: AdminDep
) -> RobotActionOut:
    if not await service.get_robot_exists(session, robot_id):
        raise views.robot_not_found()
    await service.hold_robot(session, robot_id, body.reason or "manual", by_admin=True)
    logger.info("Admin %s put robot %s on hold", admin.id, robot_id)
    return RobotActionOut(robot_id=robot_id, action="hold", accepted_at=clock.now())


@robots_router.post(
    "/{robot_id}/release",
    response_model=RobotActionOut,
    responses=error_responses(404),
    summary="Release a held robot back to planning (after checking it)",
    openapi_extra=reqs("AD-4", added="Out-of-service flag before planning re-sends robots"),
)
async def release_robot(robot_id: UUID, session: SessionDep, admin: AdminDep) -> RobotActionOut:
    if not await service.get_robot_exists(session, robot_id):
        raise views.robot_not_found()
    await service.release_robot(session, robot_id)
    logger.info("Admin %s released robot %s", admin.id, robot_id)
    return RobotActionOut(robot_id=robot_id, action="release", accepted_at=clock.now())


@missions_router.get(
    "",
    response_model=Page[MissionOut],
    summary="Missions, newest first",
    openapi_extra=reqs("AD-4", "AD-5"),
)
async def list_missions(
    page: PageDep,
    session: SessionDep,
    robot_id: UUID | None = None,
    state: Annotated[list[MissionState] | None, Query()] = None,
) -> Page[MissionOut]:
    return await views.page_missions(session, page, robot_id=robot_id, states=state)


@missions_router.get(
    "/{mission_id}",
    response_model=MissionDetailOut,
    responses=error_responses(404),
    summary="Mission with stops, shelves, parcels and timestamps",
    openapi_extra=reqs("AD-1", "AD-4", "AD-5"),
)
async def get_mission(mission_id: UUID, session: SessionDep) -> MissionDetailOut:
    return await views.mission_detail(session, mission_id)


@missions_router.post(
    "/{mission_id}/loaded",
    response_model=MissionOut,
    responses=error_responses(404, 409),
    summary="Depot staff confirm the robot is loaded: the mission may leave (B10)",
    description="With real robots a planned delivery waits for this; dispatch then validates "
    "and sends it once. 409 `mission_not_planned` once it has left or ended.",
    openapi_extra=reqs("AD-4", added="Loading confirmation before departure (blocker B10)"),
)
async def confirm_mission_loaded(
    mission_id: UUID, session: SessionDep, admin: AdminDep
) -> MissionOut:
    await service.confirm_loaded(session, mission_id)
    logger.info("Admin %s confirmed mission %s loaded", admin.id, mission_id)
    out = await views.mission_out(session, mission_id)
    assert out is not None
    return out


RECOVERY_ADDED = "Admin mission recovery (P6): records only, never a robot command"


@missions_router.post(
    "/{mission_id}/resolve",
    response_model=MissionDetailOut,
    responses=error_responses(404, 409),
    summary="Close a mission the robot gives no answer about (records only)",
    description="For a mission stuck in DISPATCHING, DISPATCHED or IN_PROGRESS: ABORTED with "
    "`resolved_by_admin`; its parcels go where `parcels_at_depot` says; the robot is put on "
    "hold until released. Nothing is sent to the robot and the mission is never resent. 409 "
    "`mission_not_running` (not in those states), `dispatch_in_progress` (claimed less than "
    "TELEMETRY_DISPATCH_RESOLVE_SECONDS ago), `robot_reports_mission` (telemetry shows the "
    "robot driving, or reporting an error while still answering: stop it instead, or let "
    "telemetry give the mission up).",
    openapi_extra=reqs("AD-4", added=RECOVERY_ADDED),
)
async def resolve_mission(
    mission_id: UUID, body: MissionResolveIn, session: SessionDep, admin: AdminDep
) -> MissionDetailOut:
    await actions.resolve_mission(
        session, mission_id, admin.id, parcels_at_depot=body.parcels_at_depot
    )
    return await views.mission_detail(session, mission_id)


@missions_router.post(
    "/{mission_id}/parcels-back",
    response_model=ParcelsBackOut,
    responses=error_responses(404, 409),
    summary="Confirm the FAILED parcels of an aborted mission are back at the depot",
    description="For a robot that never reported back at its return point (which would have "
    "done this by itself): its FAILED parcels go AT_DEPOT and are planned again, unless they "
    "reached the retry limit (D18: held). Parcels already moved on are left alone. Records "
    "only. 409 `mission_not_aborted`, `robot_reports_mission` (the robot may still be driving "
    "with them: it brings them back itself), `parcels_not_settled` (the mission just ended; "
    "retry in a moment).",
    openapi_extra=reqs("AD-1", "AD-4", added=RECOVERY_ADDED),
)
async def mission_parcels_back(
    mission_id: UUID, session: SessionDep, admin: AdminDep
) -> ParcelsBackOut:
    return await actions.parcels_back(session, mission_id, admin.id)


@destinations_router.get(
    "",
    response_model=Page[DestinationOut],
    summary="Robot destinations (mirror of the Tactile cloud)",
    openapi_extra=reqs("AD-4", added="Needed to map buildings to destinations"),
)
async def list_destinations(
    page: PageDep, session: SessionDep, kind: DestinationKind | None = None
) -> Page[DestinationOut]:
    rows, total = await service.page_destinations(session, page, kind)
    mapped = await customers_service.buildings_for_destinations(session, [d.id for d in rows])
    return Page(
        items=[
            DestinationOut(
                id=d.id,
                name=d.name,
                x=d.x,
                y=d.y,
                yaw=d.yaw,
                kind=d.kind,
                building_id=mapped[d.id][0] if d.id in mapped else None,
                building_name=mapped[d.id][1] if d.id in mapped else None,
                synced_at=d.synced_at,
                stale=d.stale,
            )
            for d in rows
        ],
        total=total,
        page=page.page,
        size=page.size,
    )


@destinations_router.post(
    "/sync",
    response_model=DestinationSyncOut,
    responses=error_responses(409, 502),
    summary="Pull destinations from the Tactile cloud (read-only on the cloud)",
    description="Reads `GET /items/Destination` with each robot's cloud token (fake robots: "
    "their own listing) and never writes upstream. Creates new names, updates moved ones; a "
    "destination gone from the cloud is deleted only if nothing uses it, else kept and marked "
    "`stale`. A partial listing (a robot failed) never marks or deletes anything. 409 "
    "`no_cloud_source` without any cloud token, 502 `cloud_unavailable` when no listing could "
    "be read; failed syncs are recorded too (`GET /admin/destinations/sync`).",
    openapi_extra=reqs("AD-4"),
)
async def sync_destinations(
    session: SessionDep, gateway: RobotGatewayDep, admin: AdminDep
) -> DestinationSyncOut:
    logger.info("Admin %s started a destination sync", admin.id)
    return await destination_sync.sync_destinations(session, gateway, admin_id=admin.id)


@destinations_router.get(
    "/sync",
    response_model=DestinationSyncOut,
    responses=error_responses(404),
    summary="Result of the last destination sync",
    description="404 `no_sync_yet` before the first sync.",
    openapi_extra=reqs("AD-4"),
)
async def last_destination_sync(session: SessionDep) -> DestinationSyncOut:
    return await destination_sync.latest(session)


@config_router.get(
    "/map",
    response_model=MapConfigOut,
    summary="Map image and calibration for the live map",
    openapi_extra=reqs("AD-4", "CU-2", added="Map calibration (AGENTS.md frontend conventions)"),
)
async def get_map_config() -> MapConfigOut:
    raise not_implemented("5")


routers = [robots_router, missions_router, destinations_router, config_router]
