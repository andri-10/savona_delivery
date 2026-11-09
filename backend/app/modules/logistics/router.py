from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core import idempotency
from app.core.api import IdempotencyKey, reqs
from app.core.db import SessionDep, advisory_xact_lock
from app.core.errors import error_responses
from app.core.pagination import Page, PageDep
from app.modules.identity.deps import CurrentUser, require_role, role_router
from app.modules.identity.schemas import Role
from app.modules.logistics import service
from app.modules.logistics.schemas import (
    ParcelIntakeIn,
    ParcelIntakeOut,
    VanArrivalCreateIn,
    VanArrivalDetailOut,
    VanArrivalOut,
    VanArrivalStatus,
)

router = role_router(Role.courier, prefix="/courier/van-arrivals", tag="courier")
CourierUser = Annotated[CurrentUser, Depends(require_role(Role.courier))]


async def _idempotent[T: BaseModel](
    session: SessionDep,
    user: CurrentUser,
    key: str,
    scope: str,
    path_params: dict[str, Any],
    body: BaseModel | None,
    status_code: int,
    run: Callable[[], Awaitable[T]],
) -> T | JSONResponse:
    req = idempotency.IdempotentRequest(
        user_id=user.id,
        key=key,
        scope=scope,
        request_hash=idempotency.request_fingerprint(
            scope, path_params, body.model_dump(mode="json") if body else None
        ),
    )
    # A parallel request with the same key waits here, then gets the replay instead of a 409.
    await advisory_xact_lock(session, "idempotency", str(user.id), key)
    replayed = await idempotency.replay(session, req)
    if replayed is not None:
        return replayed
    result = await run()
    await idempotency.remember(session, req, status_code, jsonable_encoder(result))
    return result


@router.post(
    "",
    response_model=VanArrivalOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(409),
    summary="Announce an expected van arrival",
    openapi_extra=reqs("EV-1", "CO-1"),
)
async def announce_arrival(
    body: VanArrivalCreateIn,
    idempotency_key: IdempotencyKey,
    user: CourierUser,
    session: SessionDep,
) -> VanArrivalOut | JSONResponse:
    courier = await service.require_courier(session, user.id)
    return await _idempotent(
        session,
        user,
        idempotency_key,
        "POST /courier/van-arrivals",
        {},
        body,
        201,
        lambda: service.announce(session, courier, body),
    )


@router.get(
    "",
    response_model=Page[VanArrivalOut],
    summary="Own arrivals, newest first",
    openapi_extra=reqs("CO-1"),
)
async def list_arrivals(
    page: PageDep,
    user: CourierUser,
    session: SessionDep,
    status_: Annotated[VanArrivalStatus | None, Query(alias="status")] = None,
) -> Page[VanArrivalOut]:
    courier = await service.require_courier(session, user.id)
    return await service.list_arrivals(session, courier, page, status_)


@router.get(
    "/{arrival_id}",
    response_model=VanArrivalDetailOut,
    responses=error_responses(404),
    summary="Own arrival with its parcels",
    openapi_extra=reqs("CO-1", "CO-2", added="Arrival detail page with parcel entry"),
)
async def get_arrival(
    arrival_id: UUID, user: CourierUser, session: SessionDep
) -> VanArrivalDetailOut:
    courier = await service.require_courier(session, user.id)
    return await service.get_arrival(session, courier, arrival_id)


@router.post(
    "/{arrival_id}/arrive",
    response_model=VanArrivalOut,
    responses=error_responses(404, 409),
    summary="Confirm the van is at the depot → parcels AT_DEPOT, planning triggered",
    description="Emits `ParcelsArrived`. 409 if already arrived.",
    openapi_extra=reqs("EV-1", "CO-1"),
)
async def confirm_arrival(
    arrival_id: UUID, idempotency_key: IdempotencyKey, user: CourierUser, session: SessionDep
) -> VanArrivalOut | JSONResponse:
    courier = await service.require_courier(session, user.id)
    return await _idempotent(
        session,
        user,
        idempotency_key,
        "POST /courier/van-arrivals/{arrival_id}/arrive",
        {"arrival_id": str(arrival_id)},
        None,
        200,
        lambda: service.confirm_arrival(session, courier, arrival_id),
    )


@router.post(
    "/{arrival_id}/parcels",
    response_model=ParcelIntakeOut,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(404, 409),
    summary="Bulk add parcels (rows or parsed CSV); duplicates are reported, not re-added",
    description="Recipients are matched to verified customers by email; unmatched parcels "
    "stay unlinked (never planned) until that customer verifies the address. Parcels added "
    "after the van arrived go straight to AT_DEPOT.",
    openapi_extra=reqs("EV-1", "CO-2"),
)
async def add_parcels(
    arrival_id: UUID,
    body: ParcelIntakeIn,
    idempotency_key: IdempotencyKey,
    user: CourierUser,
    session: SessionDep,
) -> ParcelIntakeOut | JSONResponse:
    courier = await service.require_courier(session, user.id)
    return await _idempotent(
        session,
        user,
        idempotency_key,
        "POST /courier/van-arrivals/{arrival_id}/parcels",
        {"arrival_id": str(arrival_id)},
        body,
        201,
        lambda: service.add_parcels(session, courier, arrival_id, body.parcels),
    )


@router.delete(
    "/{arrival_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404, 409),
    summary="Cancel an expected arrival and remove its parcels (409 once the van has arrived)",
    openapi_extra=reqs("CO-1", added="Courier can cancel an arrival announced by mistake"),
)
async def cancel_arrival(arrival_id: UUID, user: CourierUser, session: SessionDep) -> None:
    courier = await service.require_courier(session, user.id)
    await service.cancel_arrival(session, courier, arrival_id)


@router.delete(
    "/{arrival_id}/parcels/{parcel_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(404, 409),
    summary="Remove a parcel entered by mistake (only while the arrival is expected, else 409)",
    openapi_extra=reqs("CO-2", added="Courier can correct a wrong parcel row before arrival"),
)
async def remove_parcel(
    arrival_id: UUID, parcel_id: UUID, user: CourierUser, session: SessionDep
) -> None:
    courier = await service.require_courier(session, user.id)
    await service.remove_parcel(session, courier, arrival_id, parcel_id)


routers = [router]
