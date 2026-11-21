"""Planning runs: triggers → snapshot → planner → validation → apply (no robot contacted)."""

import asyncio
import uuid
from datetime import time, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.planner.factory import ReferencePlanner
from app.adapters.planner.schemas import (
    ChargingOut,
    MissionOut,
    PlanRequest,
    PlanResponse,
    StopOut,
)
from app.adapters.robots.base import Destination, MissionKind, RobotRef, RobotStatus
from app.core.clock import FixedClock
from app.core.config import Settings, get_settings
from app.core.outbox import OutboxEvent
from app.modules.customers.models import Building, TimeWindow
from app.modules.fleet import handlers as fleet_handlers
from app.modules.fleet.models import AccessCode, Mission, MissionStop, Robot, RobotDestination
from app.modules.fleet.schemas import MissionState, MissionType, RobotModel, RobotState, Shelf
from app.modules.parcels.models import Parcel
from app.modules.parcels.schemas import ParcelState
from app.modules.planning import service
from app.modules.planning.models import PlanningRun, PlanningTriggerRow
from app.modules.planning.schemas import PlanningRunStatus, PlanningTrigger
from app.seed import seed_campus
from app.workers.dispatcher import Dispatcher, SessionFactory
from app.workers.orchestrator import Orchestrator
from tests.factories import make_user
from tests.modules.notifications.helpers import drain, outbox_rows, parcel_at_depot

IDLE_AT_DEPOT: dict[str, Any] = {
    "current_mission_destinations": [],
    "x": 0.0,
    "y": 0.0,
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


class StatusGateway:
    """Read-only double: answers each robot's status; any command is a test failure."""

    def __init__(self) -> None:
        self.statuses: dict[str, RobotStatus | None] = {}
        self.sent: list[str] = []

    async def get_status(self, robot: RobotRef) -> RobotStatus:
        status = self.statuses.get(robot.name, RobotStatus.model_validate(IDLE_AT_DEPOT))
        if status is None:
            from app.adapters.robots.base import RobotUnavailable

            raise RobotUnavailable("down", maybe_sent=False)
        return status

    async def execute_mission(
        self,
        robot: RobotRef,
        destinations: list[Destination],
        mission_type: MissionKind,
        access_code: str | None = None,
    ) -> None:
        self.sent.append(robot.name)

    async def stop_mission(self, robot: RobotRef) -> None:
        raise AssertionError("planning never stops robots")

    async def say(self, robot: RobotRef, message: str) -> None:
        raise AssertionError("planning never speaks")

    async def list_destinations(self, robot: RobotRef) -> list[Destination]:
        raise AssertionError("not used")


class World:
    def __init__(
        self,
        session: AsyncSession,
        sessions: SessionFactory,
        client: AsyncClient,
        clock: FixedClock,
    ) -> None:
        self.session, self.sessions, self.client, self.clock = session, sessions, client, clock
        self.gateway = StatusGateway()
        self.settings: Settings = get_settings()

    async def robot(self, name: str, model: str = "TR3", **kw: Any) -> uuid.UUID:
        depot = await self._dest("DEPOT")
        charger = await self._dest("CHARGER_1")
        robot = Robot(
            name=name,
            model=RobotModel(model),
            namespace=None,
            base_url="http://fake-robot-1:18080",
            open_shelves=3 if model == "TR3" else 1,
            locked_compartments=0 if model == "TR3" else 1,
            max_speed_mps=1.2,
            battery_capacity_wh=576,
            return_destination_id=depot.id,
            charging_destination_id=charger.id,
            state=kw.pop("state", RobotState.IDLE),
            battery_pct=90,
            x=0.0,
            y=0.0,
            **kw,
        )
        self.session.add(robot)
        await self.session.commit()
        return robot.id

    async def _dest(self, name: str) -> RobotDestination:
        d = await self.session.scalar(select(RobotDestination).where(RobotDestination.name == name))
        assert d is not None
        return d

    async def parcel(self, building: str = "B1", **kw: Any) -> str:
        b = await self.session.scalar(select(Building).where(Building.name.startswith(building)))
        customer = await make_user(self.session, building=b)
        parcel_id, _, _ = await parcel_at_depot(
            self.client, self.session, customer, code=f"PL-{uuid.uuid4().hex[:6]}"
        )
        if kw:
            await self.session.execute(
                update(Parcel).where(Parcel.id == uuid.UUID(parcel_id)).values(**kw)
            )
            await self.session.commit()
        return parcel_id

    async def plan(self, planner: Any = None, **settings: Any) -> PlanningRun:
        cfg = self.settings.model_copy(update=settings) if settings else self.settings
        run_id = await service.run_planning(
            self.sessions, planner or ReferencePlanner(), self.gateway, cfg
        )
        assert run_id is not None
        self.session.expire_all()
        run = await self.session.get(PlanningRun, run_id)
        assert run is not None
        return run

    async def trigger(self, kind: PlanningTrigger = PlanningTrigger.Manual, **kw: Any) -> None:
        await service.add_trigger(self.session, kind, **kw)
        await self.session.commit()

    async def parcel_state(self, parcel_id: str) -> ParcelState:
        self.session.expire_all()
        state = await self.session.scalar(
            select(Parcel.state).where(Parcel.id == uuid.UUID(parcel_id))
        )
        assert state is not None
        return state

    async def missions(self) -> list[Mission]:
        self.session.expire_all()
        return list(await self.session.scalars(select(Mission)))


@pytest.fixture
async def world(
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    client: AsyncClient,
    clock: FixedClock,
) -> World:
    await seed_campus(db_session)
    await db_session.commit()
    return World(db_session, worker_sessions, client, clock)


class Scripted:
    """A planner that answers what the test says (to try invalid plans)."""

    name = "reference"

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.requests: list[PlanRequest] = []

    async def plan(self, request: PlanRequest) -> PlanResponse:
        self.requests.append(request)
        result = self.answer(request) if callable(self.answer) else self.answer
        if isinstance(result, BaseException):
            raise result
        return result


# ---------- a normal run ----------


async def test_a_trigger_becomes_a_run_that_plans_missions(world: World) -> None:
    robot_id = await world.robot("tr3-a")
    p1, p2 = await world.parcel("B1"), await world.parcel("B3")
    await world.trigger(PlanningTrigger.ParcelsArrived)

    run = await world.plan()

    assert run.status is PlanningRunStatus.SUCCEEDED and not run.dry_run
    assert run.trigger_event is PlanningTrigger.ParcelsArrived
    assert run.missions_planned == 1 and run.parcels_assigned == 2
    assert run.request["robots"][0]["id"] == str(robot_id)
    assert run.response is not None and run.duration_ms is not None
    run_id, mission_ids = run.id, list(run.mission_ids)
    (mission,) = await world.missions()
    mission_id = mission.id
    assert mission.state is MissionState.PLANNED and mission.planning_run_id == run_id
    assert mission_ids == [mission_id]
    assert {await world.parcel_state(p) for p in (p1, p2)} == {ParcelState.ASSIGNED}
    (planned,) = await outbox_rows(world.session, "MissionPlanned")
    assert planned.payload["mission_id"] == str(mission_id)
    assert world.gateway.sent == []  # planning never sends: dispatch does


async def test_planned_missions_go_out_through_the_existing_dispatch_path(
    world: World, dispatcher: Dispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: world.gateway)
    await world.robot("tr3-a")
    parcel = await world.parcel("B2")
    await world.trigger()
    await world.plan()

    await drain(dispatcher)

    (mission,) = await world.missions()
    assert mission.state is MissionState.DISPATCHED
    assert world.gateway.sent == ["tr3-a"]
    assert await world.parcel_state(parcel) is ParcelState.OUT_FOR_DELIVERY


async def test_triggers_are_coalesced_into_one_run(world: World) -> None:
    await world.robot("tr3-a")
    await world.parcel("B1")
    for kind in (
        PlanningTrigger.ParcelsArrived,
        PlanningTrigger.RobotIdle,
        PlanningTrigger.BatteryLow,
        PlanningTrigger.Manual,
        PlanningTrigger.TimeWindowUpdated,
    ):
        await world.trigger(kind)
    orchestrator = Orchestrator(world.sessions, ReferencePlanner(), world.gateway, world.settings)

    assert await orchestrator.step(debounce=False) is True
    assert await orchestrator.step(debounce=False) is False  # nothing left

    (run,) = list(await world.session.scalars(select(PlanningRun)))
    assert run.coalesced_triggers == 5
    assert await service.pending_triggers(world.session) == 0


async def test_a_dry_run_plans_and_validates_but_creates_nothing(world: World) -> None:
    await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    await world.trigger(dry_run=True)

    run = await world.plan()

    assert run.dry_run and run.status is PlanningRunStatus.SUCCEEDED
    assert run.missions_planned == 1 and run.mission_ids == []
    assert await world.missions() == []
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT


async def test_a_real_trigger_makes_a_merged_run_real(world: World) -> None:
    await world.robot("tr3-a")
    await world.parcel("B1")
    await world.trigger(dry_run=True)
    await world.trigger(PlanningTrigger.ParcelsArrived)

    assert (await world.plan()).dry_run is False


# ---------- nothing to do ----------


async def test_without_an_idle_robot_the_run_is_skipped_and_the_planner_not_called(
    world: World,
) -> None:
    await world.robot("busy", state=RobotState.DELIVERING)
    await world.parcel("B1")
    await world.trigger()
    planner = Scripted(AssertionError("must not be called"))

    run = await world.plan(planner)

    assert run.status is PlanningRunStatus.SKIPPED and planner.requests == []
    assert len(run.unassigned_parcel_ids) == 1


async def test_a_robot_away_from_its_depot_is_not_offered(world: World) -> None:
    await world.robot("tr3-a")
    world.gateway.statuses["tr3-a"] = RobotStatus.model_validate(
        IDLE_AT_DEPOT | {"x": -2.5, "y": 1.2}  # still at its charger
    )
    await world.parcel("B1")
    await world.trigger()

    run = await world.plan()

    assert run.request["robots"][0]["state"] == "charging"
    assert run.status is PlanningRunStatus.SKIPPED


async def test_a_robot_that_does_not_answer_is_left_out(world: World) -> None:
    await world.robot("tr3-a")
    world.gateway.statuses["tr3-a"] = None
    await world.parcel("B1")
    await world.trigger()

    run = await world.plan()

    assert run.request["robots"] == [] and run.status is PlanningRunStatus.SKIPPED


# ---------- what the planner is told ----------


async def test_only_plannable_parcels_reach_the_planner(world: World) -> None:
    await world.robot("tr3-a")
    ok = await world.parcel("B1")
    worn_out = await world.parcel("B2", attempts=2, on_hold=True)  # D18 retry limit reached
    released = await world.parcel("B3", attempts=2)  # an admin released it for one more try
    await world.trigger()

    run = await world.plan()

    ids = {p["id"] for p in run.request["parcels"]}
    assert ok in ids and released in ids and worn_out not in ids


async def test_time_windows_are_sent_as_absolute_times_for_the_day(world: World) -> None:
    await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    customer_id = await world.session.scalar(
        select(Parcel.customer_id).where(Parcel.id == uuid.UUID(parcel))
    )
    world.session.add(
        TimeWindow(
            customer_id=customer_id,
            weekday=world.clock.now().weekday(),
            start_time=time(14, 0),
            end_time=time(16, 0),
        )
    )
    await world.session.commit()
    await world.trigger()

    run = await world.plan()

    (sent,) = [p for p in run.request["parcels"] if p["id"] == parcel]
    # 14:00-16:00 Rome on 2026-11-20 is 13:00-15:00 UTC; planning time is 09:00 UTC.
    assert sent["time_windows"] == [
        {"start": "2026-11-20T13:00:00Z", "end": "2026-11-20T15:00:00Z"}
    ]
    assert run.status is PlanningRunStatus.SKIPPED  # outside the window: nothing to plan
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT


async def test_the_energy_level_and_limits_are_sent(world: World) -> None:
    """L(t) comes from the EnergyProvider: 10:00 campus time is level 4 in the default
    schedule; after an admin makes the whole day level 2, level 2."""
    from app.modules.energy import service as energy_service
    from app.modules.energy.schemas import EnergySettingsIn

    await world.robot("tr3-a")
    await world.trigger()
    default = (await world.plan()).request["energy"]
    await energy_service.replace_settings(
        world.session,
        EnergySettingsIn.model_validate(
            {
                "thresholds": [
                    {"level": lv, "e_min_pct": 5 * lv, "e_max_pct": 70 + 5 * lv}
                    for lv in (1, 2, 3, 4)
                ],
                "schedule": [{"start": "00:00", "end": "00:00", "level": 2}],
            }
        ),
        None,
    )
    await world.session.commit()
    await world.trigger()
    flat = await world.plan()

    assert default == {"level": 4, "e_min_pct": 20, "e_max_pct": 100}
    assert flat.request["energy"] == {"level": 2, "e_min_pct": 10, "e_max_pct": 80}
    assert flat.request["limits"]["battery_reserve_pct"] == 20


async def test_the_orchestrator_plans_again_when_the_energy_level_changes(world: World) -> None:
    from datetime import timedelta

    orchestrator = Orchestrator(world.sessions, ReferencePlanner(), world.gateway, world.settings)
    assert not await orchestrator.step(debounce=False)  # learns the next boundary (16:00)
    world.clock.advance(timedelta(hours=5, minutes=59))
    assert not await orchestrator.step(debounce=False)
    async with world.sessions() as session:
        assert await service.pending_triggers(session) == 0

    world.clock.advance(timedelta(minutes=2))
    await orchestrator.step(debounce=False)  # boundary passed: a trigger is queued

    async with world.sessions() as session:
        kinds = list(await session.scalars(select(PlanningTriggerRow.kind)))
    assert PlanningTrigger.EnergyLevelChanged in kinds


# ---------- the plan is checked, never trusted ----------


def _one_mission(robot_id: str, stops: list[StopOut]) -> PlanResponse:
    return PlanResponse(
        contract_version="0.1",
        missions=[
            MissionOut(robot_id=robot_id, stops=[*stops, StopOut(building="DEPOT", is_return=True)])
        ],
    )


async def test_an_invalid_plan_is_rejected_and_stored_with_its_problems(world: World) -> None:
    robot_id = await world.robot("tr3-a")
    locked = await world.parcel("B1", requires_locked=True)
    building = await world.session.scalar(select(Building.id).where(Building.name.startswith("B1")))
    await world.trigger()
    bad = _one_mission(
        str(robot_id), [StopOut(building=str(building), shelf="top", parcel_ids=[locked])]
    )

    run = await world.plan(Scripted(bad))

    assert run.status is PlanningRunStatus.REJECTED
    assert any("locked_parcel_on_open_robot" in e for e in run.validation_errors)
    assert all(e.startswith("tr3-a: ") for e in run.validation_errors)
    assert await world.missions() == []
    assert await world.parcel_state(locked) is ParcelState.AT_DEPOT
    alerts = [a.payload["code"] for a in await outbox_rows(world.session, "AdminAlertRaised")]
    assert "plan_rejected" in alerts


@pytest.mark.parametrize(
    "mutate",
    [
        lambda rid, bid, pid: _one_mission(
            "not-a-robot", [StopOut(building=bid, shelf="top", parcel_ids=[pid])]
        ),
        lambda rid, bid, pid: _one_mission(
            rid, [StopOut(building="nowhere", shelf="top", parcel_ids=[pid])]
        ),
        lambda rid, bid, pid: _one_mission(
            rid, [StopOut(building=bid, shelf="top", parcel_ids=["made-up"])]
        ),
        lambda rid, bid, pid: _one_mission(
            rid, [StopOut(building=bid, shelf="top", parcel_ids=[])]
        ),
        lambda rid, bid, pid: PlanResponse(
            contract_version="0.1",
            missions=[
                MissionOut(
                    robot_id=rid, stops=[StopOut(building=bid, shelf="top", parcel_ids=[pid])]
                )
            ],
        ),
    ],
    ids=["unknown robot", "unknown building", "unknown parcel", "empty stop", "no return stop"],
)
async def test_contract_violations_are_rejected(world: World, mutate: Any) -> None:
    robot_id = await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    building = await world.session.scalar(select(Building.id).where(Building.name.startswith("B1")))
    await world.trigger()

    run = await world.plan(Scripted(mutate(str(robot_id), str(building), parcel)))

    assert run.status is PlanningRunStatus.REJECTED
    assert any("planner_" in e for e in run.validation_errors)
    assert await world.missions() == []


async def test_a_parcel_planned_twice_is_accepted_once(world: World) -> None:
    a = await world.robot("tr3-a")
    b = await world.robot("tr3-b")
    parcel = await world.parcel("B1")
    building = str(
        await world.session.scalar(select(Building.id).where(Building.name.startswith("B1")))
    )
    stop = StopOut(building=building, shelf="top", parcel_ids=[parcel])
    twice = PlanResponse(
        contract_version="0.1",
        missions=[
            MissionOut(robot_id=str(a), stops=[stop, StopOut(building="DEPOT", is_return=True)]),
            MissionOut(robot_id=str(b), stops=[stop, StopOut(building="DEPOT", is_return=True)]),
        ],
    )
    await world.trigger()

    run = await world.plan(Scripted(twice))

    assert run.missions_planned == 1
    assert any("planner_parcel_twice" in e for e in run.validation_errors)


async def test_a_locked_parcel_is_planned_on_the_tr4_with_one_access_code(world: World) -> None:
    await world.robot("tr4-a", "TR4")
    locked = await world.parcel("B2", requires_locked=True)
    await world.trigger()

    run = await world.plan()
    stored = str(run.request) + str(run.response)

    assert run.status is PlanningRunStatus.SUCCEEDED and run.validation_errors == []
    assert await world.parcel_state(locked) is ParcelState.ASSIGNED
    (mission,) = await world.missions()
    stops = list(
        await world.session.scalars(
            select(MissionStop)
            .where(MissionStop.mission_id == mission.id)
            .order_by(MissionStop.seq)
        )
    )
    assert [s.shelf for s in stops] == [Shelf.locked, None]
    (code,) = (await world.session.scalars(select(AccessCode))).all()
    assert code.stop_id == stops[0].id and code.expires_at is None
    # The stored request/response of the run never contain it.
    assert code.code_encrypted and code.code_encrypted not in stored


async def test_locked_parcels_wait_on_real_robots_until_b1(world: World) -> None:
    await world.robot("tr4-a", "TR4")
    locked = await world.parcel("B2", requires_locked=True)
    await world.trigger()

    run = await world.plan(robot_mode="lan", planning_enabled=True)

    assert locked not in {p["id"] for p in run.request["parcels"]}
    assert uuid.UUID(locked) in run.unassigned_parcel_ids
    assert await world.parcel_state(locked) is ParcelState.AT_DEPOT


async def test_the_same_refusal_alerts_once_not_at_every_run(world: World) -> None:
    robot_id = await world.robot("tr3-a")
    heavy = await world.parcel("B1", weight_kg=12.0)  # too heavy for a TR3 shelf
    building = await world.session.scalar(select(Building.id).where(Building.name.startswith("B1")))
    bad = _one_mission(
        str(robot_id), [StopOut(building=str(building), shelf="top", parcel_ids=[heavy])]
    )
    for _ in range(3):
        await world.trigger()
        run = await world.plan(Scripted(bad))
        assert run.status is PlanningRunStatus.REJECTED

    alerts = [a.payload["code"] for a in await outbox_rows(world.session, "AdminAlertRaised")]
    assert alerts == ["plan_rejected"]


# ---------- failures and races ----------


async def test_a_planner_error_fails_the_run_without_changing_anything(world: World) -> None:
    await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    await world.trigger()

    run = await world.plan(Scripted(RuntimeError("boom http://planner:8100 secret")))

    assert run.status is PlanningRunStatus.FAILED
    assert run.error == "planner error (RuntimeError)"  # never the exception text
    assert await world.missions() == []
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT
    alerts = [a.payload["code"] for a in await outbox_rows(world.session, "AdminAlertRaised")]
    assert alerts == ["planner_failed"]


async def test_a_planner_timeout_fails_the_run(world: World) -> None:
    await world.robot("tr3-a")
    await world.parcel("B1")
    await world.trigger()

    class Slow:
        name = "reference"

        async def plan(self, request: PlanRequest) -> PlanResponse:
            await asyncio.sleep(5)
            raise AssertionError("unreachable")

    run = await world.plan(Slow(), planner_timeout_s=0.05)

    assert run.status is PlanningRunStatus.FAILED and run.error == "planner timed out"
    assert await world.missions() == []


async def test_a_stale_part_of_the_plan_is_dropped(world: World) -> None:
    robot_id = await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    await world.trigger()

    class BusyMeanwhile:
        """The robot gets busy while the planner thinks."""

        name = "reference"

        async def plan(self, request: PlanRequest) -> PlanResponse:
            from app.adapters.planner import reference

            await world.session.execute(
                update(Robot).where(Robot.id == robot_id).values(state=RobotState.DELIVERING)
            )
            await world.session.commit()
            return reference.plan(request)

    run = await world.plan(BusyMeanwhile())

    assert "tr3-a: stale_robot_busy" in run.validation_errors
    assert await world.missions() == []
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT


async def test_an_interrupted_run_is_failed_and_its_reason_queued_again(world: World) -> None:
    world.session.add(
        PlanningRun(
            status=PlanningRunStatus.RUNNING,
            trigger_event=PlanningTrigger.ParcelsArrived,
            coalesced_triggers=1,
            planner="reference",
            started_at=world.clock.now(),
            request={},
            validation_errors=[],
            mission_ids=[],
            unassigned_parcel_ids=[],
        )
    )
    await world.session.commit()

    assert await service.recover_interrupted(world.sessions) == 1

    world.session.expire_all()
    run = await world.session.scalar(select(PlanningRun))
    assert run is not None and run.status is PlanningRunStatus.FAILED
    pending = list(
        await world.session.scalars(
            select(PlanningTriggerRow.kind).where(PlanningTriggerRow.run_id.is_(None))
        )
    )
    assert pending == [PlanningTrigger.ParcelsArrived]


# ---------- charging decisions ----------


async def test_charging_decisions_are_recorded_but_not_sent_by_default(world: World) -> None:
    await world.robot("tr3-a")
    world.gateway.statuses["tr3-a"] = RobotStatus.model_validate(
        IDLE_AT_DEPOT | {"battery_percentage": 15.0}
    )
    await world.trigger(PlanningTrigger.BatteryLow)

    run = await world.plan()

    assert run.charging_decisions == 1 and run.status is PlanningRunStatus.SUCCEEDED
    assert run.response is not None
    assert run.response["charging"][0]["action"] == "start"
    assert await world.missions() == []


async def test_with_auto_charge_a_validated_parking_mission_is_planned(world: World) -> None:
    await world.robot("tr3-a")
    world.gateway.statuses["tr3-a"] = RobotStatus.model_validate(
        IDLE_AT_DEPOT | {"battery_percentage": 15.0}
    )
    await world.trigger(PlanningTrigger.BatteryLow)

    await world.plan(planning_auto_charge=True)  # fake mode: B3 gate open

    (mission,) = await world.missions()
    assert mission.type is MissionType.parking and mission.state is MissionState.PLANNED


async def test_auto_charge_on_real_robots_stays_closed_until_b3(world: World) -> None:
    await world.robot("tr3-a")
    world.gateway.statuses["tr3-a"] = RobotStatus.model_validate(
        IDLE_AT_DEPOT | {"battery_percentage": 15.0}
    )
    await world.trigger(PlanningTrigger.BatteryLow)

    await world.plan(planning_auto_charge=True, robot_mode="lan")

    assert await world.missions() == []


# ---------- back home after charging (P5) ----------


async def _idle_at_charger(world: World, name: str, battery: float) -> uuid.UUID:
    robot_id = await world.robot(name)
    charger = await world._dest("CHARGER_1")
    world.gateway.statuses[name] = RobotStatus.model_validate(
        IDLE_AT_DEPOT | {"x": charger.x, "y": charger.y, "battery_percentage": battery}
    )
    await world.trigger(PlanningTrigger.RobotIdle)
    return robot_id


async def test_a_charged_robot_at_its_charger_is_sent_home(world: World) -> None:
    await _idle_at_charger(world, "tr3-a", battery=100.0)

    run = await world.plan()
    run_status, run_missions = run.status, list(run.mission_ids)

    (mission,) = await world.missions()
    assert mission.type is MissionType.parking and mission.state is MissionState.PLANNED
    home = await world._dest("DEPOT")
    stops = (
        await world.session.scalars(select(MissionStop).where(MissionStop.mission_id == mission.id))
    ).all()
    assert [s.destination_id for s in stops] == [home.id]
    assert run_status is PlanningRunStatus.SUCCEEDED and run_missions == [mission.id]
    assert world.gateway.sent == []  # planning plans; dispatch sends


async def test_a_robot_still_below_e_max_stays_at_its_charger(world: World) -> None:
    await _idle_at_charger(world, "tr3-a", battery=50.0)

    await world.plan()

    assert await world.missions() == []


@pytest.mark.parametrize(
    "settings",
    [{"robot_mode": "lan", "planning_enabled": True}, {"planning_enabled": False}],
    ids=["real robots wait for B3", "dry run"],
)
async def test_no_trip_home_without_b3_or_in_a_dry_run(
    world: World, settings: dict[str, Any]
) -> None:
    await _idle_at_charger(world, "tr3-a", battery=100.0)

    await world.plan(**settings)

    assert await world.missions() == []


# ---------- triggers from events ----------


async def test_domain_events_queue_planning_triggers(
    world: World, dispatcher: Dispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import outbox
    from app.modules.fleet.events import RobotStateChanged
    from app.modules.logistics.events import ParcelsArrived

    robot_id = await world.robot("tr3-a")
    outbox.add(world.session, ParcelsArrived(van_arrival_id=uuid.uuid4(), parcel_ids=[]))
    outbox.add(
        world.session, RobotStateChanged(robot_id=robot_id, from_state="ERROR", to_state="IDLE")
    )
    outbox.add(
        world.session,
        RobotStateChanged(robot_id=robot_id, from_state="IDLE", to_state="DELIVERING"),
    )
    await world.session.commit()

    await drain(dispatcher)

    kinds = list(
        await world.session.scalars(select(PlanningTriggerRow.kind).order_by(PlanningTriggerRow.id))
    )
    assert PlanningTrigger.ParcelsArrived in kinds and kinds.count(PlanningTrigger.RobotIdle) == 1


async def test_waiting_parcels_are_rescanned_periodically(world: World) -> None:
    await world.parcel("B1")
    orchestrator = Orchestrator(world.sessions, ReferencePlanner(), world.gateway, world.settings)

    assert await orchestrator.step(debounce=False) is False  # first look: queues a rescan
    count = await world.session.scalar(select(func.count()).select_from(PlanningTriggerRow))
    assert count == 1
    world.clock.advance(timedelta(minutes=1))
    await orchestrator.step(debounce=False)  # runs it
    await orchestrator.step(debounce=False)  # not due again yet
    count = await world.session.scalar(select(func.count()).select_from(PlanningTriggerRow))
    assert count == 1


async def test_an_outbox_row_for_each_run_update(world: World) -> None:
    await world.robot("tr3-a")
    await world.trigger()
    await world.plan()
    rows = await world.session.scalar(
        select(func.count())
        .select_from(OutboxEvent)
        .where(OutboxEvent.type == "PlanningRunUpdated")
    )
    assert rows == 2  # started, finished


# ---------- safety review: holds, off-switch, settling, hostile plans ----------


async def test_a_held_robot_is_not_offered_to_the_planner(world: World) -> None:
    await world.robot("tr3-a", on_hold=True, hold_reason="stopped_by_admin")
    await world.parcel("B1")
    await world.trigger()

    run = await world.plan()

    assert run.request["robots"] == [] and run.status is PlanningRunStatus.SKIPPED


async def test_a_robot_just_back_to_idle_waits_for_the_settling_time(world: World) -> None:
    await world.robot("tr3-a", state_since=world.clock.now() - timedelta(seconds=5))
    await world.parcel("B1")
    await world.trigger()

    run = await world.plan(planning_idle_settle_seconds=20)

    assert run.request["robots"][0]["state"] == "charging"  # not offered as idle
    assert await world.missions() == []


async def test_with_planning_switched_off_runs_are_dry(world: World) -> None:
    await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    await world.trigger(PlanningTrigger.ParcelsArrived)

    run = await world.plan(planning_enabled=False)

    assert run.dry_run and run.missions_planned == 1 and run.error == service.PLANNING_DISABLED
    assert await world.missions() == []
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT


def test_planning_is_off_by_default_for_real_robots() -> None:
    settings = get_settings()
    assert settings.model_copy(update={"robot_mode": "lan"}).planning_active is False
    assert settings.model_copy(update={"robot_mode": "fake"}).planning_active is True
    assert settings.model_copy(update={"robot_mode": "cloud"}).loading_confirmation_required


async def test_a_dry_run_trigger_never_becomes_a_real_run(world: World) -> None:
    await world.robot("tr3-a")
    await world.parcel("B1")
    await world.trigger(dry_run=True)
    await world.trigger(PlanningTrigger.ParcelsArrived)

    first = await world.plan()
    first_facts = (first.dry_run, first.coalesced_triggers)
    second = await world.plan()

    assert first_facts == (False, 1)
    assert (second.dry_run, second.coalesced_triggers) == (True, 1)


async def test_a_robot_with_a_planned_mission_is_not_offered_again(world: World) -> None:
    await world.robot("tr3-a")
    await world.parcel("B1")
    await world.trigger()
    await world.plan()  # PLANNED, not yet dispatched
    await world.parcel("B2")
    await world.trigger()

    run = await world.plan()

    assert run.request["robots"][0]["state"] == "delivering"
    assert len(await world.missions()) == 1


@pytest.mark.parametrize(
    ("answer", "problem"),
    [
        (
            lambda rid, bid, pid: _one_mission(rid, [StopOutWithParcels(bid, [pid, pid])]),
            "planner_parcel_twice",
        ),
        (
            lambda rid, bid, pid: _one_mission(
                rid, [StopOutWithParcels(bid, [pid]) for _ in range(4)]
            ),
            "planner_too_many_stops",
        ),
        (
            lambda rid, bid, pid: PlanResponse(contract_version="9.9", missions=[]),
            "contract_version",
        ),
    ],
    ids=["same parcel twice in one mission", "more than 3 stops", "unknown contract version"],
)
async def test_hostile_or_garbled_plans_are_refused(
    world: World, answer: Any, problem: str
) -> None:
    robot_id = await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    building = await world.session.scalar(select(Building.id).where(Building.name.startswith("B1")))
    await world.trigger()

    run = await world.plan(
        Scripted(answer(str(robot_id), str(building), parcel)), parcels_per_shelf=2
    )

    assert any(problem in e for e in run.validation_errors), run.validation_errors
    assert await world.missions() == []
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT


def StopOutWithParcels(building: str, parcels: list[str]) -> StopOut:
    return StopOut(building=building, shelf="top", parcel_ids=parcels)


async def test_a_robot_with_unusable_values_is_left_out_not_the_whole_run(world: World) -> None:
    await world.robot("weird")
    await world.robot("fine")
    world.gateway.statuses["weird"] = RobotStatus.model_validate(
        IDLE_AT_DEPOT | {"battery_percentage": 140.0}
    )
    await world.parcel("B1")
    await world.trigger()

    run = await world.plan()

    assert [r["name"] for r in run.request["robots"]] == ["fine"]
    assert run.status is PlanningRunStatus.SUCCEEDED


async def test_a_robot_given_a_mission_is_not_also_sent_to_charge(world: World) -> None:
    robot_id = await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    building = str(
        await world.session.scalar(select(Building.id).where(Building.name.startswith("B1")))
    )
    both = _one_mission(
        str(robot_id), [StopOut(building=building, shelf="top", parcel_ids=[parcel])]
    )
    both.charging = [ChargingOut(robot_id=str(robot_id), action="start", target_pct=100)]
    await world.trigger()

    await world.plan(Scripted(both), planning_auto_charge=True)

    (mission,) = await world.missions()
    assert mission.type is MissionType.delivery


async def test_a_robot_still_settling_is_planned_as_soon_as_it_has_settled(world: World) -> None:
    """The trigger that made it idle is used up by the run that skipped it: the orchestrator
    must come back by itself, not wait for the periodic rescan."""
    await world.robot("tr3-a", state_since=world.clock.now() - timedelta(seconds=5))
    await world.parcel("B1")
    await world.trigger(PlanningTrigger.RobotIdle)
    cfg = world.settings.model_copy(update={"planning_idle_settle_seconds": 20})
    orchestrator = Orchestrator(world.sessions, ReferencePlanner(), world.gateway, cfg)
    orchestrator._last_rescan = world.clock.now()  # no rescan in this test

    assert await orchestrator.step(debounce=False) is True  # skipped: still settling
    assert await world.missions() == []
    world.clock.advance(timedelta(seconds=10))
    assert await orchestrator.step(debounce=False) is False  # not yet
    world.clock.advance(timedelta(seconds=6))
    assert await orchestrator.step(debounce=False) is False  # wakes itself: queues a trigger
    assert await orchestrator.step(debounce=False) is True

    assert len(await world.missions()) == 1


# ---------- PLANNER_MODE=http ----------


def _http_planner(world: World, respond: Any, calls: list[httpx.Request]) -> Any:
    from app.adapters.planner.http_client import HttpPlanner

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        result = respond(request)
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[no-any-return]

    cfg = world.settings.model_copy(update={"planner_url": "http://planner.test:8100"})
    return HttpPlanner(cfg, transport=httpx.MockTransport(handler))


async def test_an_http_planner_plans_like_the_reference_one(world: World) -> None:
    from app.adapters.planner import reference
    from app.adapters.planner.schemas import PlanRequest

    await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    await world.trigger()
    calls: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        plan = reference.plan(PlanRequest.model_validate_json(request.content))
        return httpx.Response(200, json=plan.model_dump(mode="json"))

    run = await world.plan(_http_planner(world, answer, calls))

    assert (run.status, run.planner, run.missions_planned) == (
        PlanningRunStatus.SUCCEEDED,
        "http",
        1,
    )
    assert len(calls) == 1
    assert await world.parcel_state(parcel) is ParcelState.ASSIGNED


@pytest.mark.parametrize(
    ("respond", "error"),
    [
        (lambda r: httpx.Response(503), "planner failed: the planner answered HTTP 503"),
        (
            lambda r: httpx.ReadTimeout("slow", request=r),
            "planner failed: the planner did not answer in time",
        ),
        (
            lambda r: httpx.Response(200, text="{not json"),
            "planner failed: the planner's answer is not JSON",
        ),
    ],
    ids=["503", "timeout", "malformed"],
)
async def test_an_http_planner_failure_ends_the_run_visibly_and_changes_nothing(
    world: World, respond: Any, error: str
) -> None:
    await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    await world.trigger()
    calls: list[httpx.Request] = []

    run = await world.plan(_http_planner(world, respond, calls))

    assert (run.status, run.error) == (PlanningRunStatus.FAILED, error)
    assert len(calls) == 1  # never retried within the run
    assert await world.missions() == []
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT
    alerts = [a.payload["code"] for a in await outbox_rows(world.session, "AdminAlertRaised")]
    assert alerts == ["planner_failed"]


async def test_parcels_listed_on_the_return_stop_are_refused(world: World) -> None:
    robot_id = await world.robot("tr3-a")
    parcel = await world.parcel("B1")
    other = await world.parcel("B1")
    building = await world.session.scalar(select(Building.id).where(Building.name.startswith("B1")))
    await world.trigger()
    sneaky = PlanResponse(
        contract_version="0.1",
        missions=[
            MissionOut(
                robot_id=str(robot_id),
                stops=[
                    StopOut(building=str(building), shelf="top", parcel_ids=[parcel]),
                    StopOut(building="DEPOT", is_return=True, parcel_ids=[other]),
                ],
            )
        ],
    )

    run = await world.plan(Scripted(sneaky))

    assert run.status is PlanningRunStatus.REJECTED
    assert any("planner_parcels_on_return_stop" in e for e in run.validation_errors)
    assert uuid.UUID(other) in run.unassigned_parcel_ids
    assert await world.parcel_state(parcel) is ParcelState.AT_DEPOT


async def test_a_huge_planner_answer_is_stored_as_a_summary(world: World) -> None:
    await world.robot("tr3-a")
    await world.trigger()
    chatty = PlanResponse(
        contract_version="0.1",
        missions=[],
        unassigned_parcel_ids=[f"p-{i}" for i in range(30_000)],
        meta={"debug": "x" * 50_000},
    )
    small = PlanResponse(contract_version="0.1", meta={"debug": "x" * 50_000})

    big_run = await world.plan(Scripted(chatty))
    big = big_run.response
    await world.trigger()
    small_run = await world.plan(Scripted(small))

    assert big["truncated"] is True and big["unassigned_parcel_ids"] == 30_000
    assert small_run.response["meta"] == {
        "truncated": True,
        "bytes": small_run.response["meta"]["bytes"],
    }
