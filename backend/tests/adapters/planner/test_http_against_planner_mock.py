"""The HTTP PlannerClient against the docker planner-mock, through its debug switches.

Opt-in: `docker compose --profile planner-mock up -d planner-mock`, then
`PLANNER_MOCK_URL=http://localhost:8100 uv run pytest -q tests/adapters/planner`.
"""

import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from app.adapters.planner import reference
from app.adapters.planner.base import PlannerError
from app.adapters.planner.examples import example_request
from app.adapters.planner.http_client import HttpPlanner
from app.core.config import get_settings

URL = os.environ.get("PLANNER_MOCK_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set PLANNER_MOCK_URL to the docker planner-mock")


@pytest.fixture
async def mock() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=str(URL), timeout=10) as client:
        await client.post("/debug/reset")
        yield client
        await client.post("/debug/reset")


def planner(**settings: Any) -> HttpPlanner:
    """PLANNER_TOKEN from .env, as docker compose gives it to planner-mock."""
    cfg = get_settings().model_copy(update={"planner_url": str(URL), **settings})
    return HttpPlanner(cfg)


async def requests(mock: httpx.AsyncClient) -> int:
    count: int = (await mock.get("/debug/state")).json()["requests"]
    return count


async def test_the_mock_answers_like_the_reference_planner(mock: httpx.AsyncClient) -> None:
    answer = await planner().plan(example_request())

    assert answer.missions == reference.plan(example_request()).missions
    assert await planner().health() is True
    assert await requests(mock) == 1


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("error", "answered HTTP 500"),
        ("malformed", "not JSON"),
        ("wrong_version", "contract version is not 0.1"),
        ("wrong_shape", "does not match the contract"),
    ],
)
async def test_misbehaving_planner_fails_after_exactly_one_request(
    mock: httpx.AsyncClient, mode: str, message: str
) -> None:
    await mock.post("/debug/mode", json={"mode": mode})

    with pytest.raises(PlannerError) as err:
        await planner().plan(example_request())

    assert message in str(err.value)
    assert await requests(mock) == 1


async def test_a_slow_planner_times_out(mock: httpx.AsyncClient) -> None:
    await mock.post("/debug/mode", json={"mode": "slow", "delay_s": 3})

    with pytest.raises(PlannerError) as err:
        await planner(planner_timeout_s=0.5).plan(example_request())

    assert "did not answer in time" in str(err.value)
    assert await requests(mock) == 1
