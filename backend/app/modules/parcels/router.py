from typing import Annotated
from uuid import UUID

from fastapi import Query

from app.core.api import NO_STORE, reqs
from app.core.errors import error_responses, not_implemented
from app.core.pagination import Page, PageDep
from app.modules.identity.deps import role_router
from app.modules.identity.schemas import Role
from app.modules.parcels.schemas import (
    AccessCodeOut,
    AdminParcelDetailOut,
    AdminParcelOut,
    CustomerParcelDetailOut,
    CustomerParcelOut,
    ParcelState,
)

customer_router = role_router(Role.customer, prefix="/customer/parcels", tag="customer")
admin_router = role_router(Role.admin, prefix="/admin/parcels", tag="admin")


@customer_router.get(
    "",
    response_model=Page[CustomerParcelOut],
    summary="Own parcels with current status",
    openapi_extra=reqs("CU-1"),
)
async def list_parcels(
    page: PageDep, state: Annotated[list[ParcelState] | None, Query()] = None
) -> Page[CustomerParcelOut]:
    raise not_implemented("2")


@customer_router.get(
    "/{parcel_id}",
    response_model=CustomerParcelDetailOut,
    responses=error_responses(404),
    summary="Own parcel: timeline, assigned robot, ETA",
    openapi_extra=reqs("CU-1", "CU-2"),
)
async def get_parcel(parcel_id: UUID) -> CustomerParcelDetailOut:
    raise not_implemented("2")


@customer_router.get(
    "/{parcel_id}/access-code",
    response_model=AccessCodeOut,
    responses=error_responses(404),
    dependencies=NO_STORE,
    summary="TR4 door code: owner only, only after the robot departed",
    description="404 for other customers' parcels, open-shelf parcels, before `MissionStarted`, "
    "and after delivery or the end of the mission (whichever is first), so the response never "
    "reveals whether a code exists. Sent with `Cache-Control: no-store`. This is the only "
    "endpoint that returns the code (not in notifications, emails, streams or admin views).",
    openapi_extra=reqs("CU-4", "EV-2"),
)
async def get_access_code(parcel_id: UUID) -> AccessCodeOut:
    raise not_implemented("4")


@admin_router.get(
    "",
    response_model=Page[AdminParcelOut],
    name="list_parcels",
    summary="All parcels with location, method and robot",
    openapi_extra=reqs("AD-1"),
)
async def list_parcels_admin(
    page: PageDep,
    state: Annotated[list[ParcelState] | None, Query()] = None,
    customer_id: UUID | None = None,
    robot_id: UUID | None = None,
    requires_locked: bool | None = None,
    q: Annotated[str | None, Query(max_length=64, description="Tracking code search")] = None,
) -> Page[AdminParcelOut]:
    raise not_implemented("2")


@admin_router.get(
    "/{parcel_id}",
    response_model=AdminParcelDetailOut,
    responses=error_responses(404),
    name="get_parcel",
    summary="Parcel detail with timeline and delivery info",
    openapi_extra=reqs("AD-1"),
)
async def get_parcel_admin(parcel_id: UUID) -> AdminParcelDetailOut:
    raise not_implemented("2")


routers = [customer_router, admin_router]
