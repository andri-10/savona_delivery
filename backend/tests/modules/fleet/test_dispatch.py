"""Dispatch: claim in its own committed step, send execute_mission once, never resend."""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import (
    Destination,
    MissionKind,
    RobotRef,
    RobotRejected,
    RobotStatus,
    RobotUnavailable,
)
from app.core import crypto
from app.core.clock import FixedClock
from app.core.errors import AppError
from app.core.outbox import HandlerRun, OutboxEvent
from app.modules.fleet import access_codes
from app.modules.fleet import handlers as fleet_handlers
from app.modules.fleet import repository as fleet_repo
from app.modules.fleet import service as fleet_service
from app.modules.fleet.dispatch import dispatch_mission
from app.modules.fleet.models import (
    AccessCode,
    Mission,
    MissionStop,
    MissionStopParcel,
    Robot,
)
from app.modules.fleet.schemas import (
    AbortReason,
    MissionState,
    MissionType,
    RobotState,
    Shelf,
)
from app.modules.fleet.service import PlannedStop
from app.modules.parcels.schemas import ParcelState
from app.modules.planning.validation import Limits
from app.workers.dispatcher import Dispatcher, SessionFactory
from tests.factories import make_building, make_destination, make_robot, make_user
from tests.modules.notifications.helpers import drain, outbox_rows, parcel_at_depot

LIMITS = Limits(charge_via_parking=True)
IDLE = {
    "current_mission_destinations": [],
    "x": 1.0,  # where tests.factories puts every destination, the robot's depot included
    "y": 2.0,
    "yaw": 0.0,
    "battery_percentage": 90.0,
    "current_destination_index": 0,
    "wait_remaining_time": 0,
    "loop_mission": False,
    "last_mission_type": "",
    "last_mission_aborted": False,
    "occupied": False,
    "paused": False,
    "localization_received": True,
    "odom_received": True,
    "localization_is_fine": True,
    "navigation_is_fine": True,
    "configuration_is_fine": True,
    "network_is_fine": True,
    "cameras_are_fine": True,
    "cloud_is_fine": True,
    "error_message": "",
}


def idle_status(**changes: Any) -> RobotStatus:
    return RobotStatus.model_validate(IDLE | changes)


class FakeGateway:
    """Records every robot call. Configure the status answer and what execute_mission does."""

    def __init__(
        self, status: RobotStatus | Exception | None = None, execute: BaseException | None = None
    ) -> None:
        self.status = status
        self.execute_error = execute
        self.sent: list[tuple[str, list[str], str, str | None]] = []
        self.charged: list[str] = []  # go_charge calls (also in `sent`)
        self.status_reads = 0

    async def get_status(self, robot: RobotRef) -> RobotStatus:
        self.status_reads += 1
        if isinstance(self.status, Exception):
            raise self.status
        return self.status or idle_status()

    async def execute_mission(
        self,
        robot: RobotRef,
        destinations: list[Destination],
        mission_type: MissionKind,
        access_code: str | None = None,
    ) -> None:
        self.sent.append((robot.name, [d.name for d in destinations], mission_type, access_code))
        if self.execute_error is not None:
            raise self.execute_error

    async def go_charge(self, robot: RobotRef) -> None:
        assert robot.charging_destination is not None
        self.charged.append(robot.name)
        self.sent.append((robot.name, [robot.charging_destination.name], "parking", None))
        if self.execute_error is not None:
            raise self.execute_error

    async def stop_mission(self, robot: RobotRef) -> None:
        raise AssertionError("dispatch never stops robots")

    async def say(self, robot: RobotRef, message: str) -> None:
        raise AssertionError("dispatch never speaks")

    async def list_destinations(self, robot: RobotRef) -> list[Destination]:
        raise AssertionError("not used")


async def delivery_mission(
    client: AsyncClient, session: AsyncSession, *, model: str = "TR3", locked: bool = False
) -> tuple[uuid.UUID, Robot, str]:
    """A robot, a building served by a destination, and one parcel at the depot on the first
    stop: (mission id, robot, destination name)."""
    robot = await make_robot(session, model)
    destination = await make_destination(session)
    building = await make_building(session, destination=destination)
    customer = await make_user(session, building=building)
    parcel_id, _, _ = await parcel_at_depot(
        client, session, customer, code=f"T-{uuid.uuid4().hex[:6]}"
    )
    if locked:
        from app.modules.parcels.models import Parcel

        await session.execute(
            update(Parcel).where(Parcel.id == uuid.UUID(parcel_id)).values(requires_locked=True)
        )
    shelf = Shelf.locked if locked else Shelf.top
    mission = await fleet_service.plan_mission(
        session,
        robot,
        MissionType.delivery,
        [PlannedStop(destination.id, shelf, [uuid.UUID(parcel_id)])],
    )
    await session.commit()
    return mission.id, robot, destination.name


async def reload(session: AsyncSession, mission_id: uuid.UUID) -> Mission:
    session.expire_all()
    mission = await session.get(Mission, mission_id)
    assert mission is not None
    return mission


async def robot_state(session: AsyncSession, robot_id: uuid.UUID) -> RobotState:
    session.expire_all()
    state = await session.scalar(select(Robot.state).where(Robot.id == robot_id))
    assert state is not None
    return state


# ---------- the happy path ----------


async def test_a_valid_mission_is_claimed_sent_once_and_recorded(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, robot, stop_name = await delivery_mission(client, db_session)
    robot_id, robot_name = robot.id, robot.name
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert result.outcome == "dispatched"
    (sent,) = gw.sent
    assert sent[0] == robot_name
    assert sent[1][0] == stop_name and len(sent[1]) == 2  # stop + return point
    assert sent[2:] == ("delivery", None)
    mission = await reload(db_session, mission_id)
    assert mission.state is MissionState.DISPATCHED
    assert mission.dispatch_claimed_at is not None and mission.started_at is not None
    assert await robot_state(db_session, robot_id) is RobotState.DELIVERING
    assert len(await outbox_rows(db_session, "MissionDispatched")) == 1


# ---------- refused before sending ----------


async def test_a_mission_that_fails_validation_is_never_sent(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    gw = FakeGateway(idle_status(occupied=True))

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert result.outcome == "rejected"
    assert gw.sent == []
    mission = await reload(db_session, mission_id)
    assert mission.state is MissionState.ABORTED
    assert mission.aborted_reason is AbortReason.validation_failed
    assert [e["code"] for e in mission.validation_errors or []] == ["robot_busy"]
    (event,) = await outbox_rows(db_session, "MissionRejected")
    assert event.payload["codes"] == ["robot_busy"]
    assert await robot_state(db_session, robot_id) is RobotState.IDLE


async def test_an_unreachable_robot_is_never_sent_a_mission(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    gw = FakeGateway(RobotUnavailable("down", maybe_sent=False))

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert result.outcome == "rejected"
    assert {p.code for p in result.problems} == {"robot_offline"}
    assert gw.sent == []


async def test_a_locked_delivery_carries_its_access_code_to_the_tr4(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session, model="TR4", locked=True)
    (row,) = (await db_session.scalars(select(AccessCode))).all()
    gw = FakeGateway()

    with caplog.at_level("DEBUG"):
        result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert result.outcome == "dispatched"
    ((_, _, _, code),) = gw.sent
    assert code is not None and len(code) == 6 and code.isdigit()
    assert crypto.decrypt(row.code_encrypted or "") == code
    assert row.code_hash == crypto.keyed_hash(code) and code not in row.code_hash
    # Never in a log line, an outbox payload or the stored mission.
    assert code not in caplog.text
    for event in await db_session.scalars(select(OutboxEvent)):
        assert code not in str(event.payload)


async def test_a_locked_delivery_without_a_readable_code_is_never_sent(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    """A code made with another FERNET_KEY (or wiped) is a missing code: refused, not sent."""
    mission_id, _, _ = await delivery_mission(client, db_session, model="TR4", locked=True)
    await db_session.execute(update(AccessCode).values(code_encrypted="gAAAAA-not-a-token"))
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert {p.code for p in result.problems} == {"access_code_missing"}
    assert gw.sent == []


async def test_locked_deliveries_are_refused_on_real_robots_until_b1(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import get_settings

    mission_id, _, _ = await delivery_mission(client, db_session, model="TR4", locked=True)
    monkeypatch.setattr(get_settings(), "robot_mode", "lan")
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert "access_code_unconfirmed" in {p.code for p in result.problems}
    assert gw.sent == []


async def test_open_deliveries_carry_no_code(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    gw = FakeGateway()

    await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    ((_, _, _, code),) = gw.sent
    assert code is None
    assert (await db_session.scalars(select(AccessCode))).all() == []


def test_access_codes_are_six_random_digits() -> None:
    codes = {access_codes.new_code() for _ in range(200)}
    assert all(len(c) == 6 and c.isdigit() for c in codes)
    assert len(codes) > 190  # CSPRNG, not a constant or a counter
    assert "code=" not in repr(access_codes.MissionCode(1, "123456"))
    assert "123456" not in repr(access_codes.MissionCode(1, "123456"))


async def test_a_locked_parcel_is_never_sent_on_a_tr3(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session, locked=True)
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert "locked_parcel_on_open_robot" in {p.code for p in result.problems}
    assert gw.sent == []


async def test_a_robot_with_a_mission_in_flight_gets_no_second_one(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    """The database refuses a second open mission; dispatch would refuse it too."""
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    db_session.add(
        Mission(robot_id=robot_id, type=MissionType.delivery, state=MissionState.DISPATCHING)
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
    gw = FakeGateway()

    assert (await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)).outcome == (
        "dispatched"
    )
    assert len(gw.sent) == 1


async def test_a_held_robot_gets_no_mission(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot.on_hold = True
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert "robot_on_hold" in {p.code for p in result.problems}
    assert gw.sent == []


@pytest.mark.parametrize("made_by", ["planning", "admin charge", "charger at the return point"])
async def test_a_held_robot_gets_no_parking_mission_but_the_admins_trip_home(
    db_session: AsyncSession, worker_sessions: SessionFactory, clock: FixedClock, made_by: str
) -> None:
    """Only an admin's send-home (no planning run, to its own return point) passes a hold."""
    from app.modules.fleet import service as fleet_service
    from app.modules.planning.models import PlanningRun
    from app.modules.planning.schemas import PlanningRunStatus, PlanningTrigger

    robot = await make_robot(db_session)
    robot.on_hold = True
    robot.x, robot.y = 50.0, 50.0
    await db_session.commit()
    if made_by == "planning":
        run = PlanningRun(
            status=PlanningRunStatus.SUCCEEDED,
            trigger_event=PlanningTrigger.RobotIdle,
            coalesced_triggers=1,
            planner="reference",
            started_at=clock.now(),
        )
        db_session.add(run)
        await db_session.flush()
        target, run_id = robot.return_destination_id, run.id
    elif made_by == "admin charge":
        target, run_id = robot.charging_destination_id, None
    else:  # e.g. robots.yaml naming one spot twice: a trip "home" is then a charge trip
        robot.charging_destination_id = robot.return_destination_id
        await db_session.commit()
        target, run_id = robot.return_destination_id, None
    assert target is not None
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.parking,
        [fleet_service.PlannedStop(target, None, [])],
        planning_run_id=run_id,
    )
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission.id, LIMITS)

    assert "robot_on_hold" in {p.code for p in result.problems}
    assert gw.sent == []


async def test_with_real_robots_a_delivery_waits_for_the_loading_confirmation_b10(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    gw = FakeGateway()

    waiting = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS, require_loaded=True)
    assert waiting.outcome == "awaiting_loading" and gw.sent == []

    await fleet_service.confirm_loaded(db_session, mission_id)
    await db_session.commit()
    sent = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS, require_loaded=True)
    assert sent.outcome == "dispatched" and len(gw.sent) == 1


# ---------- the robot's answer ----------


async def test_a_robot_that_refuses_the_mission_aborts_it(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    gw = FakeGateway(execute=RobotRejected(409))

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert result.outcome == "failed"
    assert len(gw.sent) == 1
    mission = await reload(db_session, mission_id)
    assert (mission.state, mission.aborted_reason) == (
        MissionState.ABORTED,
        AbortReason.dispatch_failed,
    )
    (event,) = await outbox_rows(db_session, "MissionDispatchFailed")
    assert event.payload["uncertain"] is False
    assert await robot_state(db_session, robot_id) is RobotState.IDLE


async def test_no_answer_leaves_the_mission_claimed_and_it_is_never_resent(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    gw = FakeGateway(execute=RobotUnavailable("timeout", maybe_sent=True))

    first = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)
    second = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert (first.outcome, second.outcome) == ("uncertain", "skipped")
    assert len(gw.sent) == 1
    mission = await reload(db_session, mission_id)
    assert mission.state is MissionState.DISPATCHING
    assert mission.dispatch_uncertain is True
    (event,) = await outbox_rows(db_session, "MissionDispatchFailed")
    assert event.payload["uncertain"] is True


@pytest.mark.parametrize(
    "error",
    [
        RobotUnavailable("not reachable", maybe_sent=False),
    ],
)
async def test_a_request_that_never_left_aborts_the_mission(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    error: Exception,
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)

    result = await dispatch_mission(worker_sessions, FakeGateway(execute=error), mission_id, LIMITS)

    assert result.outcome == "failed"
    assert (await reload(db_session, mission_id)).state is MissionState.ABORTED


async def test_an_unexpected_error_while_sending_counts_as_maybe_sent(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)

    result = await dispatch_mission(
        worker_sessions, FakeGateway(execute=RuntimeError("boom")), mission_id, LIMITS
    )

    assert result.outcome == "uncertain"
    assert (await reload(db_session, mission_id)).state is MissionState.DISPATCHING


async def test_a_crash_while_sending_never_leads_to_a_second_send(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    crashing = FakeGateway(execute=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await dispatch_mission(worker_sessions, crashing, mission_id, LIMITS)
    again = FakeGateway()
    result = await dispatch_mission(worker_sessions, again, mission_id, LIMITS)

    assert result.outcome == "skipped"
    assert len(crashing.sent) == 1 and again.sent == []
    mission = await reload(db_session, mission_id)
    assert mission.state is MissionState.DISPATCHING
    # The second attempt found the interrupted claim: flagged and reported once.
    assert mission.dispatch_uncertain is True
    (event,) = await outbox_rows(db_session, "MissionDispatchFailed")
    assert event.payload["uncertain"] is True
    await dispatch_mission(worker_sessions, again, mission_id, LIMITS)
    assert len(await outbox_rows(db_session, "MissionDispatchFailed")) == 1


async def test_an_already_dispatched_mission_is_skipped_without_robot_calls(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    gw = FakeGateway()
    await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)
    reads = gw.status_reads

    assert (await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)).outcome == "skipped"
    assert len(gw.sent) == 1 and gw.status_reads == reads


# ---------- through the worker (MissionPlanned handler, retry=False) ----------


@pytest.fixture
def gateway_double(monkeypatch: pytest.MonkeyPatch) -> FakeGateway:
    gw = FakeGateway()
    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: gw)
    return gw


async def test_the_worker_dispatches_planned_missions_once(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)

    await drain(dispatcher)

    assert len(gateway_double.sent) == 1
    assert (await reload(db_session, mission_id)).state is MissionState.DISPATCHED


async def test_a_fully_redelivered_event_does_not_resend_the_mission(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    await delivery_mission(client, db_session)
    await drain(dispatcher)
    # Worst case: the event and all its handler runs look undelivered again.
    planned = (await outbox_rows(db_session, "MissionPlanned"))[0].id
    await db_session.execute(delete(HandlerRun).where(HandlerRun.event_id == planned))
    await db_session.execute(
        update(OutboxEvent).where(OutboxEvent.id == planned).values(dispatched_at=None)
    )
    await db_session.commit()

    await drain(dispatcher)

    assert len(gateway_double.sent) == 1


async def test_a_dispatch_handler_failure_is_never_retried(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
    clock: FixedClock,
) -> None:
    await delivery_mission(client, db_session)
    gateway_double.status = RuntimeError("unexpected")  # escapes dispatch_mission

    await drain(dispatcher)
    clock.advance(timedelta(hours=1))
    gateway_double.status = None
    await drain(dispatcher)

    (planned,) = await outbox_rows(db_session, "MissionPlanned")
    assert planned.failed_at is not None and planned.attempts == 1
    assert gateway_double.sent == []
    alerts = [a.payload["code"] for a in await outbox_rows(db_session, "AdminAlertRaised")]
    assert "event_handler_failed" in alerts


async def test_rejected_and_failed_dispatches_alert_the_admins(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    await delivery_mission(client, db_session, locked=True)  # rejected: locked on a TR3
    await drain(dispatcher)
    gateway_double.execute_error = RobotRejected(409)
    await delivery_mission(client, db_session)  # sent, refused by the robot
    await drain(dispatcher)

    codes = [a.payload["code"] for a in await outbox_rows(db_session, "AdminAlertRaised")]
    assert "plan_rejected" in codes and "dispatch_failed" in codes


async def test_dispatch_against_the_fake_robot_app(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    """The real adapter end to end, through a mock transport that answers like the fake robot."""
    from app.adapters.robots.tactile_rest import TactileRestGateway
    from app.core.config import get_settings

    bodies: list[dict[str, Any]] = []

    def robot_api(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json=IDLE)
        import json

        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"result": "ok"})

    gw = TactileRestGateway(get_settings(), mode="fake", transport=httpx.MockTransport(robot_api))
    mission_id, _, stop_name = await delivery_mission(client, db_session)

    assert (await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)).outcome == "dispatched"
    (body,) = bodies
    assert body["loop_mission"] is False
    assert body["mission_type"] == "delivery"
    assert body["destinations"][0]["name"] == stop_name
    assert "access_code" not in body


async def test_the_tr4_code_goes_in_the_fake_robots_access_code_field(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    from app.adapters.robots.tactile_rest import TactileRestGateway
    from app.core.config import get_settings

    bodies: list[dict[str, Any]] = []

    def robot_api(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/status":
            return httpx.Response(200, json=IDLE)
        import json

        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"result": "ok"})

    gw = TactileRestGateway(get_settings(), mode="fake", transport=httpx.MockTransport(robot_api))
    mission_id, _, _ = await delivery_mission(client, db_session, model="TR4", locked=True)

    assert (await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)).outcome == "dispatched"
    (body,) = bodies
    (row,) = (await db_session.scalars(select(AccessCode))).all()
    assert body["access_code"] == crypto.decrypt(row.code_encrypted or "")
    assert body["loop_mission"] is False and len(body["destinations"]) == 2


@pytest.mark.parametrize(
    ("answer", "parcel_state"),
    [
        (None, ParcelState.OUT_FOR_DELIVERY),  # dispatched
        (RobotRejected(409), ParcelState.AT_DEPOT),  # refused by the robot
        (RobotUnavailable("down", maybe_sent=False), ParcelState.AT_DEPOT),  # never sent
        (RobotUnavailable("timeout", maybe_sent=True), ParcelState.ASSIGNED),  # it may have it
    ],
    ids=["dispatched", "refused", "not-sent", "uncertain"],
)
async def test_parcels_follow_the_dispatch_result(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
    answer: BaseException | None,
    parcel_state: ParcelState,
) -> None:
    gateway_double.execute_error = answer
    mission_id, _, _ = await delivery_mission(client, db_session)

    await drain(dispatcher)

    assert await _parcel_states(db_session, mission_id) == [parcel_state]


async def test_parcels_of_a_mission_refused_by_validation_go_back_to_the_depot(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session, locked=True)  # locked on a TR3

    await drain(dispatcher)

    assert gateway_double.sent == []
    assert await _parcel_states(db_session, mission_id) == [ParcelState.AT_DEPOT]


async def _parcel_states(session: AsyncSession, mission_id: uuid.UUID) -> list[ParcelState]:
    from app.modules.parcels.models import Parcel

    session.expire_all()
    return list(
        await session.scalars(
            select(Parcel.state)
            .join(MissionStopParcel, MissionStopParcel.parcel_id == Parcel.id)
            .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
            .where(MissionStop.mission_id == mission_id)
        )
    )


async def test_an_incomplete_status_from_the_robot_blocks_dispatch(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    partial = RobotStatus.model_validate({"x": 0, "y": 0, "yaw": 0, "battery_percentage": 90})
    gw = FakeGateway(partial)

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert "robot_status_incomplete" in {p.code for p in result.problems}
    assert gw.sent == []


async def test_a_mission_to_a_stale_destination_is_never_sent(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    from app.modules.fleet.models import RobotDestination

    mission_id, _, stop_name = await delivery_mission(client, db_session)
    await db_session.execute(
        update(RobotDestination).where(RobotDestination.name == stop_name).values(stale=True)
    )
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert "destination_stale" in {p.code for p in result.problems}
    assert gw.sent == []


async def test_parking_missions_to_real_robots_wait_for_b3(
    db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    robot = await make_robot(db_session)
    assert robot.charging_destination_id is not None
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.parking,
        [PlannedStop(robot.charging_destination_id, None, [])],
    )
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(
        worker_sessions, gw, mission.id, Limits(charge_via_parking=False)
    )

    assert {p.code for p in result.problems} == {"charge_not_confirmed"}
    assert gw.sent == []


async def test_one_parcel_is_never_sent_on_two_robots(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    stop = await db_session.scalar(
        select(MissionStop).where(MissionStop.mission_id == mission_id, MissionStop.seq == 1)
    )
    assert stop is not None
    (parcel_id,) = await fleet_repo.parcel_ids_of_mission(db_session, mission_id)
    other = await make_robot(db_session)
    other_id, other_return = other.id, other.return_destination_id
    destination_id = stop.destination_id
    # Planning refuses a parcel that is already on a mission...
    with pytest.raises(AppError):
        await fleet_service.plan_mission(
            db_session,
            other,
            MissionType.delivery,
            [PlannedStop(destination_id, Shelf.top, [parcel_id])],
        )
    await db_session.rollback()
    # ...and dispatch refuses it too if a second mission got there some other way.
    second = Mission(robot_id=other_id, type=MissionType.delivery, state=MissionState.PLANNED)
    db_session.add(second)
    await db_session.flush()
    second_stop = MissionStop(
        mission_id=second.id, seq=1, destination_id=destination_id, shelf=Shelf.top
    )
    db_session.add(second_stop)
    await db_session.flush()
    db_session.add_all(
        [
            MissionStopParcel(stop_id=second_stop.id, parcel_id=parcel_id),
            MissionStop(
                mission_id=second.id,
                seq=2,
                destination_id=other_return,
                is_return=True,
            ),
        ]
    )
    await db_session.commit()
    gw = FakeGateway()

    assert (await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)).outcome == "dispatched"
    result = await dispatch_mission(worker_sessions, gw, second.id, LIMITS)

    assert "parcel_on_other_mission" in {p.code for p in result.problems}
    assert len(gw.sent) == 1


async def test_parcels_not_yet_at_the_depot_are_never_sent(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    from app.modules.parcels.models import Parcel

    mission_id, _, _ = await delivery_mission(client, db_session)
    await db_session.execute(update(Parcel).values(state="ANNOUNCED"))
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)

    assert "parcel_not_at_depot" in {p.code for p in result.problems}
    assert gw.sent == []


async def test_a_charge_mission_goes_through_go_charge_once(
    db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    robot = await make_robot(db_session)
    robot_id, robot_name = robot.id, robot.name
    assert robot.charging_destination_id is not None
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.parking,
        [PlannedStop(robot.charging_destination_id, None, [])],
    )
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission.id, LIMITS)
    again = await dispatch_mission(worker_sessions, gw, mission.id, LIMITS)

    assert (result.outcome, again.outcome) == ("dispatched", "skipped")
    assert gw.charged == [robot_name] and len(gw.sent) == 1
    db_session.expire_all()
    stored = await db_session.get(Robot, robot_id)
    assert stored is not None and stored.state is RobotState.GOING_TO_CHARGE


async def test_a_trip_home_is_a_plain_parking_mission_and_the_robot_is_returning(
    db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    robot = await make_robot(db_session)
    robot_id = robot.id
    assert robot.return_destination_id is not None
    mission = await fleet_service.plan_mission(
        db_session, robot, MissionType.parking, [PlannedStop(robot.return_destination_id, None, [])]
    )
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission.id, LIMITS)

    assert result.outcome == "dispatched"
    assert gw.charged == [] and [s[2] for s in gw.sent] == ["parking"]
    db_session.expire_all()
    stored = await db_session.get(Robot, robot_id)
    assert stored is not None and stored.state is RobotState.RETURNING


async def test_parking_anywhere_else_is_refused_and_never_sent(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    robot = await make_robot(db_session)
    elsewhere = await make_destination(db_session)
    mission = await fleet_service.plan_mission(
        db_session, robot, MissionType.parking, [PlannedStop(elsewhere.id, None, [])]
    )
    await db_session.commit()
    gw = FakeGateway()

    result = await dispatch_mission(worker_sessions, gw, mission.id, LIMITS)

    assert {p.code for p in result.problems} == {"wrong_charging_destination"}
    assert gw.sent == []
