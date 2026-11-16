"""The gateway against the docker fake robots. Opt-in: set FAKE_ROBOT_URLS to the TR3 and the TR4
fake robot, e.g. `FAKE_ROBOT_URLS=http://localhost:18081,http://localhost:18083`. Never a real
robot: fake mode refuses hosts outside FAKE_ROBOT_HOSTS."""

import os
import uuid
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import httpx
import pytest

from app.adapters.robots.base import Destination, RobotRef, RobotRejected
from app.adapters.robots.tactile_rest import TactileRestGateway
from app.core.config import Settings

URLS = [u for u in os.environ.get("FAKE_ROBOT_URLS", "").split(",") if u]
pytestmark = pytest.mark.skipif(len(URLS) < 2, reason="FAKE_ROBOT_URLS not set (docker test)")
# The docker fake robots as published on this machine; nothing else is ever contacted.
LOCAL_FAKE_HOSTS = "fake-robot-1,fake-robot-2,fake-robot-3,localhost,127.0.0.1"


def _settings() -> Settings:
    return Settings(_env_file=None, fake_robot_hosts=LOCAL_FAKE_HOSTS)  # type: ignore[call-arg]


def _checked(url: str) -> str:
    host = urlsplit(url).hostname or ""
    assert host in _settings().fake_robot_host_set, f"{host} is not a fake robot host"
    return url


B1 = Destination(x=38.2, y=10.4, yaw=1.57, name="B1_ENTRANCE")
DEPOT = Destination(x=0.0, y=0.0, yaw=0.0, name="DEPOT")
CHARGER = Destination(x=-2.5, y=1.2, yaw=3.14, name="CHARGER_1")


def ref(url: str, model: str) -> RobotRef:
    return RobotRef(
        id=uuid.uuid4(),
        name=f"fake-{model.lower()}",
        model=model,  # type: ignore[arg-type]
        namespace=None,
        base_url=url,
        cloud_token=None,
        charging_destination=CHARGER,
    )


@pytest.fixture
async def gw() -> AsyncIterator[TactileRestGateway]:
    for url in URLS:
        async with httpx.AsyncClient() as c:
            (await c.post(f"{_checked(url)}/debug/reset")).raise_for_status()
    gateway = TactileRestGateway(_settings(), mode="fake")
    yield gateway
    await gateway.aclose()
    for url in URLS:
        async with httpx.AsyncClient() as c:
            await c.post(f"{_checked(url)}/debug/reset")


async def test_status_mission_busy_stop_and_say_on_a_fake_tr3(gw: TactileRestGateway) -> None:
    tr3 = ref(URLS[0], "TR3")

    idle = await gw.get_status(tr3)
    assert idle.occupied is False and idle.healthy and idle.last_mission_type is None

    await gw.execute_mission(tr3, [B1, DEPOT], "delivery")
    running = await gw.get_status(tr3)
    assert running.occupied is True
    assert [d.name for d in running.current_mission_destinations] == ["B1_ENTRANCE", "DEPOT"]
    assert running.loop_mission is False

    with pytest.raises(RobotRejected) as err:
        await gw.execute_mission(tr3, [B1, DEPOT], "delivery")
    assert err.value.status_code == 409

    await gw.say(tr3, "Test message")
    await gw.stop_mission(tr3)
    stopped = await gw.get_status(tr3)
    assert stopped.occupied is False and stopped.last_mission_aborted is True


async def test_access_code_mission_on_the_fake_tr4(gw: TactileRestGateway) -> None:
    tr4 = ref(URLS[1], "TR4")

    await gw.execute_mission(tr4, [B1, DEPOT], "delivery", access_code="482913")

    async with httpx.AsyncClient() as c:
        state = (await c.get(f"{_checked(URLS[1])}/debug/state")).json()
    assert state["access_code_set"] is True


async def test_destination_listing_from_the_fake_robot(gw: TactileRestGateway) -> None:
    names = {d.name for d in await gw.list_destinations(ref(URLS[0], "TR3"))}
    assert {"DEPOT", "B1_ENTRANCE", "CHARGER_1"} <= names
