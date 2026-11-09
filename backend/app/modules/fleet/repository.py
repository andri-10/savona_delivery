import uuid
from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import PageParams
from app.modules.fleet.models import RobotDestination
from app.modules.fleet.schemas import DestinationKind


async def get_destination(
    session: AsyncSession, destination_id: uuid.UUID
) -> RobotDestination | None:
    return await session.get(RobotDestination, destination_id)


async def destinations_by_id(
    session: AsyncSession, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, RobotDestination]:
    if not ids:
        return {}
    rows = await session.scalars(select(RobotDestination).where(RobotDestination.id.in_(ids)))
    return {d.id: d for d in rows}


async def get_destination_by_name(session: AsyncSession, name: str) -> RobotDestination | None:
    return await session.scalar(select(RobotDestination).where(RobotDestination.name == name))


async def page_destinations(
    session: AsyncSession, params: PageParams, kind: DestinationKind | None
) -> tuple[list[RobotDestination], int]:
    query = select(RobotDestination)
    if kind is not None:
        query = query.where(RobotDestination.kind == kind)
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(
        query.order_by(RobotDestination.name).offset(params.offset).limit(params.size)
    )
    return list(rows), int(total or 0)
