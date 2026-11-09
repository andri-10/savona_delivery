import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import PageParams
from app.modules.customers.models import Building, Customer, TimeWindow


async def get_building(session: AsyncSession, building_id: uuid.UUID) -> Building | None:
    return await session.get(Building, building_id)


async def lock_building(
    session: AsyncSession, building_id: uuid.UUID, *, exclusive: bool
) -> Building | None:
    """Row lock that orders building deletion against sign-ups/moves into that building:
    `exclusive` (delete) waits for and blocks `FOR KEY SHARE` (customer insert/update)."""
    query = (
        select(Building).where(Building.id == building_id).execution_options(populate_existing=True)
    )
    query = query.with_for_update() if exclusive else query.with_for_update(key_share=True)
    return await session.scalar(query)


async def get_building_by_name(session: AsyncSession, name: str) -> Building | None:
    return await session.scalar(select(Building).where(func.lower(Building.name) == name.lower()))


async def list_buildings(session: AsyncSession) -> list[Building]:
    return list(await session.scalars(select(Building).order_by(Building.name)))


async def page_buildings(session: AsyncSession, params: PageParams) -> tuple[list[Building], int]:
    total = await session.scalar(select(func.count()).select_from(Building))
    rows = await session.scalars(
        select(Building).order_by(Building.name).offset(params.offset).limit(params.size)
    )
    return list(rows), int(total or 0)


async def buildings_by_id(
    session: AsyncSession, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, Building]:
    if not ids:
        return {}
    return {b.id: b for b in await session.scalars(select(Building).where(Building.id.in_(ids)))}


async def customer_counts(
    session: AsyncSession, building_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    if not building_ids:
        return {}
    rows = await session.execute(
        select(Customer.building_id, func.count())
        .where(Customer.building_id.in_(building_ids))
        .group_by(Customer.building_id)
    )
    return {bid: int(n) for bid, n in rows}


async def get_customer(session: AsyncSession, customer_id: uuid.UUID) -> Customer | None:
    return await session.get(Customer, customer_id)


async def get_customer_by_user(session: AsyncSession, user_id: uuid.UUID) -> Customer | None:
    return await session.scalar(select(Customer).where(Customer.user_id == user_id))


async def user_id_for_customer(session: AsyncSession, customer_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(select(Customer.user_id).where(Customer.id == customer_id))


async def customer_ids_by_user(
    session: AsyncSession, user_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    if not user_ids:
        return {}
    rows = await session.execute(
        select(Customer.user_id, Customer.id).where(Customer.user_id.in_(user_ids))
    )
    return {uid: cid for uid, cid in rows}


async def names_and_buildings(
    session: AsyncSession, customer_ids: Sequence[uuid.UUID]
) -> list[tuple[uuid.UUID, str, str]]:
    if not customer_ids:
        return []
    rows = await session.execute(
        select(Customer.id, Customer.display_name, Building.name)
        .join(Building, Building.id == Customer.building_id)
        .where(Customer.id.in_(customer_ids))
    )
    return [(cid, name, building) for cid, name, building in rows]


async def time_windows(session: AsyncSession, customer_id: uuid.UUID) -> list[TimeWindow]:
    return list(
        await session.scalars(
            select(TimeWindow)
            .where(TimeWindow.customer_id == customer_id)
            .order_by(TimeWindow.on_date.nulls_first(), TimeWindow.weekday, TimeWindow.start_time)
        )
    )


async def time_window_counts(
    session: AsyncSession, customer_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    if not customer_ids:
        return {}
    rows = await session.execute(
        select(TimeWindow.customer_id, func.count())
        .where(TimeWindow.customer_id.in_(customer_ids))
        .group_by(TimeWindow.customer_id)
    )
    return {cid: int(n) for cid, n in rows}


async def buildings_with_destinations(
    session: AsyncSession, destination_ids: Sequence[uuid.UUID]
) -> list[Building]:
    if not destination_ids:
        return []
    return list(
        await session.scalars(select(Building).where(Building.destination_id.in_(destination_ids)))
    )
