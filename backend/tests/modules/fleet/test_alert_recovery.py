"""P6C: robot_offline / robot_error alerts resolve themselves once the robot has been online and
healthy for TELEMETRY_ALERT_CLEAR_SECONDS without a break (no flapping)."""

import uuid
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotStatus
from app.core.clock import FixedClock
from app.modules.fleet.schemas import RobotState
from app.modules.fleet.telemetry import Telemetry
from app.modules.identity.schemas import Role
from app.modules.notifications import service as alerts
from app.modules.notifications.models import Alert
from app.modules.notifications.schemas import AlertCode, AlertState
from app.workers.dispatcher import Dispatcher, SessionFactory
from tests.factories import headers_for, make_robot, make_user
from tests.modules.fleet.test_dispatch import FakeGateway
from tests.modules.fleet.test_interpret import status
from tests.modules.fleet.test_telemetry import RULES
from tests.modules.notifications.helpers import drain, outbox_rows

CLEAR_S = 60


@pytest.fixture
def telemetry(worker_sessions: SessionFactory) -> Telemetry:
    return Telemetry(
        sessions=worker_sessions, gateway=FakeGateway(), rules=RULES, alert_clear_s=CLEAR_S
    )


async def _robot_with_alerts(session: AsyncSession, state: RobotState) -> uuid.UUID:
    robot = await make_robot(session, state=state)
    robot_id = robot.id
    await alerts.raise_alert(session, AlertCode.robot_offline, robot_id=robot_id)
    await alerts.raise_alert(session, AlertCode.robot_error, robot_id=robot_id)
    await alerts.raise_alert(session, AlertCode.mission_stuck, robot_id=robot_id)
    await session.commit()
    return robot_id


async def _states(session: AsyncSession, robot_id: uuid.UUID) -> dict[str, AlertState]:
    session.expire_all()
    rows = await session.scalars(select(Alert).where(Alert.robot_id == robot_id))
    return {a.code.value: a.state for a in rows}


async def _healthy_for(
    telemetry: Telemetry, clock: FixedClock, robot_id: uuid.UUID, seconds: int
) -> None:
    for _ in range(seconds // 5):
        clock.advance(timedelta(seconds=5))
        await telemetry.apply(robot_id, status(), clock.now())


async def test_offline_and_error_alerts_resolve_after_a_healthy_minute(
    client: AsyncClient,
    db_session: AsyncSession,
    telemetry: Telemetry,
    clock: FixedClock,
    dispatcher: Dispatcher,
) -> None:
    robot_id = await _robot_with_alerts(db_session, RobotState.OFFLINE)
    headers = await headers_for(client, await make_user(db_session, Role.admin))

    await _healthy_for(telemetry, clock, robot_id, CLEAR_S - 5)
    await drain(dispatcher)
    assert set((await _states(db_session, robot_id)).values()) == {AlertState.open}

    await _healthy_for(telemetry, clock, robot_id, 10)
    await drain(dispatcher)

    assert await _states(db_session, robot_id) == {
        "robot_offline": AlertState.resolved,
        "robot_error": AlertState.resolved,
        "mission_stuck": AlertState.open,  # about a mission, not the robot's health
    }
    listed = await client.get("/api/v1/admin/alerts", params={"state": "resolved"}, headers=headers)
    assert {a["resolved_by"] for a in listed.json()["items"]} == {"system"}
    assert len(await outbox_rows(db_session, "AlertUpdated")) == 2  # pushed to the admin stream

    await _healthy_for(telemetry, clock, robot_id, 3 * CLEAR_S)
    assert len(await outbox_rows(db_session, "RobotRecovered")) == 1  # once per recovery


@pytest.mark.parametrize("relapse", ["offline", "error"])
async def test_a_flapping_robot_keeps_its_alerts(
    db_session: AsyncSession,
    worker_sessions: SessionFactory,
    clock: FixedClock,
    dispatcher: Dispatcher,
    relapse: str,
) -> None:
    telemetry = Telemetry(
        sessions=worker_sessions, gateway=FakeGateway(), rules=RULES, alert_clear_s=CLEAR_S
    )
    robot_id = await _robot_with_alerts(db_session, RobotState.ERROR)

    for _ in range(3):
        await _healthy_for(telemetry, clock, robot_id, 40)
        if relapse == "error":
            clock.advance(timedelta(seconds=2))
            await telemetry.apply(robot_id, status(navigation_is_fine=False), clock.now())
        else:
            clock.advance(timedelta(seconds=RULES.offline_after_s + 1))
            await telemetry.apply(robot_id, None, clock.now())
    await drain(dispatcher)

    assert await outbox_rows(db_session, "RobotRecovered") == []
    states = await _states(db_session, robot_id)
    assert states["robot_offline"] is AlertState.open
    assert states["robot_error"] is AlertState.open


async def test_an_admin_resolution_is_marked_admin(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    robot_id = await _robot_with_alerts(db_session, RobotState.IDLE)
    headers = await headers_for(client, await make_user(db_session, Role.admin))
    alert_id = await db_session.scalar(
        select(Alert.id).where(Alert.robot_id == robot_id, Alert.code == AlertCode.robot_error)
    )

    res = await client.post(f"/api/v1/admin/alerts/{alert_id}/resolve", headers=headers)

    assert res.json()["resolved_by"] == "admin"


@pytest.mark.parametrize("break_", ["gap", "silent", "incomplete"])
async def test_only_observed_healthy_time_counts(
    db_session: AsyncSession,
    telemetry: Telemetry,
    clock: FixedClock,
    dispatcher: Dispatcher,
    break_: str,
) -> None:
    """A worker restart (a gap in the readings), a missed answer or a status lacking safety
    fields restarts the clock: unobserved time never resolves an alert."""
    robot_id = await _robot_with_alerts(db_session, RobotState.IDLE)

    await _healthy_for(telemetry, clock, robot_id, 40)
    if break_ == "gap":
        clock.advance(timedelta(seconds=RULES.offline_after_s + 60))
        await telemetry.apply(robot_id, status(), clock.now())
    elif break_ == "silent":
        clock.advance(timedelta(seconds=5))
        await telemetry.apply(robot_id, None, clock.now())
    else:
        reading = status().model_dump()
        del reading["navigation_is_fine"]
        clock.advance(timedelta(seconds=5))
        await telemetry.apply(robot_id, RobotStatus.model_validate(reading), clock.now())
    await _healthy_for(telemetry, clock, robot_id, 40)
    await drain(dispatcher)

    assert await outbox_rows(db_session, "RobotRecovered") == []
