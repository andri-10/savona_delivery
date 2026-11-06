import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.customers.models import Building, Customer


async def get_building(session: AsyncSession, building_id: uuid.UUID) -> Building | None:
    return await session.get(Building, building_id)


async def list_buildings(session: AsyncSession) -> list[Building]:
    return list(await session.scalars(select(Building).order_by(Building.name)))


async def get_customer_by_user(session: AsyncSession, user_id: uuid.UUID) -> Customer | None:
    return await session.scalar(select(Customer).where(Customer.user_id == user_id))
