import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.modules.customers import repository as repo
from app.modules.customers.models import Building, Customer


@dataclass(frozen=True)
class CustomerProfile:
    display_name: str
    building_id: uuid.UUID
    building_name: str
    phone: str | None


def _unknown_building(building_id: uuid.UUID) -> AppError:
    return AppError(
        "unknown_building", "This building does not exist", 422, {"building_id": str(building_id)}
    )


async def list_buildings(session: AsyncSession) -> list[Building]:
    return await repo.list_buildings(session)


async def create_customer(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    building_id: uuid.UUID,
    display_name: str,
    phone: str | None,
) -> Customer:
    if await repo.get_building(session, building_id) is None:
        raise _unknown_building(building_id)
    customer = Customer(
        user_id=user_id, building_id=building_id, display_name=display_name, phone=phone
    )
    session.add(customer)
    return customer


async def get_profile(session: AsyncSession, user_id: uuid.UUID) -> CustomerProfile | None:
    customer = await repo.get_customer_by_user(session, user_id)
    if customer is None:
        return None
    building = await repo.get_building(session, customer.building_id)
    return CustomerProfile(
        display_name=customer.display_name,
        building_id=customer.building_id,
        building_name=building.name if building else "",
        phone=customer.phone,
    )


async def update_profile(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    display_name: str | None = None,
    phone: str | None = None,
    building_id: uuid.UUID | None = None,
) -> None:
    customer = await repo.get_customer_by_user(session, user_id)
    if customer is None:
        raise AppError("not_found", "Customer profile not found", 404)
    if building_id is not None and building_id != customer.building_id:
        if await repo.get_building(session, building_id) is None:
            raise _unknown_building(building_id)
        customer.building_id = building_id
    if display_name is not None:
        customer.display_name = display_name
    if phone is not None:
        customer.phone = phone or None
