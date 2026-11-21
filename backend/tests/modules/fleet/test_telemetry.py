"""Telemetry: readings → robot, mission, stops, parcels, alerts (scripted readings, no robot)."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotRef, RobotStatus
from app.adapters.robots.tactile_rosbridge import RosReading
from app.core.clock import FixedClock
from app.modules.fleet.dispatch import dispatch_mission
from app.modules.fleet.interpret import Rules
from app.modules.fleet.models import Mission, MissionStop, Robot, RobotSample
from app.modules.fleet.schemas import (
    AbortReason,
    MissionState,
    MissionType,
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
DEPOT_XY = (1.0, 2.0)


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

    async def read(
        self, after_s: float = 2, ros: RosReading | None = None, **status_changes: Any
    ) -> None:
        self.clock.advance(timedelta(seconds=after_s))
        await self.telemetry.apply(
            self.robot_id, self._status(**status_changes), self.clock.now(), ros=ros
        )

    async def silent(self, after_s: float) -> None:
        self.clock.advance(timedelta(seconds=after_s))
        await self.telemetry.apply(self.robot_id, None, self.clock.now())

    def _status(self, *, on_route: bool = True, **changes: Any) -> RobotStatus:
        points = [{"x": 0.0, "y": 0.0, "yaw": 0.0, "name": n} for n in self.route]
        base = status(
            occupied=on_route,
            last_mission_type="delivery",
            x=DEPOT_XY[0],  # tests.factories puts the robot's depot (every destination) here
            y=DEPOT_XY[1],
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
    # Still on the robot, wherever it is: FAILED (never stuck OUT_FOR_DELIVERY, not plannable).
    assert await run.parcel_states() == [ParcelState.FAILED]
    assert {"robot_offline", "mission_aborted"} <= set(await alerts(db_session))
    assert len(await outbox_rows(db_session, "RobotOffline")) == 1

    await run.read(on_route=False)  # answers again, idle at its depot: parcels are back
    await drain(dispatcher)
    assert await run.parcel_states() == [ParcelState.AT_DEPOT]


async def test_held_parcels_stay_failed_while_the_robot_is_away_from_its_depot(
    run: Run, dispatcher: Dispatcher
) -> None:
    await run.read(occupied=False, last_mission_aborted=True, x=30.0, y=9.0)  # stopped en route
    await run.read(on_route=False, x=30.0, y=9.0)
    await drain(dispatcher)
    assert await run.parcel_states() == [ParcelState.FAILED]

    await run.read(on_route=False)  # someone brought it back
    await drain(dispatcher)
    assert await run.parcel_states() == [ParcelState.AT_DEPOT]


async def test_a_mission_is_not_finished_before_the_robot_is_back_b8(
    run: Run, dispatcher: Dispatcher
) -> None:
    await run.read(wait_remaining_time=40.0)
    await run.read(wait_remaining_time=20.0)
    await run.read(current_destination_index=1, occupied=False, x=20.0, y=5.0)  # last leg
    assert (await run.mission()).state is MissionState.IN_PROGRESS

    await run.read(current_destination_index=1, occupied=False)
    assert (await run.mission()).state is MissionState.COMPLETED


async def test_a_planned_mission_that_was_never_dispatched_releases_its_parcels(
    client: AsyncClient,
    db_session: AsyncSession,
    telemetry: Telemetry,
    clock: FixedClock,
    dispatcher: Dispatcher,
) -> None:
    from app.modules.fleet import service as fleet_service
    from app.modules.fleet.models import RobotDestination
    from app.modules.fleet.schemas import MissionType, Shelf
    from tests.factories import make_building, make_robot, make_user
    from tests.modules.notifications.helpers import parcel_at_depot

    robot = await make_robot(db_session)
    destination = await db_session.scalar(select(RobotDestination).limit(1))
    assert destination is not None
    customer = await make_user(db_session, building=await make_building(db_session))
    parcel_id, _, _ = await parcel_at_depot(client, db_session, customer, code="NEVER-SENT")
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.delivery,
        [fleet_service.PlannedStop(destination.id, Shelf.top, [uuid.UUID(parcel_id)])],
    )
    await db_session.commit()
    mission_id = mission.id
    # its MissionPlanned dispatch step "failed" (retry=False): nothing will dispatch it

    assert await telemetry.release_stale_planned() == 0  # too early
    await db_session.execute(
        update(Mission)
        .where(Mission.id == mission_id)
        .values(created_at=func.now() - timedelta(minutes=11))
    )
    await db_session.commit()
    assert await telemetry.release_stale_planned() == 1
    await drain(dispatcher)

    db_session.expire_all()
    m = await db_session.get(Mission, mission_id)
    assert m is not None and m.aborted_reason is AbortReason.dispatch_failed
    state = await db_session.scalar(select(Parcel.state).where(Parcel.id == uuid.UUID(parcel_id)))
    assert state is ParcelState.AT_DEPOT


async def test_a_delivery_waiting_for_its_loading_gets_the_longer_timeout(
    client: AsyncClient, db_session: AsyncSession, telemetry: Telemetry, clock: FixedClock
) -> None:
    """B10: staff may take a while to load; once confirmed, the dispatch timeout restarts."""
    import dataclasses

    from app.modules.fleet import service as fleet_service
    from app.modules.fleet.models import RobotDestination
    from app.modules.fleet.schemas import MissionType, Shelf
    from tests.factories import make_building, make_robot, make_user
    from tests.modules.notifications.helpers import parcel_at_depot

    real = dataclasses.replace(telemetry, planned_timeout_s=600, loading_timeout_s=3600)
    robot = await make_robot(db_session)
    robot_id = robot.id
    destination = await db_session.scalar(select(RobotDestination).limit(1))
    assert destination is not None
    customer = await make_user(db_session, building=await make_building(db_session))
    parcel_id, _, _ = await parcel_at_depot(client, db_session, customer, code="WAIT-LOAD")
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.delivery,
        [fleet_service.PlannedStop(destination.id, Shelf.top, [uuid.UUID(parcel_id)])],
    )
    await db_session.commit()
    mission_id = mission.id

    async def age(**values: object) -> None:
        await db_session.execute(update(Mission).where(Mission.id == mission_id).values(**values))
        await db_session.commit()

    await age(created_at=func.now() - timedelta(minutes=30))
    assert await real.release_stale_planned() == 0  # still waiting for the staff
    await age(loaded_at=clock.now() - timedelta(minutes=5))
    assert await real.release_stale_planned() == 0  # loaded 5 min ago: dispatch has time
    await age(loaded_at=clock.now() - timedelta(minutes=11))
    assert await real.release_stale_planned() == 1
    # Loaded but never sent: the parcels are on its shelves, so the robot waits for the staff.
    db_session.expire_all()
    held = await db_session.get(Robot, robot_id)
    assert held is not None and held.on_hold and held.hold_reason == "loaded, not sent: unload"


async def test_a_loading_confirmed_after_the_scan_is_not_released(
    client: AsyncClient,
    db_session: AsyncSession,
    telemetry: Telemetry,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan runs without locks; "loaded" may be confirmed before the release locks the row."""
    import dataclasses

    from app.modules.fleet import repository as fleet_repo
    from app.modules.fleet import service as fleet_service
    from app.modules.fleet.models import RobotDestination
    from app.modules.fleet.schemas import MissionType, Shelf
    from tests.factories import make_building, make_robot, make_user
    from tests.modules.notifications.helpers import parcel_at_depot

    real = dataclasses.replace(telemetry, loading_timeout_s=3600)
    robot = await make_robot(db_session)
    destination = await db_session.scalar(select(RobotDestination).limit(1))
    assert destination is not None
    customer = await make_user(db_session, building=await make_building(db_session))
    parcel_id, _, _ = await parcel_at_depot(client, db_session, customer, code="LATE-LOAD")
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.delivery,
        [fleet_service.PlannedStop(destination.id, Shelf.top, [uuid.UUID(parcel_id)])],
    )
    await db_session.commit()
    mission_id = mission.id
    await db_session.execute(
        update(Mission)
        .where(Mission.id == mission_id)
        .values(created_at=func.now() - timedelta(minutes=61), loaded_at=clock.now())
    )
    await db_session.commit()
    scan = fleet_repo.planned_older_than

    async def scanned_before_the_confirmation(*args: Any, **kwargs: Any) -> list[uuid.UUID]:
        if kwargs.get("mission_id") is None:
            return [mission_id]  # what the scan saw a moment before "loaded"
        return await scan(*args, **kwargs)

    monkeypatch.setattr(fleet_repo, "planned_older_than", scanned_before_the_confirmation)

    assert await real.release_stale_planned() == 0
    db_session.expire_all()
    m = await db_session.get(Mission, mission_id)
    assert m is not None and m.state is MissionState.PLANNED


async def test_an_unloaded_delivery_is_released_after_the_loading_timeout(
    client: AsyncClient, db_session: AsyncSession, telemetry: Telemetry
) -> None:
    import dataclasses

    from app.modules.fleet import service as fleet_service
    from app.modules.fleet.models import RobotDestination
    from app.modules.fleet.schemas import MissionType, Shelf
    from tests.factories import make_building, make_robot, make_user
    from tests.modules.notifications.helpers import parcel_at_depot

    real = dataclasses.replace(telemetry, loading_timeout_s=3600)
    robot = await make_robot(db_session)
    destination = await db_session.scalar(select(RobotDestination).limit(1))
    assert destination is not None
    customer = await make_user(db_session, building=await make_building(db_session))
    parcel_id, _, _ = await parcel_at_depot(client, db_session, customer, code="NEVER-LOADED")
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.delivery,
        [fleet_service.PlannedStop(destination.id, Shelf.top, [uuid.UUID(parcel_id)])],
    )
    await db_session.commit()
    mission_id = mission.id
    await db_session.execute(
        update(Mission)
        .where(Mission.id == mission_id)
        .values(created_at=func.now() - timedelta(minutes=61))
    )
    await db_session.commit()

    assert await real.release_stale_planned() == 1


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
    assert await run.parcel_states() == [ParcelState.FAILED]
    assert {"robot_error", "mission_aborted"} <= set(await alerts(db_session))
    assert len(await outbox_rows(db_session, "RobotError")) == 1


async def test_a_mission_aborted_on_the_robot_returns_its_parcels(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    await run.read(occupied=False, last_mission_aborted=True)
    await drain(dispatcher)

    mission = await run.mission()
    assert mission.aborted_reason is AbortReason.stopped_on_robot
    assert await run.parcel_states() == [ParcelState.FAILED]  # held until the robot is back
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
        await run.read(after_s=2, x=DEPOT_XY[0] + i)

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
    assert "robot-7.lan" not in sanitize_robot_text("cannot reach robot-7.lan:9090")
    assert "fe80" not in sanitize_robot_text("link fe80::1ff:fe23:4567:890a down")
    assert "abcdef" not in sanitize_robot_text("token abcdefABCDEF0123456789abcdef rejected")
    assert len(sanitize_robot_text("too long " * 60)) == 200


async def test_a_parcel_held_on_another_robot_is_not_released_by_this_one(
    client: AsyncClient,
    db_session: AsyncSession,
    telemetry: Telemetry,
    clock: FixedClock,
    dispatcher: Dispatcher,
) -> None:
    """Aborted on robot A, later put on robot B and aborted there too: only B coming home
    releases it."""
    from app.modules.fleet.models import MissionStopParcel
    from app.modules.fleet.schemas import MissionType
    from tests.factories import make_building, make_robot, make_user
    from tests.modules.notifications.helpers import parcel_at_depot

    a, b = await make_robot(db_session), await make_robot(db_session)
    a_id, b_id = a.id, b.id
    customer = await make_user(db_session, building=await make_building(db_session))
    parcel_id, _, _ = await parcel_at_depot(client, db_session, customer, code="HELD-ON-B")
    pid = uuid.UUID(parcel_id)
    for robot, minutes_ago in ((a, 30), (b, 5)):
        m = Mission(
            robot_id=robot.id,
            type=MissionType.delivery,
            state=MissionState.ABORTED,
            created_at=clock.now() - timedelta(minutes=minutes_ago),
            finished_at=clock.now() - timedelta(minutes=minutes_ago - 1),
        )
        db_session.add(m)
        await db_session.flush()
        stop = MissionStop(mission_id=m.id, seq=1, destination_id=robot.return_destination_id)
        db_session.add(stop)
        await db_session.flush()
        db_session.add(MissionStopParcel(stop_id=stop.id, parcel_id=pid))
    await db_session.execute(update(Parcel).where(Parcel.id == pid).values(state="FAILED"))
    await db_session.commit()
    home = RobotStatus.model_validate(status(x=DEPOT_XY[0], y=DEPOT_XY[1]).model_dump())

    await telemetry.apply(a_id, home, clock.now())  # robot A idle at its depot
    await drain(dispatcher)
    db_session.expire_all()
    assert await db_session.scalar(select(Parcel.state).where(Parcel.id == pid)) is (
        ParcelState.FAILED
    )

    await telemetry.apply(b_id, home, clock.now())  # robot B, which has it, is back
    await drain(dispatcher)
    db_session.expire_all()
    assert await db_session.scalar(select(Parcel.state).where(Parcel.id == pid)) is (
        ParcelState.AT_DEPOT
    )


async def test_a_mission_ending_badly_puts_its_robot_on_hold(
    run: Run, dispatcher: Dispatcher
) -> None:
    await run.read(occupied=False, last_mission_aborted=True)  # stopped on the robot
    await drain(dispatcher)

    robot = await run.robot()
    assert robot.on_hold is True and robot.hold_reason == "stopped_on_robot"


async def test_a_mission_refused_before_sending_does_not_hold_the_robot(
    client: AsyncClient,
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    dispatcher: Dispatcher,
) -> None:
    from app.adapters.robots.base import RobotStatus as Status

    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    busy = FakeGateway(Status.model_validate(status(occupied=True).model_dump()))
    assert (await dispatch_mission(worker_sessions, busy, mission_id, LIMITS)).outcome == "rejected"
    await drain(dispatcher)

    db_session.expire_all()
    assert (await db_session.get(Robot, robot_id)).on_hold is False  # type: ignore[union-attr]


# ---------- rosbridge evidence (P5) ----------


async def test_a_tap_seen_on_rosbridge_delivers_where_polling_alone_times_out_b8(
    run: Run, dispatcher: Dispatcher
) -> None:
    from dataclasses import replace

    run.telemetry.rules = replace(RULES, ros_taps_confirm=True)  # fake robots' default
    await run.read(wait_remaining_time=60.0)
    await run.read(wait_remaining_time=1.5)
    tapped_at = run.clock.now() + timedelta(seconds=1)
    ros = RosReading(connected=True, taps=(tapped_at,), speed_mps=0.7)
    await run.read(ros=ros, current_destination_index=1)  # the countdown alone: timed out

    assert (await run.stop(1)).outcome is StopOutcome.CONFIRMED
    assert (await run.robot()).speed_mps == 0.7  # odom, not estimated
    await run.read(current_destination_index=1, occupied=False)
    await drain(dispatcher)
    assert await run.parcel_states() == [ParcelState.DELIVERED]


async def test_without_a_tap_rosbridge_changes_nothing(run: Run, dispatcher: Dispatcher) -> None:
    await run.read(wait_remaining_time=60.0)
    await run.read(wait_remaining_time=1.5)
    await run.read(ros=RosReading(connected=True), current_destination_index=1)

    assert (await run.stop(1)).outcome is StopOutcome.TIMED_OUT


class StubHub:
    def __init__(self, reading: RosReading | None) -> None:
        self.value = reading
        self.asked: list[str] = []

    def reading(self, robot: RobotRef, at: Any) -> RosReading | None:
        self.asked.append(robot.name)
        return self.value


async def test_each_poll_asks_rosbridge_and_uses_its_charging_flag(
    client: AsyncClient, db_session: AsyncSession, worker_sessions: SessionFactory
) -> None:
    from tests.factories import make_robot

    robot = await make_robot(db_session, name="tr3-ros")
    await db_session.commit()
    hub = StubHub(RosReading(connected=True, charging=True, speed_mps=0.0))
    telemetry = Telemetry(
        sessions=worker_sessions,
        gateway=FakeGateway(),
        rules=RULES,
        ros=hub,  # type: ignore[arg-type]
    )

    result = await telemetry.poll(robot.id)

    assert hub.asked == ["tr3-ros"]
    assert result is not None and result.robot_state is RobotState.CHARGING


# ---------- watchdog (P6): alert only, never a robot command ----------


async def _stuck_alerts(session: AsyncSession) -> list[Any]:
    from app.modules.notifications.models import Alert
    from app.modules.notifications.schemas import AlertCode

    session.expire_all()
    return list(await session.scalars(select(Alert).where(Alert.code == AlertCode.mission_stuck)))


async def test_a_mission_without_progress_raises_one_alert_per_stuck_period(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    gateway = run.telemetry.gateway
    assert isinstance(gateway, FakeGateway)
    reads_before = gateway.status_reads
    run.telemetry.stuck_s = 900

    run.clock.advance(timedelta(seconds=899))
    assert await run.telemetry.watch_stuck_missions() == 0
    run.clock.advance(timedelta(seconds=1))
    assert await run.telemetry.watch_stuck_missions() == 1
    assert await run.telemetry.watch_stuck_missions() == 0  # already told, no progress since
    await drain(dispatcher)

    (alert,) = await _stuck_alerts(db_session)
    assert (alert.mission_id, alert.robot_id, alert.count) == (
        run.mission_id,
        run.robot_id,
        1,
    )
    (event,) = await outbox_rows(db_session, "MissionStuck")
    assert event.payload["mission_id"] == str(run.mission_id)

    # Progress (the robot reaches its stop), then stuck again: a new period is alerted.
    await run.read(after_s=1, wait_remaining_time=60.0)
    assert (await run.stop(1)).arrived_at is not None
    run.clock.advance(timedelta(seconds=600))
    assert await run.telemetry.watch_stuck_missions() == 0
    run.clock.advance(timedelta(seconds=300))
    assert await run.telemetry.watch_stuck_missions() == 1
    await drain(dispatcher)
    (alert,) = await _stuck_alerts(db_session)
    assert alert.count == 2  # same unresolved alert for the robot

    # Only readings went to the robot (the watchdog itself never calls it).
    assert gateway.status_reads == reads_before
    assert gateway.sent == []
    assert (await run.mission()).state is MissionState.IN_PROGRESS  # nothing changed


async def test_finished_missions_are_not_watched(
    run: Run, dispatcher: Dispatcher, db_session: AsyncSession
) -> None:
    await run.read(wait_remaining_time=60.0)
    await run.read(wait_remaining_time=1.5)
    await run.read(current_destination_index=1)
    await run.read(current_destination_index=1, occupied=False)
    assert (await run.mission()).state is MissionState.COMPLETED

    run.clock.advance(timedelta(hours=2))

    assert await run.telemetry.watch_stuck_missions() == 0


@pytest.mark.parametrize("held", [False, True])
async def test_a_parking_trip_records_its_arrival_and_has_no_stop_outcome(
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    telemetry: Telemetry,
    clock: FixedClock,
    held: bool,
) -> None:
    """P5B note: the destination of a parking mission is not a delivery stop (nothing is
    handed over), so it gets an arrival time and no PENDING outcome."""
    from app.modules.fleet import service as fleet_service
    from app.modules.fleet import views
    from app.modules.fleet.models import RobotDestination
    from tests.factories import make_robot

    robot = await make_robot(db_session)
    robot.on_hold = held  # P6C: an admin's send-home also takes a held robot home
    await db_session.commit()
    robot_id = robot.id
    home = await db_session.get(RobotDestination, robot.return_destination_id)
    assert home is not None
    home_point = {"x": home.x, "y": home.y, "yaw": 0.0, "name": home.name}
    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.parking,
        [fleet_service.PlannedStop(home.id, None, [])],
    )
    await db_session.commit()
    mission_id = mission.id
    assert (await dispatch_mission(worker_sessions, FakeGateway(), mission_id, LIMITS)).outcome == (
        "dispatched"
    )

    def reading(**changes: Any) -> RobotStatus:
        base = status(last_mission_type="parking", x=40.0, y=40.0).model_dump()
        base["current_mission_destinations"] = [home_point]
        return RobotStatus.model_validate(base | changes)

    clock.advance(timedelta(seconds=2))
    await telemetry.apply(robot_id, reading(occupied=True), clock.now())  # driving home
    clock.advance(timedelta(seconds=30))
    await telemetry.apply(robot_id, reading(occupied=False, x=home.x, y=home.y), clock.now())

    detail = await views.mission_detail(db_session, mission_id)
    assert detail.state is MissionState.COMPLETED
    (stop,) = detail.stops
    assert stop.arrived_at == clock.now()
    assert stop.outcome is None
    db_session.expire_all()
    at_home = await db_session.get(Robot, robot_id)
    # Still held: planning waits for the admin's release.
    assert at_home is not None and at_home.on_hold is held
