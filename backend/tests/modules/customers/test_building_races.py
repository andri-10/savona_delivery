"""Building deletion racing a sign-up into that building, on two real connections.

These tests commit for real (the race needs two transactions), so they clean up after
themselves."""

import asyncio
import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.errors import AppError
from app.core.security import hash_password
from app.modules.customers import service as customers_service
from app.modules.customers.models import Building, Customer
from app.modules.identity.models import User
from app.modules.identity.schemas import Role


@pytest.fixture
async def committed(engine: AsyncEngine) -> AsyncIterator[tuple[uuid.UUID, uuid.UUID]]:
    """(building id, customer user id without a profile yet), committed; removed afterwards."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        building = Building(name=f"Race {uuid.uuid4().hex[:6]}", campus_x=0, campus_y=0)
        user = User(
            email=f"race-{uuid.uuid4().hex[:8]}@example.org",
            password_hash=hash_password("x" * 12),
            role=Role.customer,
            email_verified=True,
        )
        session.add_all([building, user])
        await session.commit()
    try:
        yield building.id, user.id
    finally:
        async with AsyncSession(engine) as session:
            await session.execute(delete(Customer).where(Customer.user_id == user.id))
            await session.execute(delete(User).where(User.id == user.id))
            await session.execute(delete(Building).where(Building.id == building.id))
            await session.commit()


async def test_delete_waits_for_a_sign_up_in_flight_and_then_answers_409(
    engine: AsyncEngine, committed: tuple[uuid.UUID, uuid.UUID]
) -> None:
    building_id, user_id = committed
    async with AsyncSession(engine) as signup, AsyncSession(engine) as admin:
        await customers_service.create_customer(
            signup, user_id=user_id, building_id=building_id, display_name="Racer", phone=None
        )
        await signup.flush()  # inserted, not committed yet

        deleting = asyncio.ensure_future(customers_service.delete_building(admin, building_id))
        await asyncio.sleep(0.3)
        assert not deleting.done()  # blocked by the sign-up's key-share lock

        await signup.commit()
        with pytest.raises(AppError) as err:
            await asyncio.wait_for(deleting, 5)
        await admin.rollback()

    assert err.value.status == 409
    assert err.value.code == "building_in_use"


async def test_a_sign_up_waits_for_a_delete_in_flight_and_then_answers_422(
    engine: AsyncEngine, committed: tuple[uuid.UUID, uuid.UUID]
) -> None:
    building_id, user_id = committed
    async with AsyncSession(engine) as signup, AsyncSession(engine) as admin:
        await customers_service.delete_building(admin, building_id)  # deleted, not committed

        signing_up = asyncio.ensure_future(
            customers_service.create_customer(
                signup, user_id=user_id, building_id=building_id, display_name="Racer", phone=None
            )
        )
        await asyncio.sleep(0.3)
        assert not signing_up.done()

        await admin.commit()
        with pytest.raises(AppError) as err:
            await asyncio.wait_for(signing_up, 5)
        await signup.rollback()

    assert err.value.status == 422
    assert err.value.code == "unknown_building"
