from collections.abc import AsyncIterator

import pytest
from fastapi import APIRouter
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from app.core.errors import AppError
from app.main import create_app


class _Payload(BaseModel):
    weight_kg: float


@pytest.fixture
async def error_client() -> AsyncIterator[AsyncClient]:
    app = create_app()
    router = APIRouter(prefix="/api/v1/_test")

    @router.get("/app-error")
    async def app_error() -> None:
        raise AppError("parcel_not_found", "Parcel not found", 404, {"parcel_id": "p-1"})

    @router.post("/validate")
    async def validate(payload: _Payload) -> _Payload:
        return payload

    @router.get("/boom")
    async def boom() -> None:
        raise RuntimeError("secret internals")

    app.include_router(router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def test_app_error_renders_code_message_details(error_client: AsyncClient) -> None:
    res = await error_client.get("/api/v1/_test/app-error")

    assert res.status_code == 404
    assert res.json() == {
        "code": "parcel_not_found",
        "message": "Parcel not found",
        "details": {"parcel_id": "p-1"},
    }


async def test_validation_error_uses_the_same_format(error_client: AsyncClient) -> None:
    res = await error_client.post("/api/v1/_test/validate", json={"weight_kg": "heavy"})

    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "validation_error"
    assert body["details"][0]["loc"] == ["body", "weight_kg"]


async def test_unknown_route_returns_not_found_in_error_format(error_client: AsyncClient) -> None:
    res = await error_client.get("/api/v1/nope")

    assert res.status_code == 404
    assert res.json() == {"code": "not_found", "message": "Not Found", "details": None}


async def test_unhandled_error_hides_internals(error_client: AsyncClient) -> None:
    res = await error_client.get("/api/v1/_test/boom")

    assert res.status_code == 500
    assert res.json() == {
        "code": "internal_error",
        "message": "Internal server error",
        "details": None,
    }
    assert "secret internals" not in res.text
