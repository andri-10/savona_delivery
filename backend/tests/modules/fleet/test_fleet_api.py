"""Admin fleet endpoints and the robot/mission events on the live streams."""

import uuid
from datetime import timedelta

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotRejected, RobotUnavailable
from app.adapters.robots.factory import get_robot_gateway
from app.core.clock import FixedClock
from app.modules.fleet.dispatch import dispatch_mission
from app.modules.fleet.models import Mission, RobotSample
from app.modules.fleet.schemas import MissionState, RobotState
from app.modules.fleet.telemetry import Telemetry
from app.modules.identity.schemas import Role
from app.workers.dispatcher import Dispatcher, SessionFactory
from tests.factories import headers_for, make_robot, make_user
from tests.modules.fleet.test_dispatch import LIMITS, FakeGateway, delivery_mission
from tests.modules.fleet.test_interpret import status
from tests.modules.fleet.test_telemetry import RULES
from tests.modules.notifications.helpers import drain, open_stream

ROBOTS = "/api/v1/admin/robots"
MISSIONS = "/api/v1/admin/missions"


class StopRecorder(FakeGateway):
    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.stops: list[str] = []
        self.said: list[str] = []
        self.error = error

    async def stop_mission(self, robot):  # type: ignore[no-untyped-def,override]
        self.stops.append(robot.name)
        if self.error:
            raise self.error

    async def say(self, robot, message):  # type: ignore[no-untyped-def,override]
        self.said.append(message)
        if self.error:
            raise self.error


@pytest.fixture
def gateway(app: FastAPI) -> StopRecorder:
    gw = StopRecorder()
    app.dependency_overrides[get_robot_gateway] = lambda: gw
    return gw


@pytest.fixture
async def admin(client: AsyncClient, db_session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(db_session, Role.admin))


# ---------- robots ----------


async def test_robot_list_and_detail_never_show_addresses(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    robot = await make_robot(db_session, base_url="http://fake-robot-2:18080")

    listing = await client.get(ROBOTS, headers=admin)
    detail = await client.get(f"{ROBOTS}/{robot.id}", headers=admin)

    assert listing.status_code == detail.status_code == 200
    assert robot.name in [r["name"] for r in listing.json()["items"]]
    body = detail.json()
    assert body["state"] == "IDLE"
    assert body["return_destination_name"] and body["charging_destination_name"]
    assert body["current_mission"] is None and body["route"] == []
    assert "fake-robot-2" not in listing.text + detail.text
    assert "base_url" not in detail.text and "namespace" not in detail.text


async def test_robot_detail_shows_the_current_mission_route_and_health(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    worker_sessions: SessionFactory,
    clock: FixedClock,
) -> None:
    mission_id, robot, stop_name = await delivery_mission(client, db_session)
    robot_id = robot.id
    await dispatch_mission(worker_sessions, FakeGateway(), mission_id, LIMITS)
    telemetry = Telemetry(sessions=worker_sessions, gateway=FakeGateway(), rules=RULES)
    await telemetry.apply(robot_id, status(navigation_is_fine=False), clock.now())

    body = (await client.get(f"{ROBOTS}/{robot_id}", headers=admin)).json()

    assert body["current_mission_id"] == str(mission_id)
    assert body["current_mission"]["stop_count"] == 1
    assert body["route"][0]["name"] == stop_name
    assert body["health"]["navigation_ok"] is False
    assert body["state"] == "ERROR"


async def test_telemetry_history_for_charts(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], clock: FixedClock
) -> None:
    robot = await make_robot(db_session)
    for minutes in (90, 50, 10):
        db_session.add(
            RobotSample(
                robot_id=robot.id,
                ts=clock.now() - timedelta(minutes=minutes),
                battery_pct=80,
                state=RobotState.IDLE,
            )
        )
    await db_session.commit()

    last_hour = (await client.get(f"{ROBOTS}/{robot.id}/telemetry", headers=admin)).json()
    two_hours = await client.get(
        f"{ROBOTS}/{robot.id}/telemetry",
        headers=admin,
        params={"from": (clock.now() - timedelta(hours=2)).isoformat()},
    )
    too_long = await client.get(
        f"{ROBOTS}/{robot.id}/telemetry",
        headers=admin,
        params={"from": (clock.now() - timedelta(days=8)).isoformat()},
    )

    assert len(last_hour["samples"]) == 2
    assert len(two_hours.json()["samples"]) == 3
    assert set(last_hour) == {"robot_id", "from", "to", "samples"}
    assert too_long.status_code == 422


async def test_unknown_robots_are_404(client: AsyncClient, admin: dict[str, str]) -> None:
    unknown = uuid.uuid4()
    for path in (f"{ROBOTS}/{unknown}", f"{ROBOTS}/{unknown}/telemetry", f"{MISSIONS}/{unknown}"):
        assert (await client.get(path, headers=admin)).status_code == 404


async def test_fleet_endpoints_are_admin_only(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await headers_for(client, await make_user(db_session))
    for path in (ROBOTS, MISSIONS):
        assert (await client.get(path, headers=customer)).status_code == 403


# ---------- stop and say ----------


async def test_stop_is_forwarded_even_when_our_records_show_no_mission(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], gateway: StopRecorder
) -> None:
    robot = await make_robot(db_session)

    res = await client.post(f"{ROBOTS}/{robot.id}/stop", headers=admin)

    assert res.status_code == 200
    assert res.json()["had_active_mission"] is False
    assert gateway.stops == [robot.name]


async def test_stop_during_a_mission_marks_it_and_telemetry_aborts_it(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    gateway: StopRecorder,
    worker_sessions: SessionFactory,
    dispatcher: Dispatcher,
    clock: FixedClock,
) -> None:
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    await dispatch_mission(worker_sessions, FakeGateway(), mission_id, LIMITS)

    res = await client.post(f"{ROBOTS}/{robot_id}/stop", headers=admin)
    assert res.status_code == 200 and res.json()["had_active_mission"] is True
    db_session.expire_all()
    mission = await db_session.get(Mission, mission_id)
    assert mission is not None and mission.stop_requested_at is not None
    assert mission.state is MissionState.DISPATCHED  # telemetry decides, not the stop call

    telemetry = Telemetry(sessions=worker_sessions, gateway=FakeGateway(), rules=RULES)
    clock.advance(timedelta(seconds=2))
    await telemetry.apply(robot_id, status(), clock.now())  # robot idle: stopped
    await drain(dispatcher)
    db_session.expire_all()
    mission = await db_session.get(Mission, mission_id)
    assert mission is not None
    assert (
        mission.state.value,
        mission.aborted_reason.value if mission.aborted_reason else None,
    ) == (
        "ABORTED",
        "stopped_by_admin",
    )


@pytest.mark.parametrize(
    "error", [RobotUnavailable("timeout", maybe_sent=True), RobotRejected(409)]
)
async def test_a_stop_the_robot_does_not_acknowledge_is_502_and_never_retried(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    app: FastAPI,
    error: Exception,
) -> None:
    gw = StopRecorder(error)
    app.dependency_overrides[get_robot_gateway] = lambda: gw
    robot = await make_robot(db_session)

    res = await client.post(f"{ROBOTS}/{robot.id}/stop", headers=admin)

    assert res.status_code == 502
    assert res.json()["code"] == "robot_unreachable"
    assert len(gw.stops) == 1


async def test_say_is_sent_once_and_failures_are_502(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], app: FastAPI
) -> None:
    robot = await make_robot(db_session)
    ok = StopRecorder()
    app.dependency_overrides[get_robot_gateway] = lambda: ok
    res = await client.post(f"{ROBOTS}/{robot.id}/say", headers=admin, json={"message": "Ciao!"})
    assert res.status_code == 202 and res.json()["action"] == "say"
    assert ok.said == ["Ciao!"]

    failing = StopRecorder(RobotUnavailable("timeout", maybe_sent=True))
    app.dependency_overrides[get_robot_gateway] = lambda: failing
    res = await client.post(f"{ROBOTS}/{robot.id}/say", headers=admin, json={"message": "Again"})
    assert res.status_code == 502
    assert failing.said == ["Again"]


async def test_charge_plans_one_parking_mission_that_dispatch_sends_through_go_charge(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    gateway: StopRecorder,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.fleet import handlers as fleet_handlers

    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: gateway)
    robot = await make_robot(db_session)
    robot_id, robot_name = robot.id, robot.name

    res = await client.post(f"{ROBOTS}/{robot_id}/charge", headers=admin)
    again = await client.post(f"{ROBOTS}/{robot_id}/charge", headers=admin)

    assert res.status_code == 202 and res.json()["action"] == "charge"
    assert again.status_code == 409 and again.json()["code"] == "robot_busy"
    assert gateway.sent == []  # the API never calls the robot itself
    await drain(dispatcher)
    assert gateway.charged == [robot_name]
    db_session.expire_all()
    missions = (await db_session.scalars(select(Mission).where(Mission.robot_id == robot_id))).all()
    assert [(m.type.value, m.state) for m in missions] == [("parking", MissionState.DISPATCHED)]


@pytest.mark.parametrize(
    ("state", "on_hold", "code"),
    [
        (RobotState.OFFLINE, False, "robot_offline"),
        (RobotState.ERROR, False, "robot_unhealthy"),
        (RobotState.CHARGING, False, "robot_busy"),
        (RobotState.DELIVERING, False, "robot_busy"),
    ],
)
@pytest.mark.parametrize("action", ["charge", "home"])
async def test_charge_and_home_refuse_robots_that_cannot_go(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    gateway: StopRecorder,
    state: RobotState,
    on_hold: bool,
    code: str,
    action: str,
) -> None:
    robot = await make_robot(db_session, state=state)
    robot.on_hold = on_hold
    robot.x, robot.y = 50.0, 50.0  # away from its depot
    await db_session.commit()

    res = await client.post(f"{ROBOTS}/{robot.id}/{action}", headers=admin)

    assert res.status_code == 409 and res.json()["code"] == code
    assert gateway.sent == []


async def test_charge_refuses_a_held_robot_but_send_home_takes_it_home_still_held(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    gateway: StopRecorder,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P6C: after an admin stop the robot is held somewhere on campus; the admin sends it home
    without releasing it, so planning still cannot give it a trip."""
    from app.modules.fleet import handlers as fleet_handlers
    from app.modules.fleet.models import Robot

    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: gateway)
    robot = await make_robot(db_session)
    robot.on_hold, robot.hold_reason = True, "stopped_by_admin"
    robot.x, robot.y = 50.0, 50.0  # left on campus by the stop
    await db_session.commit()
    robot_id, robot_name = robot.id, robot.name

    charge = await client.post(f"{ROBOTS}/{robot_id}/charge", headers=admin)
    home = await client.post(f"{ROBOTS}/{robot_id}/home", headers=admin)

    assert (charge.status_code, charge.json()["code"]) == (409, "robot_on_hold")
    assert home.status_code == 202
    await drain(dispatcher)
    assert [(name, kind) for name, _, kind, _ in gateway.sent] == [(robot_name, "parking")]
    db_session.expire_all()
    held = await db_session.get(Robot, robot_id)
    assert held is not None and held.on_hold and held.hold_reason == "stopped_by_admin"


async def test_send_home_refuses_a_robot_that_may_still_carry_unsent_parcels(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], gateway: StopRecorder
) -> None:
    robot = await make_robot(db_session)
    robot.on_hold, robot.hold_reason = True, "loaded, not sent: unload"
    robot.x, robot.y = 50.0, 50.0
    await db_session.commit()

    res = await client.post(f"{ROBOTS}/{robot.id}/home", headers=admin)

    assert (res.status_code, res.json()["code"]) == (409, "robot_loaded")
    assert gateway.sent == []


async def test_send_home_of_a_held_robot_still_needs_a_healthy_idle_robot(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], gateway: StopRecorder
) -> None:
    for state, code in (
        (RobotState.ERROR, "robot_unhealthy"),
        (RobotState.OFFLINE, "robot_offline"),
    ):
        robot = await make_robot(db_session, state=state)
        robot.on_hold = True
        robot.x, robot.y = 50.0, 50.0
        await db_session.commit()
        res = await client.post(f"{ROBOTS}/{robot.id}/home", headers=admin)
        assert (res.status_code, res.json()["code"]) == (409, code)
    assert gateway.sent == []


async def test_charge_on_real_robots_waits_for_b3(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    gateway: StopRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import get_settings
    from app.modules.fleet import actions

    lan = get_settings().model_copy(update={"robot_mode": "lan"})
    monkeypatch.setattr(actions, "get_settings", lambda: lan)
    robot = await make_robot(db_session)
    robot.x, robot.y = 50.0, 50.0
    await db_session.commit()
    robot_id = robot.id

    for action in ("charge", "home"):
        res = await client.post(f"{ROBOTS}/{robot_id}/{action}", headers=admin)
        assert res.status_code == 409 and res.json()["code"] == "not_supported"
    assert (await db_session.scalars(select(Mission))).all() == []


@pytest.mark.parametrize("action", ["charge", "home"])
async def test_charge_and_home_of_an_unknown_robot_is_404(
    client: AsyncClient, admin: dict[str, str], gateway: StopRecorder, action: str
) -> None:
    res = await client.post(f"{ROBOTS}/{uuid.uuid4()}/{action}", headers=admin)
    assert res.status_code == 404


async def test_send_home_plans_one_parking_mission_that_dispatch_sends_once(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    gateway: StopRecorder,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.fleet import handlers as fleet_handlers
    from app.modules.fleet.models import RobotDestination

    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: gateway)
    robot = await make_robot(db_session)
    robot.x, robot.y = 50.0, 50.0  # left on campus (e.g. after a stop)
    await db_session.commit()
    robot_id, robot_name = robot.id, robot.name
    home = await db_session.get(RobotDestination, robot.return_destination_id)
    assert home is not None
    home_name = home.name

    res = await client.post(f"{ROBOTS}/{robot_id}/home", headers=admin)
    again = await client.post(f"{ROBOTS}/{robot_id}/home", headers=admin)

    assert res.status_code == 202 and res.json()["action"] == "home"
    assert again.status_code == 409 and again.json()["code"] == "robot_busy"
    assert gateway.sent == []  # the API never calls the robot itself
    await drain(dispatcher)
    # Validated and sent once, as a parking mission to the return point (not go_charge).
    assert gateway.sent == [(robot_name, [home_name], "parking", None)]
    assert gateway.charged == []
    db_session.expire_all()
    missions = (await db_session.scalars(select(Mission).where(Mission.robot_id == robot_id))).all()
    assert [(m.type.value, m.state) for m in missions] == [("parking", MissionState.DISPATCHED)]
    from app.modules.fleet.models import Robot

    state = await db_session.scalar(select(Robot.state).where(Robot.id == robot_id))
    assert state is RobotState.RETURNING


async def test_send_home_refuses_a_robot_already_home_or_without_one(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], gateway: StopRecorder
) -> None:
    at_home = await make_robot(db_session)
    at_home.x, at_home.y = 1.2, 2.0  # tests.factories puts destinations at (1, 2)
    homeless = await make_robot(db_session)
    homeless.return_destination_id = None
    homeless.x, homeless.y = 50.0, 50.0
    await db_session.commit()
    at_home_id, homeless_id = at_home.id, homeless.id

    res = await client.post(f"{ROBOTS}/{at_home_id}/home", headers=admin)
    assert res.status_code == 409 and res.json()["code"] == "robot_at_home"
    res = await client.post(f"{ROBOTS}/{homeless_id}/home", headers=admin)
    assert res.status_code == 409 and res.json()["code"] == "no_return_destination"
    assert (await db_session.scalars(select(Mission))).all() == []


# ---------- missions ----------


async def test_missions_list_and_detail_with_stops(
    client: AsyncClient,
    db_session: AsyncSession,
    admin: dict[str, str],
    worker_sessions: SessionFactory,
) -> None:
    mission_id, robot, stop_name = await delivery_mission(client, db_session)
    robot_id = robot.id
    await dispatch_mission(worker_sessions, FakeGateway(), mission_id, LIMITS)

    listing = await client.get(MISSIONS, headers=admin, params={"robot_id": str(robot_id)})
    filtered = await client.get(MISSIONS, headers=admin, params={"state": "COMPLETED"})
    detail = await client.get(f"{MISSIONS}/{mission_id}", headers=admin)

    (item,) = listing.json()["items"]
    assert (item["state"], item["stop_count"], item["parcel_count"]) == ("DISPATCHED", 1, 1)
    assert str(mission_id) not in filtered.text
    stops = detail.json()["stops"]
    assert [(s["seq"], s["is_return"], s["shelf"], s["outcome"]) for s in stops] == [
        (1, False, "top", "PENDING"),
        (2, True, None, None),
    ]
    assert stops[0]["destination_name"] == stop_name
    assert stops[0]["building_name"] is not None
    assert len(stops[0]["parcel_ids"]) == 1


# ---------- live streams ----------


async def test_admins_see_robot_and_mission_updates_live(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    dispatcher: Dispatcher,
    clock: FixedClock,
) -> None:
    admin_user = await make_user(db_session, Role.admin)
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    await dispatch_mission(worker_sessions, FakeGateway(), mission_id, LIMITS)
    await drain(dispatcher)

    events = await open_stream(client, admin_user, last_event_id=0)

    kinds = {e["event"] for e in events}
    assert {"robot.updated", "mission.updated"} <= kinds
    robots = [e["data"]["robot"] for e in events if e["event"] == "robot.updated"]
    assert robots[-1]["id"] == str(robot_id) and robots[-1]["state"] == "DELIVERING"
    missions = [e["data"]["mission"] for e in events if e["event"] == "mission.updated"]
    assert missions[-1]["id"] == str(mission_id)


async def test_customers_see_the_robot_only_while_it_carries_their_parcel(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    dispatcher: Dispatcher,
    clock: FixedClock,
) -> None:
    from sqlalchemy import select

    from app.modules.customers.models import Customer
    from app.modules.identity.models import User
    from app.modules.parcels.models import Parcel

    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    stranger = await make_user(db_session)
    await dispatch_mission(worker_sessions, FakeGateway(), mission_id, LIMITS)
    await drain(dispatcher)  # parcel OUT_FOR_DELIVERY
    telemetry = Telemetry(sessions=worker_sessions, gateway=FakeGateway(), rules=RULES)
    clock.advance(timedelta(seconds=2))
    await telemetry.apply(robot_id, status(x=5.0), clock.now())  # a position event
    await drain(dispatcher)
    owner = await db_session.scalar(
        select(User)
        .join(Customer, Customer.user_id == User.id)
        .join(Parcel, Parcel.customer_id == Customer.id)
        .where(Parcel.state == "OUT_FOR_DELIVERY")
    )
    assert owner is not None

    mine = await open_stream(client, owner, last_event_id=0)
    theirs = await open_stream(client, stranger, last_event_id=0)

    positions = [e["data"]["robot"] for e in mine if e["event"] == "robot.position"]
    assert positions and positions[-1]["robot_id"] == str(robot_id)
    assert not [e for e in theirs if e["event"] == "robot.position"]
    assert not [e for e in mine if e["event"] in ("robot.updated", "mission.updated")]


async def test_admins_hold_and_release_robots(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    robot = await make_robot(db_session)
    robot_id = robot.id

    held = await client.post(f"{ROBOTS}/{robot_id}/hold", headers=admin, json={"reason": "wheel"})
    detail = (await client.get(f"{ROBOTS}/{robot_id}", headers=admin)).json()
    assert held.status_code == 200 and held.json()["action"] == "hold"
    assert detail["on_hold"] is True and detail["hold_reason"] == "admin: wheel"

    released = await client.post(f"{ROBOTS}/{robot_id}/release", headers=admin)
    detail = (await client.get(f"{ROBOTS}/{robot_id}", headers=admin)).json()
    assert released.status_code == 200 and detail["on_hold"] is False
    assert (await client.post(f"{ROBOTS}/{uuid.uuid4()}/release", headers=admin)).status_code == 404


async def test_admins_confirm_a_planned_mission_is_loaded(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)

    res = await client.post(f"{MISSIONS}/{mission_id}/loaded", headers=admin)
    again = await client.post(f"{MISSIONS}/{mission_id}/loaded", headers=admin)

    assert res.status_code == again.status_code == 200
    assert res.json()["loaded_at"] is not None and res.json()["state"] == "PLANNED"
    assert again.json()["loaded_at"] == res.json()["loaded_at"]  # idempotent
    db_session.expire_all()
    mission = await db_session.get(Mission, mission_id)
    assert mission is not None
    mission.state = MissionState.ABORTED
    await db_session.commit()
    late = await client.post(f"{MISSIONS}/{mission_id}/loaded", headers=admin)
    assert late.status_code == 409 and late.json()["code"] == "mission_not_planned"


async def test_releasing_a_robot_asks_planning_to_run(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], dispatcher: Dispatcher
) -> None:
    """A robot released after a recovery should not wait for the periodic rescan."""
    from app.modules.planning.models import PlanningTriggerRow

    robot_id = (await make_robot(db_session)).id
    await client.post(f"{ROBOTS}/{robot_id}/hold", headers=admin, json={"reason": "check"})
    await drain(dispatcher)
    assert list(await db_session.scalars(select(PlanningTriggerRow.kind))) == []

    await client.post(f"{ROBOTS}/{robot_id}/release", headers=admin)
    await drain(dispatcher)

    db_session.expire_all()
    assert list(await db_session.scalars(select(PlanningTriggerRow.kind))) == ["RobotIdle"]
