import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.outbox import OutboxEvent
from app.modules.identity.schemas import Role
from app.modules.parcels import service
from app.modules.parcels.models import Parcel
from app.modules.parcels.schemas import ParcelState
from app.modules.parcels.service import PARCEL_FLOW
from tests.factories import headers_for, make_user
from tests.modules.logistics.helpers import add, announce, arrive, row

S = ParcelState


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (S.ANNOUNCED, S.AT_DEPOT),
        (S.AT_DEPOT, S.ASSIGNED),
        (S.ASSIGNED, S.OUT_FOR_DELIVERY),
        (S.ASSIGNED, S.AT_DEPOT),
        (S.OUT_FOR_DELIVERY, S.DELIVERED),
        (S.OUT_FOR_DELIVERY, S.FAILED),
        (S.FAILED, S.AT_DEPOT),
        (S.AT_DEPOT, S.CLOSED),  # admin: returned to sender, collected at the depot (P6)
        (S.FAILED, S.CLOSED),  # admin: lost with its robot
    ],
)
def test_allowed_parcel_transitions(current: ParcelState, target: ParcelState) -> None:
    assert PARCEL_FLOW.can(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (S.ANNOUNCED, S.ASSIGNED),
        (S.AT_DEPOT, S.OUT_FOR_DELIVERY),
        (S.AT_DEPOT, S.DELIVERED),
        (S.OUT_FOR_DELIVERY, S.AT_DEPOT),
        (S.DELIVERED, S.AT_DEPOT),
        (S.DELIVERED, S.FAILED),
        (S.FAILED, S.DELIVERED),
        (S.ASSIGNED, S.CLOSED),  # planned or on a robot: never closed
        (S.OUT_FOR_DELIVERY, S.CLOSED),
        (S.CLOSED, S.AT_DEPOT),
        (S.DELIVERED, S.CLOSED),
    ],
)
def test_forbidden_parcel_transitions(current: ParcelState, target: ParcelState) -> None:
    assert not PARCEL_FLOW.can(current, target)


async def _parcel_at_depot(client: AsyncClient, db_session: AsyncSession) -> Parcel:
    courier = await headers_for(client, await make_user(db_session, Role.courier))
    arrival = await announce(client, courier)
    created = await add(client, courier, arrival, [row("SM-001")])
    await arrive(client, courier, arrival)
    parcel = await db_session.get(Parcel, created["created"][0]["id"])
    assert parcel is not None
    await db_session.refresh(parcel)
    return parcel


async def test_full_delivery_records_timeline_and_events(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_at_depot(client, db_session)

    service.assign(db_session, parcel)
    service.start_delivery(db_session, parcel)
    service.deliver(db_session, parcel)
    await db_session.flush()

    timeline = [e.state for e in await service.repo.timeline(db_session, parcel.id)]
    assert timeline == [S.ANNOUNCED, S.AT_DEPOT, S.ASSIGNED, S.OUT_FOR_DELIVERY, S.DELIVERED]
    assert parcel.attempts == 1
    assert parcel.delivered_at is not None
    events = (
        await db_session.scalars(
            select(OutboxEvent.payload)
            .where(OutboxEvent.type == "ParcelStateChanged")
            .order_by(OutboxEvent.id)
        )
    ).all()
    assert [(e["from_state"], e["to_state"]) for e in events if e["parcel_id"] == str(parcel.id)][
        -3:
    ] == [
        ("AT_DEPOT", "ASSIGNED"),
        ("ASSIGNED", "OUT_FOR_DELIVERY"),
        ("OUT_FOR_DELIVERY", "DELIVERED"),
    ]


async def test_failed_parcel_returns_to_depot_and_counts_the_attempt(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_at_depot(client, db_session)

    service.assign(db_session, parcel)
    service.start_delivery(db_session, parcel)
    service.fail(db_session, parcel, "Not collected within the wait time")
    service.return_to_depot(db_session, parcel)

    assert parcel.state is S.AT_DEPOT
    assert parcel.attempts == 1


async def test_invalid_transition_raises_409_and_changes_nothing(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_at_depot(client, db_session)

    with pytest.raises(AppError) as err:
        service.deliver(db_session, parcel)

    assert err.value.code == "invalid_transition"
    assert parcel.state is S.AT_DEPOT


async def test_unlinked_parcels_are_never_plannable(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_at_depot(client, db_session)

    assert parcel.customer_id is None
    assert parcel.state is S.AT_DEPOT
    assert not service.is_plannable(parcel)
