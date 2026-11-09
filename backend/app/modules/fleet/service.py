import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import PageParams
from app.modules.fleet import repository as repo
from app.modules.fleet.models import RobotDestination
from app.modules.fleet.schemas import DestinationKind


async def get_destination(
    session: AsyncSession, destination_id: uuid.UUID
) -> RobotDestination | None:
    return await repo.get_destination(session, destination_id)


async def destinations_by_id(
    session: AsyncSession, ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, RobotDestination]:
    return await repo.destinations_by_id(session, ids)


async def page_destinations(
    session: AsyncSession, params: PageParams, kind: DestinationKind | None
) -> tuple[list[RobotDestination], int]:
    return await repo.page_destinations(session, params, kind)


async def upsert_destination(
    session: AsyncSession, *, name: str, x: float, y: float, yaw: float, kind: DestinationKind
) -> RobotDestination:
    """Seed/sync helper: match by name, update coordinates."""
    destination = await repo.get_destination_by_name(session, name)
    if destination is None:
        destination = RobotDestination(name=name, x=x, y=y, yaw=yaw, kind=kind, stale=False)
        session.add(destination)
    else:
        destination.x, destination.y, destination.yaw, destination.kind = x, y, yaw, kind
        destination.stale = False
    await session.flush()
    return destination
