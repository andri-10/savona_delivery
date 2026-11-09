import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import PageParams
from app.modules.logistics.models import Courier, VanArrival
from app.modules.logistics.schemas import VanArrivalStatus


async def get_courier_by_user(session: AsyncSession, user_id: uuid.UUID) -> Courier | None:
    return await session.scalar(select(Courier).where(Courier.user_id == user_id))


async def get_arrival_for_courier(
    session: AsyncSession, arrival_id: uuid.UUID, courier_id: uuid.UUID, *, lock: bool = False
) -> VanArrival | None:
    query = select(VanArrival).where(
        VanArrival.id == arrival_id, VanArrival.courier_id == courier_id
    )
    if lock:
        query = query.with_for_update()
    return await session.scalar(query)


async def page_arrivals(
    session: AsyncSession,
    courier_id: uuid.UUID,
    params: PageParams,
    status: VanArrivalStatus | None,
) -> tuple[list[VanArrival], int]:
    query = select(VanArrival).where(VanArrival.courier_id == courier_id)
    if status is not None:
        query = query.where(VanArrival.status == status)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(
        query.order_by(VanArrival.created_at.desc(), VanArrival.id)
        .offset(params.offset)
        .limit(params.size)
    )
    return list(rows), int(total or 0)
