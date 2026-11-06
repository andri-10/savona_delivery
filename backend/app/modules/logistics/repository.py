import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.logistics.models import Courier


async def get_courier_by_user(session: AsyncSession, user_id: uuid.UUID) -> Courier | None:
    return await session.scalar(select(Courier).where(Courier.user_id == user_id))
