"""Couriers, van arrivals (expected → arrived) and parcel intake (EV-1, CO-1, CO-2)."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import outbox
from app.core.clock import clock
from app.core.db import advisory_xact_lock
from app.core.errors import AppError
from app.core.pagination import Page, PageParams
from app.modules.customers import service as customers_service
from app.modules.identity import service as identity_service
from app.modules.logistics import repository as repo
from app.modules.logistics.events import ParcelsArrived, VanArrivalAnnounced, VanArrivalCancelled
from app.modules.logistics.models import Courier, VanArrival
from app.modules.logistics.schemas import (
    IntakeParcelOut,
    ParcelIntakeOut,
    ParcelIntakeRow,
    VanArrivalCreateIn,
    VanArrivalDetailOut,
    VanArrivalOut,
    VanArrivalStatus,
)
from app.modules.parcels import service as parcels_service
from app.modules.parcels.models import Parcel


@dataclass(frozen=True)
class CourierProfile:
    display_name: str
    company_name: str


def _arrival_not_found() -> AppError:
    return AppError("not_found", "Van arrival not found", 404)


def _already_arrived() -> AppError:
    return AppError("already_arrived", "The van is already at the depot", 409)


# ---------- courier profiles ----------


async def create_courier(
    session: AsyncSession, *, user_id: uuid.UUID, display_name: str, company_name: str
) -> Courier:
    courier = Courier(user_id=user_id, display_name=display_name, company_name=company_name)
    session.add(courier)
    return courier


async def get_profile(session: AsyncSession, user_id: uuid.UUID) -> CourierProfile | None:
    courier = await repo.get_courier_by_user(session, user_id)
    if courier is None:
        return None
    return CourierProfile(display_name=courier.display_name, company_name=courier.company_name)


async def update_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    display_name: str | None = None,
    company_name: str | None = None,
) -> None:
    courier = await require_courier(session, user_id)
    if display_name is not None:
        courier.display_name = display_name
    if company_name is not None:
        courier.company_name = company_name


async def require_courier(session: AsyncSession, user_id: uuid.UUID) -> Courier:
    courier = await repo.get_courier_by_user(session, user_id)
    if courier is None:
        raise AppError("not_found", "Courier profile not found", 404)
    return courier


# ---------- arrivals ----------


async def _own_arrival(
    session: AsyncSession, courier: Courier, arrival_id: uuid.UUID, *, lock: bool = False
) -> VanArrival:
    arrival = await repo.get_arrival_for_courier(session, arrival_id, courier.id, lock=lock)
    if arrival is None:
        raise _arrival_not_found()  # also for other couriers' arrivals
    return arrival


def _arrival_out(arrival: VanArrival, parcel_count: int) -> VanArrivalOut:
    return VanArrivalOut(
        id=arrival.id,
        status=arrival.status,
        expected_at=arrival.expected_at,
        arrived_at=arrival.arrived_at,
        vehicle_plate=arrival.vehicle_plate,
        note=arrival.note,
        parcel_count=parcel_count,
        created_at=arrival.created_at,
    )


def _intake_out(parcel: Parcel) -> IntakeParcelOut:
    return IntakeParcelOut(
        id=parcel.id,
        tracking_code=parcel.tracking_code,
        recipient_email=parcel.recipient_email,
        requires_locked=parcel.requires_locked,
        weight_kg=parcel.weight_kg,
        state=parcel.state,
        customer_matched=parcel.customer_id is not None,
    )


async def announce(
    session: AsyncSession, courier: Courier, body: VanArrivalCreateIn
) -> VanArrivalOut:
    arrival = VanArrival(
        courier_id=courier.id,
        status=VanArrivalStatus.expected,
        expected_at=body.expected_at,
        vehicle_plate=body.vehicle_plate,
        note=body.note,
    )
    session.add(arrival)
    await session.flush()
    outbox.add(
        session,
        VanArrivalAnnounced(
            van_arrival_id=arrival.id, courier_id=courier.id, expected_at=arrival.expected_at
        ),
    )
    return _arrival_out(arrival, 0)


async def list_arrivals(
    session: AsyncSession, courier: Courier, params: PageParams, status: VanArrivalStatus | None
) -> Page[VanArrivalOut]:
    rows, total = await repo.page_arrivals(session, courier.id, params, status)
    counts = await parcels_service.counts_by_arrival(session, [a.id for a in rows])
    items = [_arrival_out(a, counts.get(a.id, 0)) for a in rows]
    return Page(items=items, total=total, page=params.page, size=params.size)


async def get_arrival(
    session: AsyncSession, courier: Courier, arrival_id: uuid.UUID
) -> VanArrivalDetailOut:
    arrival = await _own_arrival(session, courier, arrival_id)
    parcels = await parcels_service.for_arrival(session, arrival.id)
    return VanArrivalDetailOut(
        **_arrival_out(arrival, len(parcels)).model_dump(),
        parcels=[_intake_out(p) for p in parcels],
    )


async def confirm_arrival(
    session: AsyncSession, courier: Courier, arrival_id: uuid.UUID
) -> VanArrivalOut:
    arrival = await _own_arrival(session, courier, arrival_id, lock=True)
    if arrival.status is VanArrivalStatus.arrived:
        raise _already_arrived()
    arrival.status = VanArrivalStatus.arrived
    arrival.arrived_at = clock.now()
    parcels = await parcels_service.for_arrival(session, arrival.id)
    parcels_service.mark_at_depot(session, parcels)
    if parcels:
        outbox.add(
            session,
            ParcelsArrived(van_arrival_id=arrival.id, parcel_ids=[p.id for p in parcels]),
        )
    await session.flush()
    return _arrival_out(arrival, len(parcels))


async def add_parcels(
    session: AsyncSession, courier: Courier, arrival_id: uuid.UUID, rows: Sequence[ParcelIntakeRow]
) -> ParcelIntakeOut:
    """Bulk intake. Tracking codes already known for this courier company (or repeated in the
    batch) are reported as duplicates and skipped. Recipients are matched to verified customers
    by email; unmatched parcels stay unlinked until that customer verifies their email."""
    arrival = await _own_arrival(session, courier, arrival_id, lock=True)
    # Tracking codes are unique per company across all arrivals: serialize the duplicate check.
    await advisory_xact_lock(session, "parcel-intake", courier.company_name)
    codes = [r.tracking_code for r in rows]
    known = await parcels_service.existing_tracking_codes(session, courier.company_name, codes)
    emails = sorted({r.recipient_email.lower() for r in rows})
    users = await identity_service.verified_customer_user_ids(session, emails)
    customers = await customers_service.customer_ids_by_user(session, list(users.values()))

    created: list[Parcel] = []
    duplicates: list[str] = []
    for row in rows:
        if row.tracking_code in known:
            duplicates.append(row.tracking_code)
            continue
        known.add(row.tracking_code)
        user_id = users.get(row.recipient_email.lower())
        created.append(
            await parcels_service.announce(
                session,
                van_arrival_id=arrival.id,
                courier_company=courier.company_name,
                tracking_code=row.tracking_code,
                recipient_email=row.recipient_email,
                requires_locked=row.requires_locked,
                weight_kg=row.weight_kg,
                customer_id=customers.get(user_id) if user_id else None,
            )
        )
    if arrival.status is VanArrivalStatus.arrived and created:
        # Entered after the van arrived: these parcels are already at the depot.
        parcels_service.mark_at_depot(session, created)
        outbox.add(
            session,
            ParcelsArrived(van_arrival_id=arrival.id, parcel_ids=[p.id for p in created]),
        )
    await session.flush()
    return ParcelIntakeOut(created=[_intake_out(p) for p in created], duplicates=duplicates)


async def cancel_arrival(session: AsyncSession, courier: Courier, arrival_id: uuid.UUID) -> None:
    arrival = await _own_arrival(session, courier, arrival_id, lock=True)
    if arrival.status is not VanArrivalStatus.expected:
        raise _already_arrived()
    for parcel in await parcels_service.for_arrival(session, arrival.id):
        await parcels_service.delete_announced(session, parcel)
    await session.flush()  # parcels first: no ORM relationship orders these deletes for us
    await session.delete(arrival)
    outbox.add(session, VanArrivalCancelled(van_arrival_id=arrival.id))


async def remove_parcel(
    session: AsyncSession, courier: Courier, arrival_id: uuid.UUID, parcel_id: uuid.UUID
) -> None:
    arrival = await _own_arrival(session, courier, arrival_id, lock=True)
    parcel = next(
        (p for p in await parcels_service.for_arrival(session, arrival.id) if p.id == parcel_id),
        None,
    )
    if parcel is None:
        raise AppError("not_found", "Parcel not found in this arrival", 404)
    if arrival.status is not VanArrivalStatus.expected:
        raise _already_arrived()
    await parcels_service.delete_announced(session, parcel)
