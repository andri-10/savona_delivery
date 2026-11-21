"""Robots config and seed, robot/mission state machines, planning a mission."""

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.outbox import OutboxEvent
from app.modules.fleet import service as fleet_service
from app.modules.fleet.models import Mission, MissionStop, Robot
from app.modules.fleet.robots_config import RobotConfig, load_robots_config
from app.modules.fleet.schemas import MissionState, MissionType, RobotState, Shelf
from app.modules.fleet.service import MISSION_FLOW, ROBOT_FLOW, PlannedStop
from app.seed import seed_campus, seed_robots
from tests.factories import make_destination, make_robot

# ---------- config and seed ----------


def test_the_default_fleet_is_two_tr3_and_one_tr4_on_fake_robots() -> None:
    robots = load_robots_config("config/does-not-exist.yaml")

    assert [(r.name, r.model) for r in robots] == [
        ("tr3-1", "TR3"),
        ("tr3-2", "TR3"),
        ("tr4-1", "TR4"),
    ]
    assert [r.base_url for r in robots] == [f"http://fake-robot-{n}:18080" for n in (1, 2, 3)]
    assert {r.charging_destination for r in robots} == {"CHARGER_1", "CHARGER_2", "CHARGER_3"}


@pytest.mark.parametrize(
    "change",
    [
        {"open_shelves": 4},
        {"locked_compartments": 2},
        {"max_speed_mps": 2.0},  # above the manual's 1.2 m/s
        {"base_url": "http://fake-robot-1:18080/path?token=x"},
        {"name": "Bad Name"},
        {"model": "TR5"},
    ],
)
def test_robot_config_rejects_impossible_values(change: dict[str, object]) -> None:
    good = {
        "name": "tr3-9",
        "model": "TR3",
        "base_url": "http://fake-robot-1:18080",
        "open_shelves": 3,
        "locked_compartments": 0,
        "return_destination": "DEPOT",
    }
    RobotConfig.model_validate(good)
    with pytest.raises(ValidationError):
        RobotConfig.model_validate(good | change)


async def test_seeding_robots_is_idempotent_and_keeps_admin_edits(
    db_session: AsyncSession,
) -> None:
    await seed_campus(db_session)
    assert await seed_robots(db_session) == (3, 0)
    tr41 = await db_session.scalar(select(Robot).where(Robot.name == "tr4-1"))
    assert tr41 is not None
    assert (tr41.model, tr41.locked_compartments, tr41.state) == ("TR4", 1, RobotState.OFFLINE)
    tr41.open_shelves = 0  # an admin edit
    await db_session.commit()

    assert await seed_robots(db_session) == (0, 3)
    await db_session.refresh(tr41)
    assert tr41.open_shelves == 0
    assert await db_session.scalar(select(func.count()).select_from(Robot)) == 3


def test_cloud_tokens_come_from_the_environment_only(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = fleet_service.get_settings()
    monkeypatch.setattr(settings, "tactile_token_tr3_1", SecretStr("tok-123456"))

    assert fleet_service.cloud_token_for("tr3-1") == SecretStr("tok-123456")
    assert fleet_service.cloud_token_for("tr3-2") is None  # empty in tests
    assert fleet_service.cloud_token_for("unknown-robot") is None


# ---------- state machines ----------


@pytest.mark.parametrize(
    ("current", "target", "allowed"),
    [
        (RobotState.OFFLINE, RobotState.IDLE, True),
        (RobotState.IDLE, RobotState.DELIVERING, True),
        (RobotState.DELIVERING, RobotState.RETURNING, True),
        (RobotState.RETURNING, RobotState.IDLE, True),
        (RobotState.IDLE, RobotState.GOING_TO_CHARGE, True),
        (RobotState.GOING_TO_CHARGE, RobotState.CHARGING, True),
        (RobotState.CHARGING, RobotState.IDLE, True),
        (RobotState.DELIVERING, RobotState.ERROR, True),
        (RobotState.ERROR, RobotState.IDLE, True),
        (RobotState.IDLE, RobotState.RETURNING, True),  # a parking trip home (P5)
        (RobotState.CHARGING, RobotState.DELIVERING, False),
        (RobotState.ERROR, RobotState.DELIVERING, False),
        (RobotState.RETURNING, RobotState.DELIVERING, False),
    ],
)
def test_robot_state_machine(current: RobotState, target: RobotState, allowed: bool) -> None:
    assert ROBOT_FLOW.can(current, target) is allowed


@pytest.mark.parametrize(
    ("current", "target", "allowed"),
    [
        (MissionState.PLANNED, MissionState.DISPATCHING, True),
        (MissionState.DISPATCHING, MissionState.DISPATCHED, True),
        (MissionState.DISPATCHED, MissionState.IN_PROGRESS, True),
        (MissionState.IN_PROGRESS, MissionState.COMPLETED, True),
        (MissionState.IN_PROGRESS, MissionState.ABORTED, True),
        (MissionState.PLANNED, MissionState.DISPATCHED, False),  # always through the claim
        (MissionState.DISPATCHING, MissionState.PLANNED, False),  # never back to "send again"
        (MissionState.ABORTED, MissionState.PLANNED, False),
        (MissionState.COMPLETED, MissionState.IN_PROGRESS, False),
    ],
)
def test_mission_state_machine(current: MissionState, target: MissionState, allowed: bool) -> None:
    assert MISSION_FLOW.can(current, target) is allowed


async def test_invalid_robot_transitions_raise_409(db_session: AsyncSession) -> None:
    robot = await make_robot(db_session, state=RobotState.CHARGING)

    with pytest.raises(AppError) as err:
        fleet_service.set_robot_state(db_session, robot, RobotState.DELIVERING)
    assert err.value.status == 409
    assert fleet_service.set_robot_state(db_session, robot, RobotState.CHARGING) is False
    # What telemetry observes may take several allowed steps at once.
    assert fleet_service.set_robot_state(db_session, robot, RobotState.DELIVERING, observed=True)
    assert robot.state is RobotState.DELIVERING


# ---------- planning a mission ----------


async def test_a_delivery_mission_gets_the_return_point_as_last_stop(
    db_session: AsyncSession,
) -> None:
    robot = await make_robot(db_session)
    a = await make_destination(db_session)
    b = await make_destination(db_session)

    mission = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.delivery,
        [PlannedStop(a.id, Shelf.top, []), PlannedStop(b.id, Shelf.middle, [])],
    )
    await db_session.commit()

    stops = list(
        await db_session.scalars(
            select(MissionStop)
            .where(MissionStop.mission_id == mission.id)
            .order_by(MissionStop.seq)
        )
    )
    assert [(s.seq, s.destination_id, s.shelf, s.is_return) for s in stops] == [
        (1, a.id, Shelf.top, False),
        (2, b.id, Shelf.middle, False),
        (3, robot.return_destination_id, None, True),
    ]
    assert mission.state is MissionState.PLANNED
    event = await db_session.scalar(select(OutboxEvent).where(OutboxEvent.type == "MissionPlanned"))
    assert event is not None and event.payload["mission_id"] == str(mission.id)


@pytest.mark.parametrize(
    "second", [MissionState.PLANNED, MissionState.DISPATCHING, MissionState.IN_PROGRESS]
)
async def test_a_robot_can_have_only_one_open_mission(
    db_session: AsyncSession, second: MissionState
) -> None:
    """Planned missions count too: planning can never stack missions on one robot."""
    robot_id = (await make_robot(db_session)).id
    first = Mission(robot_id=robot_id, type=MissionType.delivery, state=MissionState.PLANNED)
    db_session.add(first)
    await db_session.commit()

    db_session.add(Mission(robot_id=robot_id, type=MissionType.delivery, state=second))
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()

    # Finished missions do not count.
    db_session.add_all(
        Mission(robot_id=robot_id, type=MissionType.delivery, state=s)
        for s in (MissionState.COMPLETED, MissionState.ABORTED)
    )
    await db_session.commit()
