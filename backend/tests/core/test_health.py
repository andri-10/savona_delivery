from collections.abc import AsyncIterator

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.core.db import get_session
from app.main import create_app


async def test_health_is_ok_when_database_is_reachable(client: AsyncClient) -> None:
    res = await client.get("/api/v1/health")

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["environment"] == "test"
    assert body["robot_mode"] == "fake"
    assert body["time"].endswith("Z") or body["time"].endswith("+00:00")


async def test_health_is_degraded_with_503_when_database_is_down() -> None:
    app = create_app()
    dead = create_async_engine("postgresql+asyncpg://nobody:nothing@127.0.0.1:1/none")

    async def _dead_session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(dead) as session:
            yield session

    app.dependency_overrides[get_session] = _dead_session
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        res = await ac.get("/api/v1/health")
    await dead.dispose()

    assert res.status_code == 503
    assert res.json()["status"] == "degraded"
    assert res.json()["database"] == "down"


async def test_health_does_not_expose_secrets(client: AsyncClient) -> None:
    body = (await client.get("/api/v1/health")).text.lower()

    for word in ("secret", "token", "fernet", "password", "database_url"):
        assert word not in body
