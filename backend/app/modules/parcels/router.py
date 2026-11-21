import logging
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query

from app.core.api import NO_STORE, reqs
from app.core.db import SessionDep
from app.core.errors import error_responses
from app.core.pagination import Page, PageDep
from app.modules.customers import service as customers_service
from app.modules.identity.deps import CurrentUser, require_role, role_router
from app.modules.identity.schemas import Role
from app.modules.parcels import service
from app.modules.parcels.schemas import (
    AccessCodeOut,
    AdminParcelDetailOut,
    AdminParcelOut,
    CustomerParcelDetailOut,
    CustomerParcelOut,
    ParcelCloseIn,
    ParcelState,
)

logger = logging.getLogger("app.parcels")

customer_router = role_router(Role.customer, prefix="/customer/parcels", tag="customer")
admin_router = role_router(Role.admin, prefix="/admin/parcels", tag="admin")
CustomerUser = Annotated[CurrentUser, Depends(require_role(Role.customer))]
AdminUser = Annotated[CurrentUser, Depends(require_role(Role.admin))]
D18_ADDED = "Retry limit actions (D18, P6)"


@customer_router.get(
    "",
    response_model=Page[CustomerParcelOut],
    summary="Own parcels with current status",
    openapi_extra=reqs("CU-1"),
)
async def list_parcels(
    page: PageDep,
    user: CustomerUser,
    session: SessionDep,
    state: Annotated[list[ParcelState] | None, Query()] = None,
) -> Page[CustomerParcelOut]:
    customer = await customers_service.require_customer(session, user.id)
    return await service.list_for_customer(session, customer.id, page, state)


@customer_router.get(
    "/{parcel_id}",
    response_model=CustomerParcelDetailOut,
    responses=error_responses(404),
    summary="Own parcel: timeline, assigned robot, ETA",
    openapi_extra=reqs("CU-1", "CU-2"),
)
async def get_parcel(
    parcel_id: UUID, user: CustomerUser, session: SessionDep
) -> CustomerParcelDetailOut:
    customer = await customers_service.require_customer(session, user.id)
    return await service.get_for_customer(session, customer.id, parcel_id)


@customer_router.get(
    "/{parcel_id}/access-code",
    response_model=AccessCodeOut,
    responses=error_responses(404),
    dependencies=NO_STORE,
    summary="TR4 door code: owner only, only after the robot departed",
    description="404 for other customers' parcels, open-shelf parcels, before the robot "
    "departed (mission DISPATCHED), and once the robot left the stop or the mission ended, so "
    "the response never reveals whether a code exists. Sent with `Cache-Control: no-store`. "
    "This is the only endpoint that returns the code (not in notifications, emails, streams or "
    "admin views).",
    openapi_extra=reqs("CU-4", "EV-2"),
)
async def get_access_code(
    parcel_id: UUID, user: CustomerUser, session: SessionDep
) -> AccessCodeOut:
    customer = await customers_service.require_customer(session, user.id)
    return await service.access_code_for_customer(session, customer.id, parcel_id)


@admin_router.get(
    "",
    response_model=Page[AdminParcelOut],
    name="list_parcels",
    summary="All parcels with location, method and robot",
    openapi_extra=reqs("AD-1"),
)
async def list_parcels_admin(
    page: PageDep,
    session: SessionDep,
    state: Annotated[list[ParcelState] | None, Query()] = None,
    customer_id: UUID | None = None,
    robot_id: UUID | None = None,
    requires_locked: bool | None = None,
    on_hold: Annotated[
        bool | None, Query(description="true: parcels held at the retry limit (D18)")
    ] = None,
    q: Annotated[str | None, Query(max_length=64, description="Tracking code search")] = None,
) -> Page[AdminParcelOut]:
    return await service.list_for_admin(
        session,
        page,
        states=state,
        customer_id=customer_id,
        robot_id=robot_id,
        requires_locked=requires_locked,
        on_hold=on_hold,
        q=q,
    )


@admin_router.get(
    "/{parcel_id}",
    response_model=AdminParcelDetailOut,
    responses=error_responses(404),
    name="get_parcel",
    summary="Parcel detail with timeline and delivery info",
    openapi_extra=reqs("AD-1"),
)
async def get_parcel_admin(parcel_id: UUID, session: SessionDep) -> AdminParcelDetailOut:
    return await service.get_for_admin(session, parcel_id)


@admin_router.post(
    "/{parcel_id}/release",
    response_model=AdminParcelDetailOut,
    responses=error_responses(404, 409),
    summary="Release a parcel held at the retry limit for one more delivery attempt",
    description="D18: a parcel back at the depot after `PARCEL_RETRY_LIMIT` attempts is held "
    "(`on_hold`). Releasing it lets planning take it again; if that attempt fails too, it is "
    "held again. 409 `parcel_not_on_hold` otherwise. Adds a timeline entry.",
    openapi_extra=reqs("AD-1", added=D18_ADDED),
)
async def release_parcel(
    parcel_id: UUID, admin: AdminUser, session: SessionDep
) -> AdminParcelDetailOut:
    await service.release_hold(session, parcel_id)
    logger.info("Admin %s released parcel %s for another attempt", admin.id, parcel_id)
    return await service.get_for_admin(session, parcel_id)


@admin_router.post(
    "/{parcel_id}/close",
    response_model=AdminParcelDetailOut,
    responses=error_responses(404, 409),
    summary="Close a parcel without a robot delivery (returned to sender, collected, lost)",
    description="For a parcel AT_DEPOT (held or not) or FAILED (e.g. never came back with its "
    "robot) → CLOSED with the reason; the customer is told. 409 `parcel_not_closable` while "
    "it is announced, planned or on a robot, or already finished. Never moves a robot.",
    openapi_extra=reqs("AD-1", added=D18_ADDED),
)
async def close_parcel(
    parcel_id: UUID, body: ParcelCloseIn, admin: AdminUser, session: SessionDep
) -> AdminParcelDetailOut:
    await service.close(session, parcel_id, body.reason)
    logger.info("Admin %s closed parcel %s (%s)", admin.id, parcel_id, body.reason.value)
    return await service.get_for_admin(session, parcel_id)


routers = [customer_router, admin_router]
