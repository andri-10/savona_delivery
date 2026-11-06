from uuid import UUID

from fastapi import APIRouter, status

from app.core.api import PUBLIC, reqs
from app.core.db import SessionDep
from app.core.errors import error_responses, not_implemented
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
from app.modules.identity.deps import role_router
from app.modules.identity.schemas import Role

public_router = APIRouter(prefix="/buildings", tags=["public"], dependencies=PUBLIC)
customer_router = role_router(Role.customer, prefix="/customer/time-windows", tag="customer")
admin_customers_router = role_router(Role.admin, prefix="/admin/customers", tag="admin")
admin_buildings_router = role_router(Role.admin, prefix="/admin/buildings", tag="admin")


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
async def get_time_windows() -> TimeWindowSetOut:
    raise not_implemented("2")


@customer_router.put(
    "",
    response_model=TimeWindowSetOut,
    summary="Replace own time windows (≤ 2/day, ≥ 2 h, no overlap)",
    description="Emits `TimeWindowUpdated`, which triggers a (debounced) planning run.",
    openapi_extra=reqs("CU-5"),
)
async def replace_time_windows(body: TimeWindowSetIn) -> TimeWindowSetOut:
    raise not_implemented("2")


@admin_customers_router.get(
    "",
    response_model=Page[AdminCustomerOut],
    summary="Customers with building and parcel counts",
    openapi_extra=reqs("AD-2"),
)
async def list_customers(
    page: PageDep, building_id: UUID | None = None, q: str | None = None
) -> Page[AdminCustomerOut]:
    raise not_implemented("2")


@admin_customers_router.get(
    "/{customer_id}",
    response_model=AdminCustomerDetailOut,
    responses=error_responses(404),
    summary="Customer with building, parcels and time windows",
    openapi_extra=reqs("AD-2"),
)
async def get_customer(customer_id: UUID) -> AdminCustomerDetailOut:
    raise not_implemented("2")


@admin_buildings_router.get(
    "",
    response_model=Page[BuildingAdminOut],
    name="list_buildings",
    summary="Buildings with their robot destination mapping",
    openapi_extra=reqs("AD-2", "AD-4"),
)
async def list_buildings_admin(page: PageDep) -> Page[BuildingAdminOut]:
    raise not_implemented("2")


@admin_buildings_router.post(
    "",
    response_model=BuildingAdminOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
    summary="Create a building",
    openapi_extra=reqs("AD-2"),
)
async def create_building(body: BuildingCreateIn) -> BuildingAdminOut:
    raise not_implemented("2")


@admin_buildings_router.get(
    "/{building_id}",
    response_model=BuildingAdminOut,
    responses=error_responses(404),
    summary="One building",
    openapi_extra=reqs("AD-2"),
)
async def get_building(building_id: UUID) -> BuildingAdminOut:
    raise not_implemented("2")


@admin_buildings_router.patch(
    "/{building_id}",
    response_model=BuildingAdminOut,
    responses=error_responses(404, 409),
    summary="Rename, move, or map a building to a robot destination",
    openapi_extra=reqs("AD-2", "AD-4"),
)
async def update_building(building_id: UUID, body: BuildingUpdateIn) -> BuildingAdminOut:
    raise not_implemented("2")


@admin_buildings_router.delete(
    "/{building_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404, 409),
    summary="Delete a building (409 while customers or parcels use it)",
    openapi_extra=reqs("AD-2"),
)
async def delete_building(building_id: UUID) -> None:
    raise not_implemented("2")


routers = [public_router, customer_router, admin_customers_router, admin_buildings_router]
