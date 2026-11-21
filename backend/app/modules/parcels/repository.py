import uuid
from collections.abc import Sequence

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import PageParams
from app.modules.parcels.models import Parcel, ParcelEvent
from app.modules.parcels.schemas import ParcelState

ACTIVE_STATES = [s for s in ParcelState if s is not ParcelState.DELIVERED]


async def page(
    session: AsyncSession, query: Select[Parcel], params: PageParams
) -> tuple[list[Parcel], int]:
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(
        query.order_by(Parcel.created_at.desc(), Parcel.id).offset(params.offset).limit(params.size)
    )
    return list(rows), int(total or 0)


async def get(session: AsyncSession, parcel_id: uuid.UUID, *, fresh: bool = False) -> Parcel | None:
    """`fresh` reloads from the database even if the session already holds the object."""
    return await session.get(Parcel, parcel_id, populate_existing=fresh)


async def lock(session: AsyncSession, parcel_id: uuid.UUID) -> Parcel | None:
    """Row lock for an admin action (check the state, then change it)."""
    return await session.get(Parcel, parcel_id, with_for_update=True, populate_existing=True)


async def many(
    session: AsyncSession, parcel_ids: Sequence[uuid.UUID], *, lock: bool = False
) -> list[Parcel]:
    """`lock`: row locks (ordered by id) for check-then-update, e.g. assigning to a mission."""
    if not parcel_ids:
        return []
    query = (
        select(Parcel)
        .where(Parcel.id.in_(parcel_ids))
        .order_by(Parcel.id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    return list(await session.scalars(query))


async def for_arrival(session: AsyncSession, van_arrival_id: uuid.UUID) -> list[Parcel]:
    return list(
        await session.scalars(
            select(Parcel)
            .where(Parcel.van_arrival_id == van_arrival_id)
            .order_by(Parcel.created_at, Parcel.tracking_code)
        )
    )


async def existing_tracking_codes(
    session: AsyncSession, courier_company: str, codes: Sequence[str]
) -> set[str]:
    rows = await session.scalars(
        select(Parcel.tracking_code).where(
            Parcel.courier_company == courier_company, Parcel.tracking_code.in_(codes)
        )
    )
    return set(rows)


async def unlinked_for_email(session: AsyncSession, email: str) -> list[Parcel]:
    return list(
        await session.scalars(
            select(Parcel).where(Parcel.customer_id.is_(None), Parcel.recipient_email == email)
        )
    )


async def timeline(session: AsyncSession, parcel_id: uuid.UUID) -> list[ParcelEvent]:
    return list(
        await session.scalars(
            select(ParcelEvent)
            .where(ParcelEvent.parcel_id == parcel_id)
            .order_by(ParcelEvent.at, ParcelEvent.seq)
        )
    )


async def counts_by_customer(
    session: AsyncSession, customer_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[int, int]]:
    """customer_id → (all parcels, parcels not yet delivered)."""
    if not customer_ids:
        return {}
    rows = await session.execute(
        select(
            Parcel.customer_id,
            func.count(),
            func.count().filter(Parcel.state.in_(ACTIVE_STATES)),
        )
        .where(Parcel.customer_id.in_(customer_ids))
        .group_by(Parcel.customer_id)
    )
    return {cid: (int(total), int(active)) for cid, total, active in rows if cid is not None}


async def recent_for_customer(
    session: AsyncSession, customer_id: uuid.UUID, limit: int
) -> list[Parcel]:
    return list(
        await session.scalars(
            select(Parcel)
            .where(Parcel.customer_id == customer_id)
            .order_by(Parcel.updated_at.desc())
            .limit(limit)
        )
    )


async def counts_by_arrival(
    session: AsyncSession, arrival_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    if not arrival_ids:
        return {}
    rows = await session.execute(
        select(Parcel.van_arrival_id, func.count())
        .where(Parcel.van_arrival_id.in_(arrival_ids))
        .group_by(Parcel.van_arrival_id)
    )
    return {aid: int(n) for aid, n in rows}


async def at_depot(session: AsyncSession) -> list[Parcel]:
    query = (
        select(Parcel)
        .where(Parcel.state == ParcelState.AT_DEPOT)
        .order_by(Parcel.arrived_at, Parcel.id)
        .execution_options(populate_existing=True)
    )
    return list(await session.scalars(query))
