from typing import Annotated
from uuid import UUID

from fastapi import Query, status

from app.core.api import IdempotencyKey, reqs
from app.core.errors import error_responses, not_implemented
from app.core.pagination import Page, PageDep
from app.modules.identity.deps import role_router
from app.modules.identity.schemas import Role
from app.modules.logistics.schemas import (
    ParcelIntakeIn,
    ParcelIntakeOut,
    VanArrivalCreateIn,
    VanArrivalDetailOut,
    VanArrivalOut,
    VanArrivalStatus,
)

router = role_router(Role.courier, prefix="/courier/van-arrivals", tag="courier")


@router.post(
    "",
    response_model=VanArrivalOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
    summary="Announce an expected van arrival",
    openapi_extra=reqs("EV-1", "CO-1"),
)
async def announce_arrival(
    body: VanArrivalCreateIn, idempotency_key: IdempotencyKey
) -> VanArrivalOut:
    raise not_implemented("2")


@router.get(
    "",
    response_model=Page[VanArrivalOut],
    summary="Own arrivals, newest first",
    openapi_extra=reqs("CO-1"),
)
async def list_arrivals(
    page: PageDep, status_: Annotated[VanArrivalStatus | None, Query(alias="status")] = None
) -> Page[VanArrivalOut]:
    raise not_implemented("2")


@router.get(
    "/{arrival_id}",
    response_model=VanArrivalDetailOut,
    responses=error_responses(404),
    summary="Own arrival with its parcels",
    openapi_extra=reqs("CO-1", "CO-2", added="Arrival detail page with parcel entry"),
)
async def get_arrival(arrival_id: UUID) -> VanArrivalDetailOut:
    raise not_implemented("2")


@router.post(
    "/{arrival_id}/arrive",
    response_model=VanArrivalOut,
    responses=error_responses(404, 409),
    summary="Confirm the van is at the depot → parcels AT_DEPOT, planning triggered",
    description="Emits `ParcelsArrived`. 409 if already arrived.",
    openapi_extra=reqs("EV-1", "CO-1"),
)
async def confirm_arrival(arrival_id: UUID, idempotency_key: IdempotencyKey) -> VanArrivalOut:
    raise not_implemented("2")


@router.post(
    "/{arrival_id}/parcels",
    response_model=ParcelIntakeOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(404, 409),
    summary="Bulk add parcels (rows or parsed CSV); duplicates are reported, not re-added",
    openapi_extra=reqs("EV-1", "CO-2"),
)
async def add_parcels(
    arrival_id: UUID, body: ParcelIntakeIn, idempotency_key: IdempotencyKey
) -> ParcelIntakeOut:
    raise not_implemented("2")


@router.delete(
    "/{arrival_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404, 409),
    summary="Cancel an expected arrival and remove its parcels (409 once the van has arrived)",
    openapi_extra=reqs("CO-1", added="Courier can cancel an arrival announced by mistake"),
)
async def cancel_arrival(arrival_id: UUID) -> None:
    raise not_implemented("2")


@router.delete(
    "/{arrival_id}/parcels/{parcel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404, 409),
    summary="Remove a parcel entered by mistake (only while the arrival is expected, else 409)",
    openapi_extra=reqs("CO-2", added="Courier can correct a wrong parcel row before arrival"),
)
async def remove_parcel(arrival_id: UUID, parcel_id: UUID) -> None:
    raise not_implemented("2")


routers = [router]
