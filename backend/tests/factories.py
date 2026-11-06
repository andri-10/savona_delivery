"""Test data builders. They write straight to the tables; behaviour is tested via the API.

They commit: in the test session that only releases a savepoint (the outer per-test transaction
still rolls everything back), but it keeps the rows when a failing request rolls back."""

import uuid

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.modules.customers.models import Building, Customer
from app.modules.identity.models import User
from app.modules.identity.schemas import Role
from app.modules.logistics.models import Courier

PASSWORD = "correct-horse-battery"


async def make_building(session: AsyncSession, name: str | None = None) -> Building:
    building = Building(name=name or f"B{uuid.uuid4().hex[:6]}", campus_x=10.0, campus_y=20.0)
    session.add(building)
    await session.commit()
    return building


async def make_user(
    session: AsyncSession,
    role: Role = Role.customer,
    *,
    email: str | None = None,
    password: str = PASSWORD,
    verified: bool = True,
    building: Building | None = None,
) -> User:
    user = User(
        email=email or f"{role.value}-{uuid.uuid4().hex[:8]}@example.org",
        password_hash=hash_password(password),
        role=role,
        email_verified=verified,
        notify_email=False,
    )
    session.add(user)
    await session.flush()
    if role is Role.customer:
        building = building or await make_building(session)
        session.add(Customer(user_id=user.id, building_id=building.id, display_name="Giulia Rossi"))
    elif role is Role.courier:
        session.add(
            Courier(user_id=user.id, display_name="Luca Ferrari", company_name="Riviera Express")
        )
    await session.commit()
    return user


async def login(client: AsyncClient, email: str, password: str = PASSWORD) -> str:
    res = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    return str(res.json()["access_token"])


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
