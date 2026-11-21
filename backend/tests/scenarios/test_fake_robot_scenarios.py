"""Scenarios on a docker fake robot: dispatch, telemetry, failures, admin stop.

Opt-in: `FAKE_ROBOT_URLS=http://localhost:18081,http://localhost:18083 uv run pytest
tests/scenarios`. Only the first (a fake TR3) is used. Its background clock is frozen and the
test moves robot time with `/debug/step` and our clock by the same amount, so every step is
deterministic. Never a real robot: fake mode refuses hosts outside FAKE_ROBOT_HOSTS.
"""

import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.factory import get_robot_gateway
from app.adapters.robots.tactile_rest import TactileRestGateway
from app.core.clock import FixedClock
from app.core.config import Settings
from app.modules.customers.models import Building
from app.modules.fleet import handlers as fleet_handlers
from app.modules.fleet import service as fleet_service
from app.modules.fleet.dispatch import dispatch_mission
from app.modules.fleet.interpret import Rules
from app.modules.fleet.models import Mission, MissionStop, Robot, RobotDestination
from app.modules.fleet.schemas import (
    AbortReason,
    MissionState,
    MissionType,
    RobotModel,
    RobotState,
    Shelf,
    StopOutcome,
)
from app.modules.fleet.service import PlannedStop
from app.modules.fleet.telemetry import Telemetry
from app.modules.identity.schemas import Role
from app.modules.parcels.models import Parcel
from app.modules.parcels.schemas import ParcelState
from app.modules.planning.validation import Limits
from app.seed import seed_campus
from app.workers.dispatcher import Dispatcher, SessionFactory
from tests.factories import headers_for, make_user
from tests.modules.notifications.helpers import drain, outbox_rows, parcel_at_depot

URLS = [u for u in os.environ.get("FAKE_ROBOT_URLS", "").split(",") if u]
pytestmark = pytest.mark.skipif(not URLS, reason="FAKE_ROBOT_URLS not set (docker scenarios)")
LOCAL_FAKE_HOSTS = "fake-robot-1,fake-robot-2,fake-robot-3,localhost,127.0.0.1"
RULES = Rules(offline_after_s=15, give_up_s=120, dispatch_resolve_s=30)


def _settings() -> Settings:
    return Settings(_env_file=None, fake_robot_hosts=LOCAL_FAKE_HOSTS)  # type: ignore[call-arg]


def _url() -> str:
    url = URLS[0]
    assert (urlsplit(url).hostname or "") in _settings().fake_robot_host_set
    return url


class Scene:
    def __init__(
        self,
        session: AsyncSession,
        sessions: SessionFactory,
        dispatcher: Dispatcher,
        clock: FixedClock,
        gateway: TactileRestGateway,
        robot_id: uuid.UUID,
    ) -> None:
        self.session, self.sessions, self.dispatcher, self.clock = (
            session,
            sessions,
            dispatcher,
            clock,
        )
        self.gateway, self.robot_id = gateway, robot_id
        self.telemetry = Telemetry(sessions=sessions, gateway=gateway, rules=RULES)
        self.debug = httpx.AsyncClient(base_url=_url(), timeout=5)

    async def step(self, seconds: float) -> None:
        """Robot time and our clock move together."""
        (await self.debug.post("/debug/step", params={"seconds": seconds})).raise_for_status()
        self.clock.advance(timedelta(seconds=seconds))

    async def poll(self) -> None:
        await self.telemetry.poll(self.robot_id)
        await drain(self.dispatcher)

    async def tick(self, seconds: float) -> None:
        await self.step(seconds)
        await self.poll()

    async def plan(self, parcel_id: str) -> uuid.UUID:
        robot = await self.session.get(Robot, self.robot_id)
        b1 = await self.session.scalar(
            select(RobotDestination).where(RobotDestination.name == "B1_ENTRANCE")
        )
        assert robot is not None and b1 is not None
        mission = await fleet_service.plan_mission(
            self.session,
            robot,
            MissionType.delivery,
            [PlannedStop(b1.id, Shelf.top, [uuid.UUID(parcel_id)])],
        )
        await self.session.commit()
        return mission.id

    async def dispatch(self, mission_id: uuid.UUID) -> None:
        limits = Limits(charge_via_parking=True)
        result = await dispatch_mission(self.sessions, self.gateway, mission_id, limits)
        assert result.outcome == "dispatched", result
        await drain(self.dispatcher)

    async def mission(self, mission_id: uuid.UUID) -> Mission:
        self.session.expire_all()
        mission = await self.session.get(Mission, mission_id)
        assert mission is not None
        return mission

    async def robot(self) -> Robot:
        self.session.expire_all()
        robot = await self.session.get(Robot, self.robot_id)
        assert robot is not None
        return robot

    async def parcel(self, parcel_id: str) -> ParcelState:
        self.session.expire_all()
        state = await self.session.scalar(
            select(Parcel.state).where(Parcel.id == uuid.UUID(parcel_id))
        )
        assert state is not None
        return state

    async def until_back(self, parcel_id: str, limit_s: float = 400) -> bool:
        """Advance until the parcel is AT_DEPOT again (the robot returned with it)."""
        waited = 0.0
        while waited < limit_s:
            await self.tick(20)
            waited += 20
            if await self.parcel(parcel_id) is ParcelState.AT_DEPOT:
                return True
        return False

    async def fake(self, path: str, **params: Any) -> Any:
        res = await self.debug.post(path, params=params)
        res.raise_for_status()
        return res.json()

    async def state(self) -> dict[str, Any]:
        result: dict[str, Any] = (await self.debug.get("/debug/state")).json()
        return result


@pytest.fixture
async def scene(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    dispatcher: Dispatcher,
    clock: FixedClock,
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Scene]:
    gateway = TactileRestGateway(_settings(), mode="fake")
    app.dependency_overrides[get_robot_gateway] = lambda: gateway
    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: gateway)
    await seed_campus(db_session)
    depot = await db_session.scalar(
        select(RobotDestination).where(RobotDestination.name == "DEPOT")
    )
    charger = await db_session.scalar(
        select(RobotDestination).where(RobotDestination.name == "CHARGER_1")
    )
    assert depot is not None and charger is not None
    robot = Robot(
        name=f"scenario-{uuid.uuid4().hex[:6]}",
        model=RobotModel.TR3,
        namespace=None,
        base_url=_url(),
        open_shelves=3,
        locked_compartments=0,
        max_speed_mps=1.2,
        battery_capacity_wh=576,
        return_destination_id=depot.id,
        charging_destination_id=charger.id,
        state=RobotState.OFFLINE,
    )
    db_session.add(robot)
    await db_session.commit()
    s = Scene(db_session, worker_sessions, dispatcher, clock, gateway, robot.id)
    await s.fake("/debug/reset")
    await s.fake("/debug/time_scale", value=0)
    await s.fake("/debug/auto_tap", probability=0)
    await s.poll()
    assert (await s.robot()).state is RobotState.IDLE
    try:
        yield s
    finally:
        await s.fake("/debug/reset")
        await s.debug.aclose()
        await gateway.aclose()


async def _parcel_for_b1(client: AsyncClient, session: AsyncSession) -> str:
    b1 = await session.scalar(select(Building).where(Building.name.startswith("B1")))
    customer = await make_user(session, building=b1)
    parcel_id, _, _ = await parcel_at_depot(
        client, session, customer, code=f"SC-{uuid.uuid4().hex[:6]}"
    )
    return parcel_id


async def test_a_mission_runs_to_completion_on_the_fake_robot(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_for_b1(client, db_session)
    mission_id = await scene.plan(parcel)
    await scene.dispatch(mission_id)
    assert (await scene.state())["missions_received"] == 1

    await scene.tick(2)
    assert (await scene.mission(mission_id)).state is MissionState.IN_PROGRESS
    assert await scene.parcel(parcel) is ParcelState.OUT_FOR_DELIVERY
    await scene.tick(50)  # B1 is ~39.6 m away at 0.8 m/s: waiting there now
    stop = await db_session.scalar(
        select(MissionStop).where(MissionStop.mission_id == mission_id, MissionStop.seq == 1)
    )
    assert stop is not None and stop.arrived_at is not None
    stop_id = stop.id
    assert (await scene.fake("/debug/tap"))["tapped"] is True
    await scene.tick(1)
    await scene.tick(60)  # back at the depot

    mission = await scene.mission(mission_id)
    assert mission.state is MissionState.COMPLETED
    db_session.expire_all()
    stop = await db_session.get(MissionStop, stop_id)
    assert stop is not None and stop.outcome is StopOutcome.CONFIRMED
    assert await scene.parcel(parcel) is ParcelState.DELIVERED
    assert (await scene.robot()).state is RobotState.IDLE
    assert (await scene.state())["missions_received"] == 1  # never resent


async def test_a_robot_that_goes_offline_mid_mission(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_for_b1(client, db_session)
    mission_id = await scene.plan(parcel)
    await scene.dispatch(mission_id)
    await scene.tick(2)
    await scene.fake("/debug/offline", seconds=600)

    await scene.tick(16)
    assert (await scene.robot()).state is RobotState.OFFLINE
    await scene.tick(121)

    mission = await scene.mission(mission_id)
    assert (mission.state, mission.aborted_reason) == (
        MissionState.ABORTED,
        AbortReason.robot_offline,
    )
    assert await scene.parcel(parcel) is ParcelState.FAILED  # still on the robot
    codes = [a.payload["code"] for a in await outbox_rows(db_session, "AdminAlertRaised")]
    assert {"robot_offline", "mission_aborted"} <= set(codes)
    await scene.fake("/debug/online")
    await scene.tick(2)
    assert (await scene.robot()).state is not RobotState.OFFLINE
    # The robot finishes its route on its own and comes back: so does the parcel.
    assert await scene.until_back(parcel)
    assert (await scene.state())["missions_received"] == 1


async def test_a_robot_error_during_a_mission(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_for_b1(client, db_session)
    mission_id = await scene.plan(parcel)
    await scene.dispatch(mission_id)
    await scene.tick(2)
    await scene.fake("/debug/fail", message="Lidar blocked at 10.1.2.3")

    await scene.tick(2)
    robot = await scene.robot()
    assert robot.state is RobotState.ERROR
    assert robot.health is not None and "10.1.2.3" not in robot.health["error_message"]
    await scene.tick(121)

    mission = await scene.mission(mission_id)
    assert mission.aborted_reason is AbortReason.robot_error
    assert await scene.parcel(parcel) is ParcelState.FAILED
    await scene.fake("/debug/recover")
    assert await scene.until_back(parcel)


async def test_battery_low_on_an_idle_robot(scene: Scene, db_session: AsyncSession) -> None:
    await scene.fake("/debug/battery", pct=12)

    await scene.tick(2)
    await scene.tick(2)

    assert len(await outbox_rows(db_session, "BatteryLow")) == 1
    codes = [a.payload["code"] for a in await outbox_rows(db_session, "AdminAlertRaised")]
    assert "battery_low" in codes


async def test_an_admin_stops_the_robot_during_a_mission(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    parcel = await _parcel_for_b1(client, db_session)
    mission_id = await scene.plan(parcel)
    await scene.dispatch(mission_id)
    await scene.tick(10)
    admin = await headers_for(client, await make_user(db_session, Role.admin))

    res = await client.post(f"/api/v1/admin/robots/{scene.robot_id}/stop", headers=admin)
    assert res.status_code == 200 and res.json()["had_active_mission"] is True
    await scene.tick(2)

    mission = await scene.mission(mission_id)
    assert mission.aborted_reason is AbortReason.stopped_by_admin
    # The robot stays where it stopped, parcel on board: FAILED until it is back at the depot.
    assert await scene.parcel(parcel) is ParcelState.FAILED
    status = (await scene.state())["status"]
    assert status["last_mission_aborted"] is True and status["occupied"] is False


async def test_a_stranded_dispatching_mission_is_resolved_without_resending(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    # Claimed, but the worker "crashed" before sending: the robot never got it.
    parcel = await _parcel_for_b1(client, db_session)
    mission_id = await scene.plan(parcel)
    mission = await scene.mission(mission_id)
    mission.state = MissionState.DISPATCHING
    mission.dispatch_claimed_at = scene.clock.now()
    mission.dispatch_uncertain = True
    await db_session.commit()

    await scene.tick(10)
    assert (await scene.mission(mission_id)).state is MissionState.DISPATCHING
    await scene.tick(25)

    mission = await scene.mission(mission_id)
    assert (mission.state, mission.aborted_reason) == (
        MissionState.ABORTED,
        AbortReason.dispatch_failed,
    )
    assert await scene.parcel(parcel) is ParcelState.AT_DEPOT
    assert (await scene.state())["missions_received"] == 0  # never sent, never resent


async def test_a_stranded_dispatch_the_robot_did_get_is_confirmed(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    # Sent, but the answer was lost: the robot runs it. Sent here straight through the gateway,
    # bypassing dispatch/validation on purpose; fake mode only (FAKE_ROBOT_HOSTS).
    assert scene.gateway.mode == "fake"
    parcel = await _parcel_for_b1(client, db_session)
    mission_id = await scene.plan(parcel)
    mission = await scene.mission(mission_id)
    mission.state = MissionState.DISPATCHING
    mission.dispatch_claimed_at = scene.clock.now()
    mission.dispatch_uncertain = True
    await db_session.commit()
    robot = await scene.robot()
    stops = await db_session.scalars(
        select(RobotDestination.name)
        .join(MissionStop, MissionStop.destination_id == RobotDestination.id)
        .where(MissionStop.mission_id == mission_id)
        .order_by(MissionStop.seq)
    )
    names = list(stops)
    points = {
        d.name: d
        for d in await scene.gateway.list_destinations(
            await fleet_service.robot_ref(db_session, robot)
        )
    }
    await scene.gateway.execute_mission(
        await fleet_service.robot_ref(db_session, robot), [points[n] for n in names], "delivery"
    )

    await scene.tick(2)

    mission = await scene.mission(mission_id)
    assert mission.state is MissionState.IN_PROGRESS and mission.dispatch_uncertain is False
    assert await scene.parcel(parcel) is ParcelState.OUT_FOR_DELIVERY
    assert (await scene.state())["missions_received"] == 1


# ---------- rosbridge (P5): subscribe only, extra evidence, polling fallback ----------


async def _with_rosbridge(scene: Scene, db_session: AsyncSession) -> Any:
    import asyncio

    from app.adapters.robots.tactile_rosbridge import RosbridgeHub

    namespace = (await scene.state())["rosbridge"]["namespace"]
    robot = await scene.robot()
    robot.namespace = namespace
    await db_session.commit()
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        fake_robot_hosts=LOCAL_FAKE_HOSTS,
        rosbridge_enabled=True,
        rosbridge_stale_seconds=5,
    )
    hub = RosbridgeHub(settings, now=scene.clock.now)
    scene.telemetry.ros = hub
    scene.telemetry.rules = replace(RULES, ros_taps_confirm=settings.rosbridge_taps_confirm)
    await scene.poll()  # starts the link
    for _ in range(100):
        if len((await scene.state())["rosbridge"]["subscriptions"]) == 3:
            break
        await asyncio.sleep(0.1)
    assert sorted((await scene.state())["rosbridge"]["subscriptions"]) == [
        f"/{namespace}/battery_state",
        f"/{namespace}/input_at_waypoint/input",
        f"/{namespace}/odom",
    ]
    return hub


async def test_a_tap_on_rosbridge_delivers_when_polling_saw_too_little(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    import asyncio

    hub = await _with_rosbridge(scene, db_session)
    forbidden_before = (await scene.state())["rosbridge"]["forbidden_total"]
    try:
        parcel = await _parcel_for_b1(client, db_session)
        mission_id = await scene.plan(parcel)
        await scene.dispatch(mission_id)
        await scene.tick(2)
        await scene.tick(50)  # waiting at B1
        scene.clock.advance(timedelta(seconds=6))  # the customer comes (past the tap grace)
        assert (await scene.fake("/debug/tap"))["tapped"] is True
        await scene.step(1)  # the robot leaves at once
        await asyncio.sleep(0.5)  # the input message arrives on rosbridge
        # Our next poll comes late: by the countdown alone this would be a timeout.
        scene.clock.advance(timedelta(seconds=120))
        await scene.poll()
        await scene.tick(60)  # back at the depot

        stops = (
            await db_session.scalars(
                select(MissionStop.outcome).where(
                    MissionStop.mission_id == mission_id, MissionStop.seq == 1
                )
            )
        ).all()
        assert stops == [StopOutcome.CONFIRMED]
        assert await scene.parcel(parcel) is ParcelState.DELIVERED
        assert (await scene.state())["rosbridge"]["forbidden_total"] == forbidden_before
    finally:
        hub.close()


async def test_a_tap_replayed_on_reconnect_never_delivers_b8(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    import asyncio

    hub = await _with_rosbridge(scene, db_session)
    try:
        parcel = await _parcel_for_b1(client, db_session)
        mission_id = await scene.plan(parcel)
        await scene.dispatch(mission_id)
        await scene.tick(2)
        await scene.tick(50)  # waiting at B1; nobody will come
        scene.clock.advance(timedelta(seconds=1))
        # The socket drops and comes back; the latched topic replays an old tap.
        await scene.fake("/debug/rosbridge", mode="down", replay_tap=True)
        for _ in range(50):
            if (await scene.state())["rosbridge"]["clients"] == 0:
                break
            await asyncio.sleep(0.1)
        await scene.fake("/debug/rosbridge", mode="up", replay_tap=True)
        for _ in range(150):
            if (await scene.state())["rosbridge"]["published"].get(
                "input_at_waypoint/input", 0
            ) and len((await scene.state())["rosbridge"]["subscriptions"]) == 3:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)
        await scene.tick(60)  # the countdown runs out, the robot leaves
        await scene.tick(60)  # back at the depot

        outcome = await db_session.scalar(
            select(MissionStop.outcome).where(
                MissionStop.mission_id == mission_id, MissionStop.seq == 1
            )
        )
        assert outcome is StopOutcome.TIMED_OUT
        assert await scene.parcel(parcel) is not ParcelState.DELIVERED
    finally:
        hub.close()


async def test_rosbridge_down_or_silent_falls_back_to_polling(
    scene: Scene, client: AsyncClient, db_session: AsyncSession
) -> None:
    import asyncio

    hub = await _with_rosbridge(scene, db_session)
    forbidden_before = (await scene.state())["rosbridge"]["forbidden_total"]
    robot_ref = await fleet_service.robot_ref(db_session, await scene.robot())
    try:
        for _ in range(50):
            if hub.reading(robot_ref, scene.clock.now()).charging is not None:  # type: ignore[union-attr]
                break
            await asyncio.sleep(0.1)
        assert hub.reading(robot_ref, scene.clock.now()).connected is True  # type: ignore[union-attr]

        await scene.fake("/debug/rosbridge", mode="silent")
        scene.clock.advance(timedelta(seconds=6))  # past ROSBRIDGE_STALE_SECONDS
        silent = hub.reading(robot_ref, scene.clock.now())
        assert silent is not None and (silent.connected, silent.charging) == (True, None)

        await scene.fake("/debug/rosbridge", mode="down")
        for _ in range(50):
            if not hub.reading(robot_ref, scene.clock.now()).connected:  # type: ignore[union-attr]
                break
            await asyncio.sleep(0.1)
        assert hub.reading(robot_ref, scene.clock.now()).connected is False  # type: ignore[union-attr]

        # Polling alone still runs a delivery (nobody comes: the countdown decides).
        parcel = await _parcel_for_b1(client, db_session)
        mission_id = await scene.plan(parcel)
        await scene.dispatch(mission_id)
        await scene.tick(2)
        assert (await scene.mission(mission_id)).state is MissionState.IN_PROGRESS

        await scene.fake("/debug/rosbridge", mode="up")
        for _ in range(100):  # roslibpy reconnects and subscribes again by itself
            if len((await scene.state())["rosbridge"]["subscriptions"]) == 3:
                break
            await asyncio.sleep(0.1)
        assert len((await scene.state())["rosbridge"]["subscriptions"]) == 3
        assert (await scene.state())["rosbridge"]["forbidden_total"] == forbidden_before
    finally:
        hub.close()


# ---------- charging flow (P5, B3: allowed on fake robots) ----------


async def test_charge_then_home_on_the_fake_robot_with_rosbridge(
    scene: Scene, client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    import asyncio

    from app.modules.fleet.events import ChargingCompleted

    hub = await _with_rosbridge(scene, db_session)
    try:
        await scene.fake("/debug/battery", pct=40)
        await scene.poll()
        robot = await scene.robot()
        charger_id, home_id = robot.charging_destination_id, robot.return_destination_id
        assert charger_id is not None and home_id is not None
        to_charger = await fleet_service.plan_mission(
            db_session, robot, MissionType.parking, [PlannedStop(charger_id, None, [])]
        )
        to_charger_id = to_charger.id
        await db_session.commit()
        await scene.dispatch(to_charger_id)  # through RobotGateway.go_charge
        assert (await scene.state())["status"]["last_mission_type"] == "parking"

        await scene.tick(2)
        await scene.tick(10)  # docked
        await asyncio.sleep(1.2)  # battery_state (charging) arrives on rosbridge
        await scene.tick(2)
        assert (await scene.mission(to_charger_id)).state is MissionState.COMPLETED
        assert (await scene.robot()).state is RobotState.CHARGING

        await scene.step(3600)  # full
        await asyncio.sleep(1.2)
        await scene.poll()
        assert (await scene.robot()).state is RobotState.IDLE
        assert await outbox_rows(db_session, ChargingCompleted.__name__)

        robot = await scene.robot()
        home = await fleet_service.plan_mission(
            db_session, robot, MissionType.parking, [PlannedStop(home_id, None, [])]
        )
        home_mission_id = home.id
        await db_session.commit()
        await scene.dispatch(home_mission_id)
        assert (await scene.robot()).state is RobotState.RETURNING
        await scene.tick(2)
        await scene.tick(10)
        assert (await scene.mission(home_mission_id)).state is MissionState.COMPLETED
        assert (await scene.robot()).state is RobotState.IDLE
        assert (await scene.state())["missions_received"] == 2
        assert (await scene.state())["rosbridge"]["forbidden_total"] == 0
    finally:
        hub.close()
