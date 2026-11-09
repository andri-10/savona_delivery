from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, status

from app.core.api import PUBLIC, reqs
from app.core.db import SessionDep
from app.core.errors import error_responses
from app.core.pagination import Page, PageDep
from app.modules.customers import service
from app.modules.customers.schemas import (
    AdminCustomerDetailOut,
    AdminCustomerOut,
    BuildingAdminOut,
    BuildingCreateIn,
    BuildingOut,
    BuildingUpdateIn,
    TimeWindowSetIn,
    TimeWindowSetOut,
)
from app.modules.identity.deps import CurrentUser, require_role, role_router
from app.modules.identity.schemas import Role

public_router = APIRouter(prefix="/buildings", tags=["public"], dependencies=PUBLIC)
customer_router = role_router(Role.customer, prefix="/customer/time-windows", tag="customer")
admin_customers_router = role_router(Role.admin, prefix="/admin/customers", tag="admin")
admin_buildings_router = role_router(Role.admin, prefix="/admin/buildings", tag="admin")
CustomerUser = Annotated[CurrentUser, Depends(require_role(Role.customer))]


@public_router.get(
    "",
    response_model=list[BuildingOut],
    summary="Delivery buildings (for registration and profile)",
    openapi_extra=reqs(added="Customers pick their building at sign-up (Q22)"),
)
async def list_buildings(session: SessionDep) -> list[BuildingOut]:
    return [
        BuildingOut(id=b.id, name=b.name, campus_x=b.campus_x, campus_y=b.campus_y)
        for b in await service.list_buildings(session)
    ]


@customer_router.get(
    "",
    response_model=TimeWindowSetOut,
    summary="Own preferred delivery time windows",
    openapi_extra=reqs("CU-5"),
)
async def get_time_windows(user: CustomerUser, session: SessionDep) -> TimeWindowSetOut:
    customer = await service.require_customer(session, user.id)
    return await service.get_time_windows(session, customer)


@customer_router.put(
    "",
    response_model=TimeWindowSetOut,
    summary="Replace own time windows (≤ 2/day, ≥ 2 h, no overlap)",
    description="Emits `TimeWindowUpdated`, which triggers a (debounced) planning run.",
    openapi_extra=reqs("CU-5"),
)
async def replace_time_windows(
    body: TimeWindowSetIn, user: CustomerUser, session: SessionDep
) -> TimeWindowSetOut:
    customer = await service.require_customer(session, user.id)
    return await service.replace_time_windows(session, customer, body.windows)


@admin_customers_router.get(
    "",
    response_model=Page[AdminCustomerOut],
    summary="Customers with building and parcel counts",
    openapi_extra=reqs("AD-2"),
)
async def list_customers(
    page: PageDep, session: SessionDep, building_id: UUID | None = None, q: str | None = None
) -> Page[AdminCustomerOut]:
    return await service.page_customers(session, page, building_id=building_id, q=q)


@admin_customers_router.get(
    "/{customer_id}",
    response_model=AdminCustomerDetailOut,
    responses=error_responses(404),
    summary="Customer with building, parcels and time windows",
    openapi_extra=reqs("AD-2"),
)
async def get_customer(customer_id: UUID, session: SessionDep) -> AdminCustomerDetailOut:
    return await service.get_customer_admin(session, customer_id)


@admin_buildings_router.get(
    "",
    response_model=Page[BuildingAdminOut],
    name="list_buildings",
    summary="Buildings with their robot destination mapping",
    openapi_extra=reqs("AD-2", "AD-4"),
)
async def list_buildings_admin(page: PageDep, session: SessionDep) -> Page[BuildingAdminOut]:
    return await service.page_buildings(session, page)


@admin_buildings_router.post(
    "",
    response_model=BuildingAdminOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
    summary="Create a building",
    openapi_extra=reqs("AD-2"),
)
async def create_building(body: BuildingCreateIn, session: SessionDep) -> BuildingAdminOut:
    return await service.create_building(session, body)


@admin_buildings_router.get(
    "/{building_id}",
    response_model=BuildingAdminOut,
    responses=error_responses(404),
    summary="One building",
    openapi_extra=reqs("AD-2"),
)
async def get_building(building_id: UUID, session: SessionDep) -> BuildingAdminOut:
    return await service.get_building_admin(session, building_id)


@admin_buildings_router.patch(
    "/{building_id}",
    response_model=BuildingAdminOut,
    responses=error_responses(404, 409),
    summary="Rename, move, or map a building to a robot destination",
    openapi_extra=reqs("AD-2", "AD-4"),
)
async def update_building(
    building_id: UUID, body: BuildingUpdateIn, session: SessionDep
) -> BuildingAdminOut:
    return await service.update_building(session, building_id, body)


@admin_buildings_router.delete(
    "/{building_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404, 409),
    summary="Delete a building (409 while customers or parcels use it)",
    openapi_extra=reqs("AD-2"),
)
async def delete_building(building_id: UUID, session: SessionDep) -> None:
    await service.delete_building(session, building_id)


routers = [public_router, customer_router, admin_customers_router, admin_buildings_router]
