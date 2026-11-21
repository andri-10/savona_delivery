"""Admin mission recovery: "resolve mission" and "parcels are back". Records only: never a robot
command, never a resend."""

import uuid
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.base import RobotUnavailable
from app.core.clock import FixedClock
from app.modules.fleet import handlers as fleet_handlers
from app.modules.fleet import service as fleet_service
from app.modules.fleet.models import Mission, MissionStop, MissionStopParcel, Robot
from app.modules.fleet.schemas import MissionState, MissionType, RobotState, Shelf
from app.modules.fleet.service import PlannedStop
from app.modules.identity.schemas import Role
from app.modules.notifications import service as notifications_service
from app.modules.notifications.models import Alert
from app.modules.notifications.schemas import AlertCode, AlertState
from app.modules.parcels.models import Parcel
from app.modules.parcels.schemas import ParcelState
from app.modules.planning.models import PlanningTriggerRow
from app.workers.dispatcher import Dispatcher
from tests.factories import headers_for, make_user
from tests.modules.fleet.test_dispatch import FakeGateway, delivery_mission
from tests.modules.notifications.helpers import drain

MISSIONS = "/api/v1/admin/missions"


@pytest.fixture
def gateway_double(monkeypatch: pytest.MonkeyPatch) -> FakeGateway:
    gw = FakeGateway()
    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: gw)
    return gw


async def _admin(client: AsyncClient, session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(session, Role.admin))


async def _parcels(session: AsyncSession, mission_id: uuid.UUID) -> list[Parcel]:
    session.expire_all()
    return list(
        await session.scalars(
            select(Parcel)
            .join(MissionStopParcel, MissionStopParcel.parcel_id == Parcel.id)
            .join(MissionStop, MissionStop.id == MissionStopParcel.stop_id)
            .where(MissionStop.mission_id == mission_id)
        )
    )


async def _set_robot(session: AsyncSession, robot_id: uuid.UUID, state: RobotState) -> None:
    await session.execute(update(Robot).where(Robot.id == robot_id).values(state=state))
    await session.commit()


async def _dispatched_then_lost(
    client: AsyncClient, session: AsyncSession, dispatcher: Dispatcher
) -> tuple[uuid.UUID, uuid.UUID]:
    """A delivery the robot accepted, then the robot went silent: (mission id, robot id)."""
    mission_id, robot, _ = await delivery_mission(client, session)
    robot_id = robot.id
    await drain(dispatcher)
    await _set_robot(session, robot_id, RobotState.OFFLINE)
    return mission_id, robot_id


async def test_resolving_a_lost_mission_holds_its_parcels_for_the_robot(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    headers = await _admin(client, db_session)
    mission_id, robot_id = await _dispatched_then_lost(client, db_session, dispatcher)
    sent_before = list(gateway_double.sent)
    assert [p.state for p in await _parcels(db_session, mission_id)] == [
        ParcelState.OUT_FOR_DELIVERY
    ]

    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": False}, headers=headers
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["state"], body["aborted_reason"]) == ("ABORTED", "resolved_by_admin")
    await drain(dispatcher)

    (parcel,) = await _parcels(db_session, mission_id)
    assert (parcel.state, parcel.attempts) == (ParcelState.FAILED, 1)
    robot = await db_session.get(Robot, robot_id, populate_existing=True)
    assert robot is not None and robot.on_hold
    assert gateway_double.sent == sent_before  # nothing sent, nothing resent
    assert gateway_double.status_reads == 1  # only dispatch's own read
    # The admin did it: no "mission aborted" alert for it.
    codes = list(await db_session.scalars(select(Alert.code)))
    assert AlertCode.mission_aborted not in codes

    # The staff find the parcel at the depot: planned again.
    back = await client.post(f"{MISSIONS}/{mission_id}/parcels-back", headers=headers)
    assert back.status_code == 200, back.text
    assert back.json() == {"mission_id": str(mission_id), "parcel_ids": [str(parcel.id)]}
    await drain(dispatcher)
    (parcel,) = await _parcels(db_session, mission_id)
    assert (parcel.state, parcel.on_hold) == (ParcelState.AT_DEPOT, False)
    kinds = list(await db_session.scalars(select(PlanningTriggerRow.kind)))
    assert "ParcelsBackAtDepot" in kinds
    timeline_note = (
        await client.get(f"/api/v1/admin/parcels/{parcel.id}", headers=headers)
    ).json()["timeline"][-1]["note"]
    assert timeline_note == "Back at the depot (confirmed by the campus staff)"

    again = await client.post(f"{MISSIONS}/{mission_id}/parcels-back", headers=headers)
    assert again.status_code == 200 and again.json()["parcel_ids"] == []


async def test_parcels_the_staff_have_at_the_depot_are_planned_again(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    headers = await _admin(client, db_session)
    mission_id, _ = await _dispatched_then_lost(client, db_session, dispatcher)

    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": True}, headers=headers
    )
    assert res.status_code == 200
    await drain(dispatcher)

    (parcel,) = await _parcels(db_session, mission_id)
    # The attempt that started still counts (D18).
    assert (parcel.state, parcel.attempts) == (ParcelState.AT_DEPOT, 1)


@pytest.mark.parametrize(
    ("at_depot", "expected"),
    [(False, (ParcelState.FAILED, 1)), (True, (ParcelState.AT_DEPOT, 0))],
    ids=["with-the-robot", "at-the-depot"],
)
async def test_an_unanswered_dispatch_is_resolved_where_the_staff_say_the_parcels_are(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
    clock: FixedClock,
    at_depot: bool,
    expected: tuple[ParcelState, int],
) -> None:
    headers = await _admin(client, db_session)
    gateway_double.execute_error = RobotUnavailable("timeout", maybe_sent=True)
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    await drain(dispatcher)
    await _set_robot(db_session, robot_id, RobotState.OFFLINE)
    sent = len(gateway_double.sent)

    early = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": at_depot}, headers=headers
    )
    assert early.status_code == 409 and early.json()["code"] == "dispatch_in_progress"

    clock.advance(timedelta(minutes=5))
    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": at_depot}, headers=headers
    )
    assert res.status_code == 200, res.text
    await drain(dispatcher)

    (parcel,) = await _parcels(db_session, mission_id)
    assert (parcel.state, parcel.attempts) == expected
    assert len(gateway_double.sent) == sent


async def test_a_mission_the_robot_still_drives_cannot_be_resolved(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    headers = await _admin(client, db_session)
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    await drain(dispatcher)  # the robot accepted it: DELIVERING

    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": False}, headers=headers
    )

    assert res.status_code == 409 and res.json()["code"] == "robot_reports_mission"
    mission = await db_session.get(Mission, mission_id, populate_existing=True)
    assert mission is not None and mission.state is MissionState.DISPATCHED
    # An idle robot that never finished our route (watchdog case) can be resolved.
    await _set_robot(db_session, robot_id, RobotState.IDLE)
    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": False}, headers=headers
    )
    assert res.status_code == 200


async def test_only_running_missions_are_resolved_and_only_aborted_ones_give_parcels_back(
    client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    headers = await _admin(client, db_session)
    mission_id, _, _ = await delivery_mission(client, db_session)  # PLANNED, not dispatched

    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": True}, headers=headers
    )
    assert res.status_code == 409
    assert res.json()["code"] == "mission_not_running"
    assert res.json()["details"] == {"state": "PLANNED"}
    back = await client.post(f"{MISSIONS}/{mission_id}/parcels-back", headers=headers)
    assert back.status_code == 409 and back.json()["code"] == "mission_not_aborted"

    missing = uuid.uuid4()
    res = await client.post(
        f"{MISSIONS}/{missing}/resolve", json={"parcels_at_depot": True}, headers=headers
    )
    assert res.status_code == 404
    assert (
        await client.post(f"{MISSIONS}/{missing}/parcels-back", headers=headers)
    ).status_code == 404
    bad = await client.post(f"{MISSIONS}/{mission_id}/resolve", json={}, headers=headers)
    assert bad.status_code == 422


async def test_parcels_already_on_a_later_mission_are_left_alone(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    """A parcel that failed on mission A, came back and failed again on mission B belongs to
    B: confirming A's parcels never moves it."""
    headers = await _admin(client, db_session)
    first, robot_id = await _dispatched_then_lost(client, db_session, dispatcher)
    res = await client.post(
        f"{MISSIONS}/{first}/resolve", json={"parcels_at_depot": True}, headers=headers
    )
    assert res.status_code == 200
    await drain(dispatcher)
    (parcel,) = await _parcels(db_session, first)
    parcel_id = parcel.id
    stop_destination = await db_session.scalar(
        select(MissionStop.destination_id).where(
            MissionStop.mission_id == first, MissionStop.seq == 1
        )
    )
    assert stop_destination is not None
    await _set_robot(db_session, robot_id, RobotState.IDLE)
    robot = await db_session.get(Robot, robot_id, populate_existing=True)
    assert robot is not None
    second = await fleet_service.plan_mission(
        db_session,
        robot,
        MissionType.delivery,
        [PlannedStop(stop_destination, Shelf.top, [parcel_id])],
    )
    second_id = second.id
    # In one test transaction both missions get the same now(); really, a parcel's next mission
    # is always created in a later transaction.
    await db_session.execute(
        update(Mission)
        .where(Mission.id == second_id)
        .values(state=MissionState.ABORTED, created_at=func.now() + timedelta(minutes=1))
    )
    await db_session.execute(
        update(Parcel).where(Parcel.id == parcel_id).values(state=ParcelState.FAILED)
    )
    await db_session.commit()

    res = await client.post(f"{MISSIONS}/{first}/parcels-back", headers=headers)

    assert res.json()["parcel_ids"] == []
    res = await client.post(f"{MISSIONS}/{second_id}/parcels-back", headers=headers)
    assert res.json()["parcel_ids"] == [str(parcel_id)]


async def test_resolving_closes_the_robots_stuck_alert(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    headers = await _admin(client, db_session)
    mission_id, robot_id = await _dispatched_then_lost(client, db_session, dispatcher)
    await notifications_service.raise_alert(
        db_session, AlertCode.mission_stuck, robot_id=robot_id, mission_id=mission_id
    )
    await db_session.commit()

    await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": False}, headers=headers
    )
    await drain(dispatcher)

    db_session.expire_all()
    stuck = await db_session.scalar(select(Alert).where(Alert.code == AlertCode.mission_stuck))
    assert stuck is not None and stuck.state is AlertState.resolved


async def test_only_admins_recover_missions(client: AsyncClient, db_session: AsyncSession) -> None:
    mission_id, _, _ = await delivery_mission(client, db_session)
    for role in (Role.customer, Role.courier):
        headers = await headers_for(client, await make_user(db_session, role))
        res = await client.post(
            f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": True}, headers=headers
        )
        assert res.status_code == 403
        res = await client.post(f"{MISSIONS}/{mission_id}/parcels-back", headers=headers)
        assert res.status_code == 403


async def test_a_robot_reporting_an_error_while_still_answering_is_not_resolved(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
    clock: FixedClock,
) -> None:
    """ERROR comes before the mission in telemetry: a robot whose cloud link flaps is ERROR
    while it keeps driving, so its parcels are not released while it still answers."""
    headers = await _admin(client, db_session)
    mission_id, robot, _ = await delivery_mission(client, db_session)
    robot_id = robot.id
    await drain(dispatcher)
    await db_session.execute(
        update(Robot)
        .where(Robot.id == robot_id)
        .values(state=RobotState.ERROR, last_seen_at=clock.now())
    )
    await db_session.commit()

    for body in ({"parcels_at_depot": True}, {"parcels_at_depot": False}):
        res = await client.post(f"{MISSIONS}/{mission_id}/resolve", json=body, headers=headers)
        assert res.status_code == 409 and res.json()["code"] == "robot_reports_mission"

    clock.advance(timedelta(minutes=2))  # no answer since: as good as offline
    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": False}, headers=headers
    )
    assert res.status_code == 200


async def test_parcels_back_waits_for_a_robot_still_driving_and_for_the_mission_end(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    gateway_double: FakeGateway,
) -> None:
    headers = await _admin(client, db_session)
    mission_id, robot_id = await _dispatched_then_lost(client, db_session, dispatcher)
    res = await client.post(
        f"{MISSIONS}/{mission_id}/resolve", json={"parcels_at_depot": False}, headers=headers
    )
    assert res.status_code == 200

    # Before the worker applied the mission's end, the parcels are still "on board".
    early = await client.post(f"{MISSIONS}/{mission_id}/parcels-back", headers=headers)
    assert early.status_code == 409 and early.json()["code"] == "parcels_not_settled"
    await drain(dispatcher)

    # Back online and driving (e.g. sent home with its load): it brings them itself.
    await _set_robot(db_session, robot_id, RobotState.RETURNING)
    driving = await client.post(f"{MISSIONS}/{mission_id}/parcels-back", headers=headers)
    assert driving.status_code == 409 and driving.json()["code"] == "robot_reports_mission"

    await _set_robot(db_session, robot_id, RobotState.OFFLINE)
    res = await client.post(f"{MISSIONS}/{mission_id}/parcels-back", headers=headers)
    assert res.status_code == 200 and len(res.json()["parcel_ids"]) == 1
