from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Query, status

from app.core.api import reqs
from app.core.db import SessionDep
from app.core.errors import error_responses, not_implemented
from app.core.pagination import Page, PageDep
from app.modules.customers import service as customers_service
from app.modules.fleet import service
from app.modules.fleet.schemas import (
    DestinationKind,
    DestinationOut,
    DestinationSyncOut,
    MapConfigOut,
    MissionDetailOut,
    MissionOut,
    MissionState,
    RobotActionOut,
    RobotDetailOut,
    RobotOut,
    RobotStopOut,
    SayIn,
    TelemetryOut,
)
from app.modules.identity.deps import ALL_ROLES, role_router
from app.modules.identity.schemas import Role

robots_router = role_router(Role.admin, prefix="/admin/robots", tag="admin")
missions_router = role_router(Role.admin, prefix="/admin/missions", tag="admin")
destinations_router = role_router(Role.admin, prefix="/admin/destinations", tag="admin")
config_router = role_router(*ALL_ROLES, prefix="/config", tag="config")


@robots_router.get(
    "",
    response_model=Page[RobotOut],
    summary="Fleet: status, battery, speed, position, mission",
    openapi_extra=reqs("AD-4"),
)
async def list_robots(page: PageDep) -> Page[RobotOut]:
    raise not_implemented("3")


@robots_router.get(
    "/{robot_id}",
    response_model=RobotDetailOut,
    responses=error_responses(404),
    summary="Robot detail: health flags, current mission and route",
    openapi_extra=reqs("AD-3", "AD-4"),
)
async def get_robot(robot_id: UUID) -> RobotDetailOut:
    raise not_implemented("3")


@robots_router.get(
    "/{robot_id}/telemetry",
    response_model=TelemetryOut,
    responses=error_responses(404),
    summary="Telemetry history for charts (default: last hour)",
    openapi_extra=reqs("AD-3", "AD-4"),
)
async def get_robot_telemetry(
    robot_id: UUID,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
) -> TelemetryOut:
    raise not_implemented("3")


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
async def stop_robot(robot_id: UUID) -> RobotStopOut:
    raise not_implemented("3")


@robots_router.post(
    "/{robot_id}/charge",
    response_model=RobotActionOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(404, 409, 502),
    summary="Send an idle robot to its charging base (moves the robot)",
    description="A `parking` mission to the robot's charging destination (blocker B3), "
    "validated like every mission (planning/validation.py, parking branch: online, healthy, "
    "own charging destination, `loop_mission` false). The robot is set to GOING_TO_CHARGE "
    "under a per-robot lock before the call, so a double click cannot send two missions. "
    "Never retried automatically. 409 `robot_busy` / `robot_offline` / `robot_unhealthy`; "
    "409 `not_supported` on real robots until B3 is resolved.",
    openapi_extra=reqs("AD-3", "AD-4"),
)
async def charge_robot(robot_id: UUID) -> RobotActionOut:
    raise not_implemented("5")


@robots_router.post(
    "/{robot_id}/say",
    response_model=RobotActionOut,
    status_code=status.HTTP_202_ACCEPTED,
    responses=error_responses(404, 502),
    summary="Make the robot speak (robot `say`); never retried automatically",
    openapi_extra=reqs("AD-4", added="Admin say action from the feature list"),
)
async def say_robot(robot_id: UUID, body: SayIn) -> RobotActionOut:
    raise not_implemented("3")


@missions_router.get(
    "",
    response_model=Page[MissionOut],
    summary="Missions, newest first",
    openapi_extra=reqs("AD-4", "AD-5"),
)
async def list_missions(
    page: PageDep,
    robot_id: UUID | None = None,
    state: Annotated[list[MissionState] | None, Query()] = None,
) -> Page[MissionOut]:
    raise not_implemented("3")


@missions_router.get(
    "/{mission_id}",
    response_model=MissionDetailOut,
    responses=error_responses(404),
    summary="Mission with stops, shelves, parcels and timestamps",
    openapi_extra=reqs("AD-1", "AD-4", "AD-5"),
)
async def get_mission(mission_id: UUID) -> MissionDetailOut:
    raise not_implemented("3")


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
    responses=error_responses(502),
    summary="Pull destinations from the Tactile cloud (read-only on the cloud)",
    openapi_extra=reqs("AD-4"),
)
async def sync_destinations() -> DestinationSyncOut:
    raise not_implemented("5")


@config_router.get(
    "/map",
    response_model=MapConfigOut,
    summary="Map image and calibration for the live map",
    openapi_extra=reqs("AD-4", "CU-2", added="Map calibration (AGENTS.md frontend conventions)"),
)
async def get_map_config() -> MapConfigOut:
    raise not_implemented("5")


routers = [robots_router, missions_router, destinations_router, config_router]
