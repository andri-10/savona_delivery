"""Energy module: fixed EMS settings, equipment, robot batteries, charging sessions."""

import copy
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.modules.energy import service as energy_service
from app.modules.energy.models import ChargingSession
from app.modules.fleet import service as fleet_service
from app.modules.fleet.models import Robot
from app.modules.fleet.schemas import RobotState
from app.modules.identity.schemas import Role
from app.modules.planning.models import PlanningTriggerRow
from app.seed import seed_campus, seed_robots
from app.workers.dispatcher import Dispatcher
from tests.factories import headers_for, make_robot, make_user
from tests.modules.notifications.helpers import drain

ENERGY = "/api/v1/admin/energy"

GOOD: dict[str, Any] = {
    "thresholds": [
        {"level": 1, "e_min_pct": 5, "e_max_pct": 75},
        {"level": 2, "e_min_pct": 10, "e_max_pct": 85},
        {"level": 3, "e_min_pct": 15, "e_max_pct": 95},
        {"level": 4, "e_min_pct": 20, "e_max_pct": 100},
    ],
    "schedule": [
        {"start": "00:00", "end": "12:00", "level": 1},
        {"start": "12:00", "end": "00:00", "level": 3},
    ],
}


@pytest.fixture
async def admin(client: AsyncClient, db_session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(db_session, Role.admin))


async def test_overview_with_the_default_settings_equipment_and_batteries(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    await seed_campus(db_session)
    await seed_robots(db_session)
    assert await energy_service.seed_equipment(db_session) == (7, 0)  # 3 bases, 3 batteries, PV
    assert await energy_service.seed_equipment(db_session) == (0, 7)
    await db_session.commit()

    body = (await client.get(ENERGY, headers=admin)).json()

    # FixedClock: 09:00 UTC = 10:00 in Savona → level 4 in the default (PV-shaped) day.
    assert (body["provider"], body["current_level"]) == ("static", 4)
    assert body["current_threshold"] == {"level": 4, "e_min_pct": 20.0, "e_max_pct": 100.0}
    assert body["settings"]["updated_at"] is None
    assert [s["level"] for s in body["settings"]["schedule"]] == [1, 2, 3, 4, 3, 2, 1]
    assert sorted({e["type"] for e in body["equipment"]}) == ["battery", "charging_base", "pv"]
    assert sorted(r["robot_name"] for r in body["robots"]) == ["tr3-1", "tr3-2", "tr4-1"]


async def test_replacing_the_settings_changes_l_t_and_triggers_planning(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], dispatcher: Dispatcher
) -> None:
    res = await client.put(f"{ENERGY}/settings", headers=admin, json=GOOD)
    await drain(dispatcher)

    assert res.status_code == 200 and res.json()["updated_at"] is not None
    body = (await client.get(ENERGY, headers=admin)).json()
    assert body["current_level"] == 1  # 10:00 is in the 00:00-12:00 slot now
    assert body["settings"]["schedule"] == [
        {"start": "00:00:00", "end": "12:00:00", "level": 1},
        {"start": "12:00:00", "end": "00:00:00", "level": 3},
    ]
    kinds = list(await db_session.scalars(select(PlanningTriggerRow.kind)))
    assert kinds == ["EnergySettingsChanged"]


def _broken(change: str) -> dict[str, Any]:
    body = copy.deepcopy(GOOD)
    if change == "gap":
        body["schedule"][1]["start"] = "13:00"
    elif change == "overlap":
        body["schedule"][1]["start"] = "11:00"
    elif change == "reversed":
        body["schedule"] = [{"start": "00:00", "end": "00:00", "level": 1}]
        body["schedule"].append({"start": "10:00", "end": "08:00", "level": 2})
    elif change == "e_min_above_e_max":
        body["thresholds"][2]["e_min_pct"] = 96
    elif change == "level_twice":
        body["thresholds"][3]["level"] = 3
    return body


@pytest.mark.parametrize(
    "change", ["gap", "overlap", "reversed", "e_min_above_e_max", "level_twice"]
)
async def test_invalid_settings_are_refused_with_the_reasons(
    client: AsyncClient, admin: dict[str, str], change: str
) -> None:
    res = await client.put(f"{ENERGY}/settings", headers=admin, json=_broken(change))

    assert res.status_code == 422
    assert res.json()["code"] == "invalid_energy_settings"
    assert res.json()["details"]["problems"]


async def test_energy_endpoints_are_admin_only(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    courier = await headers_for(client, await make_user(db_session, Role.courier))

    assert (await client.get(ENERGY, headers=courier)).status_code == 403
    assert (await client.put(f"{ENERGY}/settings", headers=courier, json=GOOD)).status_code == 403


async def test_charging_sessions_follow_the_robot_state(
    db_session: AsyncSession, dispatcher: Dispatcher, clock: FixedClock
) -> None:
    robot = await make_robot(db_session, state=RobotState.GOING_TO_CHARGE, battery_pct=12)
    robot_id = robot.id
    fleet_service.set_robot_state(db_session, robot, RobotState.CHARGING, clock.now())
    await db_session.commit()
    await drain(dispatcher)
    robot = await db_session.get(Robot, robot_id)
    assert robot is not None
    robot.battery_pct = 80
    fleet_service.set_robot_state(
        db_session, robot, RobotState.IDLE, clock.now() + timedelta(hours=2)
    )
    await db_session.commit()
    await drain(dispatcher)

    db_session.expire_all()
    (row,) = (await db_session.scalars(select(ChargingSession))).all()
    assert (row.start_pct, row.end_pct) == (12, 80)
    assert row.ended_at is not None and row.ended_at - row.started_at == timedelta(hours=2)
    # 10:00-12:00 Savona time: level 4 in the default schedule.
    per_level = await energy_service.charging_per_level(
        db_session, clock.now() - timedelta(hours=1), clock.now() + timedelta(hours=3)
    )
    assert per_level == {4: 7200.0}
