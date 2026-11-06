from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app

# Keys of the GET /status example in the TR3 developer manual (docs/context/03-robots.md §4).
MANUAL_STATUS_KEYS = [
    "current_mission_destinations",
    "x",
    "y",
    "yaw",
    "battery_percentage",
    "current_destination_index",
    "wait_remaining_time",
    "loop_mission",
    "last_mission_type",
    "last_mission_aborted",
    "occupied",
    "paused",
    "localization_received",
    "odom_received",
    "localization_is_fine",
    "navigation_is_fine",
    "configuration_is_fine",
    "network_is_fine",
    "cameras_are_fine",
    "cloud_is_fine",
    "error_message",
]


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://robot") as ac:
        yield ac


async def test_status_has_exactly_the_manual_keys(client: AsyncClient) -> None:
    body = (await client.get("/status")).json()

    assert list(body) == MANUAL_STATUS_KEYS


async def test_idle_robot_is_healthy_and_not_occupied(client: AsyncClient) -> None:
    body = (await client.get("/status")).json()

    assert body["occupied"] is False
    assert body["loop_mission"] is False
    assert body["error_message"] == ""
    assert all(body[k] is True for k in MANUAL_STATUS_KEYS if k.endswith(("_fine", "_received")))


async def test_placeholder_refuses_missions(client: AsyncClient) -> None:
    res = await client.post(
        "/execute_mission",
        json={"destinations": [], "mission_type": "delivery", "loop_mission": False},
    )

    assert res.status_code == 501


async def test_placeholder_refuses_loop_mission(client: AsyncClient) -> None:
    res = await client.post(
        "/execute_mission",
        json={"destinations": [], "mission_type": "delivery", "loop_mission": True},
    )

    assert not res.is_success


async def test_say_is_accepted(client: AsyncClient) -> None:
    assert (await client.post("/say", json={"message": "ciao"})).status_code == 200
