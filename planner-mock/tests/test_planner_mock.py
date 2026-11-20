"""planner-mock answers like the reference planner and misbehaves on request."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from app.adapters.planner import reference
from app.adapters.planner.examples import example_request
from app.adapters.planner.schemas import PlanResponse
from planner_mock.main import Settings, create_app

BODY: dict[str, Any] = example_request().model_dump(mode="json")


@pytest.fixture
async def make() -> AsyncIterator[Any]:
    clients: list[AsyncClient] = []

    async def build(**settings: Any) -> AsyncClient:
        app = create_app(Settings(**settings))
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://mock.test")
        clients.append(client)
        return client

    yield build
    for c in clients:
        await c.aclose()


async def test_plans_exactly_like_the_reference_planner(make: Any) -> None:
    client = await make()

    res = await client.post("/plan", json=BODY)

    assert res.status_code == 200
    answer = PlanResponse.model_validate(res.json())
    expected = reference.plan(example_request())
    assert answer.missions == expected.missions and answer.charging == expected.charging
    assert answer.meta["planner"] == "planner-mock (reference)"
    assert (await client.get("/health")).json() == {"status": "ok", "contract_version": "0.1"}


async def test_requests_outside_the_contract_are_refused(make: Any) -> None:
    client = await make()

    assert (await client.post("/plan", json=BODY | {"contract_version": "0.2"})).status_code == 422
    assert (await client.post("/plan", json={"robots": []})).status_code == 422


async def test_the_token_is_required_when_configured(make: Any) -> None:
    client = await make(token=SecretStr("tok-1"))

    assert (await client.post("/plan", json=BODY)).status_code == 401
    wrong = await client.post("/plan", json=BODY, headers={"Authorization": "Bearer nope"})
    right = await client.post("/plan", json=BODY, headers={"Authorization": "Bearer tok-1"})
    assert (wrong.status_code, right.status_code) == (401, 200)


@pytest.mark.parametrize(
    ("mode", "check"),
    [
        ("error", lambda r: r.status_code == 500),
        ("malformed", lambda r: r.status_code == 200 and r.content.startswith(b'{"missions": [')),
        ("wrong_version", lambda r: r.json()["contract_version"] == "9.9"),
        ("wrong_shape", lambda r: r.json()["missions"] == "x"),
    ],
)
async def test_debug_modes_apply_for_the_given_number_of_requests(
    make: Any, mode: str, check: Any
) -> None:
    client = await make()
    await client.post("/debug/mode", json={"mode": mode, "times": 1})

    first = await client.post("/plan", json=BODY)
    second = await client.post("/plan", json=BODY)

    assert check(first)
    assert second.status_code == 200 and second.json()["contract_version"] == "0.1"
    assert (await client.get("/debug/state")).json()["requests"] == 2


async def test_slow_mode_delays_the_answer(make: Any) -> None:
    import time

    client = await make()
    await client.post("/debug/mode", json={"mode": "slow", "delay_s": 0.3})

    started = time.monotonic()
    res = await client.post("/plan", json=BODY)

    assert res.status_code == 200 and time.monotonic() - started >= 0.3
    await client.post("/debug/reset")
    assert (await client.get("/debug/state")).json() == {
        "mode": "normal",
        "delay_s": 5.0,
        "times": None,
        "requests": 0,
    }


async def test_debug_endpoints_can_be_switched_off(make: Any) -> None:
    client = await make(debug=False)

    assert (await client.post("/debug/mode", json={"mode": "error"})).status_code == 404
