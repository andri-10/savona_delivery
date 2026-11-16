"""Telemetry: readings → robot, mission, stops, parcels, alerts (scripted readings, no robot)."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotStatus
from app.core.clock import FixedClock
from app.modules.fleet.dispatch import dispatch_mission
from app.modules.fleet.interpret import Rules
from app.modules.fleet.models import Mission, MissionStop, Robot, RobotSample
from app.modules.fleet.schemas import (
    AbortReason,
    MissionState,
    RobotState,
    StopOutcome,
)
from app.modules.fleet.telemetry import Telemetry, sanitize_robot_text
from app.modules.parcels.models import Parcel
from app.modules.parcels.schemas import ParcelState
from app.workers.dispatcher import Dispatcher, SessionFactory
from tests.modules.fleet.test_dispatch import LIMITS, FakeGateway, delivery_mission
from tests.modules.fleet.test_interpret import status
from tests.modules.notifications.helpers import drain, outbox_rows

RULES = Rules(offline_after_s=15, give_up_s=120, dispatch_resolve_s=30)


@pytest.fixture
def telemetry(worker_sessions: SessionFactory) -> Telemetry:
    return Telemetry(sessions=worker_sessions, gateway=FakeGateway(), rules=RULES)


class Run:
    """A dispatched one-stop mission and helpers to feed readings at the test clock."""

    def __init__(
        self,
        session: AsyncSession,
        telemetry: Telemetry,
        clock: FixedClock,
        mission_id: uuid.UUID,
        robot_id: uuid.UUID,
        route: tuple[str, ...],
    ) -> None:
        self.session, self.telemetry, self.clock = session, telemetry, clock
        self.mission_id, self.robot_id, self.route = mission_id, robot_id, route

    async def read(self, after_s: float = 2, **status_changes: Any) -> None:
        self.clock.advance(timedelta(seconds=after_s))
        await self.telemetry.apply(self.robot_id, self._status(**status_changes), self.clock.now())

    async def silent(self, after_s: float) -> None:
        self.clock.advance(timedelta(seconds=after_s))
        await self.telemetry.apply(self.robot_id, None, self.clock.now())

    def _status(self, *, on_route: bool = True, **changes: Any) -> RobotStatus:
        points = [{"x": 0.0, "y": 0.0, "yaw": 0.0, "name": n} for n in self.route]
        base = status(
            occupied=on_route,
            last_mission_type="delivery",
        ).model_dump()
        base["current_mission_destinations"] = points if on_route else []
        return RobotStatus.model_validate(base | changes)

    async def mission(self) -> Mission:
        self.session.expire_all()
        mission = await self.session.get(Mission, self.mission_id)
        assert mission is not None
        return mission

    async def robot(self) -> Robot:
        self.session.expire_all()
        robot = await self.session.get(Robot, self.robot_id)
        assert robot is not None
        return robot

    async def stop(self, seq: int) -> MissionStop:
        self.session.expire_all()
        stop = await self.session.scalar(
            select(MissionStop).where(
                MissionStop.mission_id == self.mission_id, MissionStop.seq == seq
            )
        )
        assert stop is not None
        return stop

    async def parcel_states(self) -> list[ParcelState]:
        self.session.expire_all()
        rows = await self.session.scalars(
            select(Parcel.state).where(Parcel.id.in_(_stop_parcels(self.mission_id)))
        )
        return list(rows)


def _stop_parcels(mission_id: uuid.UUID) -> Any:
    from app.modules.fleet.models import MissionStopParcel

    return (
        select(MissionStopParcel.parcel_id)
        .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
        .where(MissionStop.mission_id == mission_id)
    )


@pytest.fixture
async def run(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    telemetry: Telemetry,
    clock: FixedClock,
    dispatcher: Dispatcher,
) -> Run:
    mission_id, robot, stop_name = await delivery_mission(client, db_session)
    robot_id = robot.id
    result = await dispatch_mission(worker_sessions, FakeGateway(), mission_id, LIMITS)
    assert result.outcome == "dispatched"
    await drain(dispatcher)  # parcels OUT_FOR_DELIVERY
    route = (stop_name, (await _return_name(db_session, mission_id)))
    r = Run(db_session, telemetry, clock, mission_id, robot_id, route)
    await r.read(after_s=0)  # first reading: the robot runs it
    return r


async def _return_name(session: AsyncSession, mission_id: uuid.UUID) -> str:
    from app.modules.fleet.models import RobotDestination

    name = await session.scalar(
        select(RobotDestination.name)
        .join(MissionStop, MissionStop.destination_id == RobotDestination.id)
        .where(MissionStop.mission_id == mission_id, MissionStop.is_return.is_(True))
    )
    assert name is not None
    return name


async def alerts(session: AsyncSession) -> list[str]:
    return [a.payload["code"] for a in await outbox_rows(session, "AdminAlertRaised")]


# ---------- a mission from start to finish ----------


async def test_a_collected_delivery_runs_to_completion(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    assert (await run.mission()).state is MissionState.IN_PROGRESS
    assert (await run.robot()).state is RobotState.DELIVERING
    assert await run.parcel_states() == [ParcelState.OUT_FOR_DELIVERY]

    await run.read(wait_remaining_time=50.0)  # waiting at the stop
    assert (await run.stop(1)).arrived_at is not None
    await run.read(wait_remaining_time=30.0)
    await run.read(current_destination_index=1)  # left with ~28 s left: collected
    stop = await run.stop(1)
    assert (stop.left_at is not None, stop.outcome) == (True, StopOutcome.CONFIRMED)
    assert (await run.robot()).state is RobotState.RETURNING

    await run.read(current_destination_index=1, occupied=False)  # back home
    await drain(dispatcher)

    mission = await run.mission()
    assert mission.state is MissionState.COMPLETED and mission.finished_at is not None
    assert (await run.stop(2)).arrived_at is not None
    assert (await run.robot()).state is RobotState.IDLE
    assert await run.parcel_states() == [ParcelState.DELIVERED]
    types = [e.type for e in await outbox_rows(db_session, "RobotLeftStop")]
    assert types == ["RobotLeftStop"]


async def test_a_parcel_nobody_collected_comes_back_failed_then_at_the_depot(
    run: Run, dispatcher: Dispatcher
) -> None:
    await run.read(wait_remaining_time=60.0)
    await run.read(wait_remaining_time=1.5)
    await run.read(current_destination_index=1)  # the countdown ran out
    assert (await run.stop(1)).outcome is StopOutcome.TIMED_OUT
    await run.read(current_destination_index=1, occupied=False)
    await drain(dispatcher)

    assert (await run.mission()).state is MissionState.COMPLETED
    assert await run.parcel_states() == [ParcelState.AT_DEPOT]


# ---------- failures: parcels never stay OUT_FOR_DELIVERY ----------


async def test_a_robot_that_goes_offline_mid_mission_is_given_up_after_the_timeout(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    await run.silent(after_s=5)  # one missed poll
    assert (await run.robot()).state is RobotState.DELIVERING
    await run.silent(after_s=15)
    assert (await run.robot()).state is RobotState.OFFLINE
    await run.silent(after_s=60)
    assert (await run.mission()).state is MissionState.IN_PROGRESS  # not yet given up

    await run.silent(after_s=61)
    await drain(dispatcher)

    mission = await run.mission()
    assert (mission.state, mission.aborted_reason) == (
        MissionState.ABORTED,
        AbortReason.robot_offline,
    )
    assert await run.parcel_states() == [ParcelState.AT_DEPOT]
    assert {"robot_offline", "mission_aborted"} <= set(await alerts(db_session))
    assert len(await outbox_rows(db_session, "RobotOffline")) == 1


async def test_a_robot_error_is_reported_and_the_mission_given_up_if_it_lasts(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    await run.read(navigation_is_fine=False, error_message="Lidar at http://10.0.0.7:9090")
    robot = await run.robot()
    assert robot.state is RobotState.ERROR
    assert robot.health is not None
    assert robot.health["navigation_ok"] is False
    assert "10.0.0.7" not in robot.health["error_message"]

    await run.read(after_s=121, navigation_is_fine=False)
    await drain(dispatcher)

    mission = await run.mission()
    assert (mission.state, mission.aborted_reason) == (
        MissionState.ABORTED,
        AbortReason.robot_error,
    )
    assert await run.parcel_states() == [ParcelState.AT_DEPOT]
    assert {"robot_error", "mission_aborted"} <= set(await alerts(db_session))
    assert len(await outbox_rows(db_session, "RobotError")) == 1


async def test_a_mission_aborted_on_the_robot_returns_its_parcels(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    await run.read(occupied=False, last_mission_aborted=True)
    await drain(dispatcher)

    mission = await run.mission()
    assert mission.aborted_reason is AbortReason.stopped_on_robot
    assert await run.parcel_states() == [ParcelState.AT_DEPOT]
    assert "mission_aborted" in await alerts(db_session)
    timeline_note = await db_session.scalar(
        select(func.count()).select_from(Parcel).where(Parcel.attempts == 1)
    )
    assert timeline_note == 1  # the attempt is counted (D18 retry limit)


# ---------- unanswered dispatches ----------


async def _stranded(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    telemetry: Telemetry,
    clock: FixedClock,
) -> Run:
    from app.adapters.robots.base import RobotUnavailable

    mission_id, robot, stop_name = await delivery_mission(client, db_session)
    robot_id = robot.id
    gw = FakeGateway(execute=RobotUnavailable("no answer", maybe_sent=True))
    assert (await dispatch_mission(worker_sessions, gw, mission_id, LIMITS)).outcome == "uncertain"
    route = (stop_name, await _return_name(db_session, mission_id))
    return Run(db_session, telemetry, clock, mission_id, robot_id, route)


async def test_a_stranded_dispatch_the_robot_never_got_is_aborted_without_resending(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    telemetry: Telemetry,
    clock: FixedClock,
    dispatcher: Dispatcher,
) -> None:
    r = await _stranded(client, db_session, worker_sessions, telemetry, clock)
    await r.read(after_s=10, on_route=False)
    assert (await r.mission()).state is MissionState.DISPATCHING  # too early

    await r.read(after_s=25, on_route=False)
    await drain(dispatcher)

    mission = await r.mission()
    assert (mission.state, mission.aborted_reason) == (
        MissionState.ABORTED,
        AbortReason.dispatch_failed,
    )
    assert await r.parcel_states() == [ParcelState.AT_DEPOT]
    assert "dispatch_failed" in await alerts(db_session)
    assert telemetry.gateway.sent == []  # type: ignore[attr-defined]  # never resent


async def test_a_stranded_dispatch_the_robot_is_running_is_confirmed(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    telemetry: Telemetry,
    clock: FixedClock,
    dispatcher: Dispatcher,
) -> None:
    r = await _stranded(client, db_session, worker_sessions, telemetry, clock)

    await r.read(after_s=3)  # the robot shows our route: it did get it
    await drain(dispatcher)

    mission = await r.mission()
    assert mission.state is MissionState.IN_PROGRESS
    assert mission.dispatch_uncertain is False and mission.started_at is not None
    assert await r.parcel_states() == [ParcelState.OUT_FOR_DELIVERY]


# ---------- robot without a mission ----------


async def test_battery_low_is_reported_once_and_alerts(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    await run.read(current_destination_index=1, occupied=False)  # mission done
    await run.read(on_route=False, battery_percentage=12.0)
    await run.read(on_route=False, battery_percentage=11.5)
    await drain(dispatcher)

    assert len(await outbox_rows(db_session, "BatteryLow")) == 1
    assert "battery_low" in await alerts(db_session)
    assert (await run.robot()).battery_low_reported is True


async def test_samples_are_downsampled_and_position_events_throttled(
    run: Run, db_session: AsyncSession
) -> None:
    for i in range(10):
        await run.read(after_s=2, x=float(i))

    samples = await db_session.scalar(
        select(func.count()).select_from(RobotSample).where(RobotSample.robot_id == run.robot_id)
    )
    moved = await outbox_rows(db_session, "RobotMoved")
    assert samples == 3  # t = 0, 10, 20 s of 22 s
    assert len(moved) == 10  # moving every 2 s ≥ the 1 s throttle


def test_robot_error_messages_lose_urls_and_addresses() -> None:
    assert sanitize_robot_text("fail at http://robot:18080/x and 192.168.1.20:9090") == (
        "fail at [redacted] and [redacted]"
    )
    assert len(sanitize_robot_text("x" * 500)) == 200
