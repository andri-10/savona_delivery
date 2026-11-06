import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.modules.logistics import repository as repo
from app.modules.logistics.models import Courier


@dataclass(frozen=True)
class CourierProfile:
    display_name: str
    company_name: str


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
    courier = await repo.get_courier_by_user(session, user_id)
    if courier is None:
        raise AppError("not_found", "Courier profile not found", 404)
    if display_name is not None:
        courier.display_name = display_name
    if company_name is not None:
        courier.company_name = company_name
