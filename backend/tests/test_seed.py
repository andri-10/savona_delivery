"""Demo accounts from `python -m app.seed`."""

from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.modules.customers.models import Customer
from app.modules.identity.models import User
from app.modules.identity.schemas import Role
from app.seed import seed_campus, seed_demo_users

LOGIN = "/api/v1/auth/login"


async def test_one_verified_demo_account_per_role_with_a_printed_once_password(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    settings = get_settings().model_copy(update={"demo_password": SecretStr("")})
    await seed_campus(db_session)

    first = await seed_demo_users(db_session, settings)
    await db_session.commit()
    again = await seed_demo_users(db_session, settings)
    await db_session.commit()

    assert [(a.role, a.created) for a in first] == [
        (Role.customer, True),
        (Role.courier, True),
        (Role.admin, True),
    ]
    assert all(not a.created and a.generated_password is None for a in again)
    for account in first:
        assert account.generated_password and len(account.generated_password) >= 16
        res = await client.post(
            LOGIN, json={"email": account.email, "password": account.generated_password}
        )
        assert res.status_code == 200, account.role
        user = await db_session.scalar(select(User).where(User.email == account.email))
        assert user is not None and user.email_verified
        assert account.generated_password not in user.password_hash
    customer = await db_session.scalar(
        select(Customer)
        .join(User, User.id == Customer.user_id)
        .where(User.email == settings.demo_customer_email)
    )
    assert customer is not None and customer.building_id is not None


async def test_demo_password_from_the_environment_and_never_in_prod(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await seed_campus(db_session)
    fixed = get_settings().model_copy(update={"demo_password": SecretStr("demo-pass-123")})
    prod = fixed.model_copy(update={"app_env": "prod"})

    assert await seed_demo_users(db_session, prod) == []
    real_robots = fixed.model_copy(update={"robot_mode": "lan"})
    assert await seed_demo_users(db_session, real_robots) == []
    accounts = await seed_demo_users(db_session, fixed)
    await db_session.commit()

    assert all(a.created and a.generated_password is None for a in accounts)
    res = await client.post(
        LOGIN, json={"email": fixed.demo_courier_email, "password": "demo-pass-123"}
    )
    assert res.status_code == 200
