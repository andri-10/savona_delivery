"""PATCH /admin/robots/{id}: a robot's return point and charger (P6C, field-test preparation)."""

import uuid

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.fleet import service as fleet_service
from app.modules.fleet.models import Robot, RobotDestination
from app.modules.fleet.schemas import DestinationKind, MissionType, RobotState
from app.modules.identity.schemas import Role
from tests.factories import headers_for, make_destination, make_robot, make_user
from tests.modules.notifications.helpers import outbox_rows

ROBOTS = "/api/v1/admin/robots"


async def _admin(client: AsyncClient, session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(session, Role.admin))


async def test_an_admin_points_a_robot_at_the_real_maps_return_point_and_charger(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _admin(client, db_session)
    robot = await make_robot(db_session)
    robot_id, old_return, old_charger = (
        robot.id,
        robot.return_destination_id,
        robot.charging_destination_id,
    )
    home_id = (await make_destination(db_session, "Origin", DestinationKind.delivery)).id
    dock_id = (await make_destination(db_session, "Base ricarica", DestinationKind.delivery)).id

    res = await client.patch(
        f"{ROBOTS}/{robot_id}",
        json={"return_destination_id": str(home_id), "charging_destination_id": str(dock_id)},
        headers=headers,
    )

    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["return_destination_name"], body["charging_destination_name"]) == (
        "Origin",
        "Base ricarica",
    )
    (event,) = await outbox_rows(db_session, "RobotDestinationsChanged")
    assert event.payload["previous_return_destination_id"] == str(old_return)
    assert event.payload["previous_charging_destination_id"] == str(old_charger)
    assert event.payload["return_destination_id"] == str(home_id)
    # No restart: the next RobotRef (telemetry poll, dispatch, actions) is built from the row.
    fresh = await db_session.get(Robot, robot_id, populate_existing=True)
    assert fresh is not None
    ref = await fleet_service.robot_ref(db_session, fresh)
    assert ref.charging_destination is not None
    assert ref.charging_destination.name == "Base ricarica"


async def test_only_the_charger_changes_and_it_can_be_removed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _admin(client, db_session)
    robot = await make_robot(db_session)
    robot_id, old_return = robot.id, robot.return_destination_id

    res = await client.patch(
        f"{ROBOTS}/{robot_id}", json={"charging_destination_id": None}, headers=headers
    )

    assert res.status_code == 200, res.text
    assert res.json()["charging_destination_name"] is None
    fresh = await db_session.get(Robot, robot_id, populate_existing=True)
    assert fresh is not None and fresh.return_destination_id == old_return


async def test_unknown_or_stale_destinations_are_refused(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _admin(client, db_session)
    robot = await make_robot(db_session)
    robot_id = robot.id
    gone_id = (await make_destination(db_session, "Old dock")).id
    await db_session.execute(
        update(RobotDestination).where(RobotDestination.id == gone_id).values(stale=True)
    )
    await db_session.commit()

    unknown = await client.patch(
        f"{ROBOTS}/{robot_id}", json={"return_destination_id": str(uuid.uuid4())}, headers=headers
    )
    stale = await client.patch(
        f"{ROBOTS}/{robot_id}", json={"charging_destination_id": str(gone_id)}, headers=headers
    )

    assert (unknown.status_code, unknown.json()["code"]) == (422, "unknown_destination")
    assert (stale.status_code, stale.json()["code"]) == (422, "destination_stale")
    assert await outbox_rows(db_session, "RobotDestinationsChanged") == []


async def test_nothing_but_the_two_destinations_can_be_patched(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _admin(client, db_session)
    robot = await make_robot(db_session)
    url = f"{ROBOTS}/{robot.id}"

    for body in (
        {"return_destination_id": None},  # every robot needs a return point
        {},
        {"base_url": "http://10.0.0.9:18080"},
        {"max_speed_mps": 2.0},
        {"namespace": "x"},
    ):
        res = await client.patch(url, json=body, headers=headers)
        assert res.status_code == 422, body


async def test_refused_while_the_robot_has_an_open_mission_or_drives(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    headers = await _admin(client, db_session)
    other_id = (await make_destination(db_session)).id
    busy = await make_robot(db_session)
    busy_id = busy.id
    assert busy.return_destination_id is not None
    await fleet_service.plan_mission(
        db_session,
        busy,
        MissionType.parking,
        [fleet_service.PlannedStop(busy.return_destination_id, None, [])],
    )
    await db_session.commit()
    driving_id = (await make_robot(db_session, state=RobotState.RETURNING)).id

    for robot_id in (busy_id, driving_id):
        res = await client.patch(
            f"{ROBOTS}/{robot_id}", json={"return_destination_id": str(other_id)}, headers=headers
        )
        assert (res.status_code, res.json()["code"]) == (409, "robot_busy")


async def test_only_admins_change_robots(client: AsyncClient, db_session: AsyncSession) -> None:
    robot_id = (await make_robot(db_session)).id
    other_id = (await make_destination(db_session)).id
    for role in (Role.customer, Role.courier):
        res = await client.patch(
            f"{ROBOTS}/{robot_id}",
            json={"return_destination_id": str(other_id)},
            headers=await headers_for(client, await make_user(db_session, role)),
        )
        assert res.status_code == 403
    missing = await client.patch(
        f"{ROBOTS}/{uuid.uuid4()}",
        json={"return_destination_id": str(other_id)},
        headers=await _admin(client, db_session),
    )
    assert missing.status_code == 404


async def test_refused_while_charging_and_for_one_spot_as_both_points(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """A docked robot would lose track of its charge; one destination as return point and
    charger would turn a trip home into a charge trip."""
    headers = await _admin(client, db_session)
    other_id = (await make_destination(db_session)).id
    charging_id = (await make_robot(db_session, state=RobotState.CHARGING)).id
    robot = await make_robot(db_session)
    robot_id, return_id = robot.id, robot.return_destination_id

    docked = await client.patch(
        f"{ROBOTS}/{charging_id}", json={"charging_destination_id": str(other_id)}, headers=headers
    )
    same = await client.patch(
        f"{ROBOTS}/{robot_id}", json={"charging_destination_id": str(return_id)}, headers=headers
    )

    assert (docked.status_code, docked.json()["code"]) == (409, "robot_busy")
    assert (same.status_code, same.json()["code"]) == (422, "same_destination")
