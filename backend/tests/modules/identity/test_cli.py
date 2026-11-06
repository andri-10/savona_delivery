import io

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app import cli
from app.core.errors import AppError
from app.modules.identity import service
from app.modules.identity.models import User
from tests.factories import login, make_user


async def test_create_admin_makes_a_verified_admin_who_can_log_in(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await service.create_admin(db_session, "Admin@Example.org", "a-long-admin-password")

    token = await login(client, "admin@example.org", "a-long-admin-password")
    res = await client.get("/api/v1/admin/system", headers={"Authorization": f"Bearer {token}"})

    assert res.status_code == 200


async def test_create_admin_refuses_an_existing_email(db_session: AsyncSession) -> None:
    user = await make_user(db_session)

    with pytest.raises(AppError):
        await service.create_admin(db_session, user.email, "a-long-admin-password")


def test_cli_rejects_a_short_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))

    assert cli.main(["create-admin", "--email", "a@example.org", "--password-stdin"]) == 2


async def test_cli_creates_the_admin_in_the_database(
    monkeypatch: pytest.MonkeyPatch, engine: AsyncEngine
) -> None:
    # Runs the real command (its own transaction on the test database), then cleans up.
    monkeypatch.setattr("sys.stdin", io.StringIO("a-long-admin-password\n"))
    email = "cli-admin@example.org"
    try:
        code = await cli.create_admin(email, cli._read_password(True))
        assert code == 0
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(User).where(User.email == email))
