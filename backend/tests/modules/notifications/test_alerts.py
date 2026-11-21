"""Stored admin alerts: one unresolved alert per code and subject, acknowledge, resolve."""

import uuid
from datetime import timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.core.pagination import PageParams
from app.modules.fleet.models import Mission
from app.modules.fleet.schemas import MissionState, MissionType
from app.modules.identity.schemas import Role
from app.modules.notifications import service
from app.modules.notifications.models import Alert
from app.modules.notifications.schemas import AlertCode, AlertState
from app.workers.dispatcher import Dispatcher
from tests.factories import headers_for, make_robot, make_user
from tests.modules.notifications.helpers import (
    count,
    drain,
    open_stream,
    outbox_rows,
    parcel_at_depot,
)

ALERTS = "/api/v1/admin/alerts"


async def test_a_flapping_robot_has_one_open_alert_per_kind(
    db_session: AsyncSession, clock: FixedClock
) -> None:
    robot = await make_robot(db_session)
    other = await make_robot(db_session)

    assert await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot.id)
    clock.advance(timedelta(seconds=60))
    assert not await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot.id)
    assert await service.raise_alert(db_session, AlertCode.robot_error, robot_id=robot.id)
    assert await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=other.id)
    await db_session.commit()

    assert await count(db_session, Alert) == 3
    (offline,) = [
        a
        for a in (await service.list_alerts(db_session, _page(), states=list(AlertState))).items
        if a.robot_id == robot.id and a.code is AlertCode.robot_offline
    ]
    assert (offline.count, offline.state) == (2, AlertState.open)
    assert (offline.last_at - offline.at).total_seconds() == 60
    # Only new alerts reach the admin stream.
    assert len(await outbox_rows(db_session, "AdminAlertRaised")) == 3


async def test_parcel_alerts_dedupe_per_parcel_and_keep_the_latest_mission(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    first, _, _ = await parcel_at_depot(client, db_session, customer, code="TRK-AL-1")
    second, _, _ = await parcel_at_depot(client, db_session, customer, code="TRK-AL-2")
    robot = await make_robot(db_session)
    mission_a, mission_b = await _missions(db_session, robot.id, 2)
    a, b = uuid.UUID(first), uuid.UUID(second)

    await service.raise_alert(
        db_session,
        AlertCode.retry_limit_reached,
        parcel_id=a,
        robot_id=robot.id,
        mission_id=mission_a,
    )
    await service.raise_alert(
        db_session, AlertCode.retry_limit_reached, parcel_id=a, mission_id=mission_b
    )
    await service.raise_alert(db_session, AlertCode.retry_limit_reached, parcel_id=b)
    await db_session.commit()

    out = await service.list_alerts(db_session, _page(), states=list(AlertState))
    by_parcel = {x.parcel_id: x for x in out.items}
    assert set(by_parcel) == {a, b}
    assert (by_parcel[a].count, by_parcel[a].mission_id) == (2, mission_b)
    assert by_parcel[a].robot_id == robot.id  # first raise's robot kept


async def test_a_resolved_alert_opens_a_new_one_next_time(
    db_session: AsyncSession, clock: FixedClock
) -> None:
    robot = await make_robot(db_session)
    admin = await make_user(db_session, Role.admin)
    await service.raise_alert(db_session, AlertCode.battery_low, robot_id=robot.id)
    alert_id = await _only_alert_id(db_session)

    acked = await service.acknowledge_alert(db_session, alert_id, admin.id)
    assert acked.state is AlertState.acknowledged and acked.acknowledged_at == clock.now()
    # A repeat after the admin saw it is news: the same alert opens again and is pushed.
    assert await service.raise_alert(db_session, AlertCode.battery_low, robot_id=robot.id)
    reopened = await service.get_alert(db_session, alert_id)
    assert reopened is not None
    assert (reopened.state, reopened.count, reopened.acknowledged_at) == (AlertState.open, 2, None)
    # While open, repeats only count.
    assert not await service.raise_alert(db_session, AlertCode.battery_low, robot_id=robot.id)

    resolved = await service.resolve_alert(db_session, alert_id, admin.id)
    assert (resolved.state, resolved.count) == (AlertState.resolved, 3)
    assert await service.raise_alert(db_session, AlertCode.battery_low, robot_id=robot.id)
    await db_session.commit()

    assert await count(db_session, Alert) == 2
    assert len(await outbox_rows(db_session, "AdminAlertRaised")) == 3
    assert len(await outbox_rows(db_session, "AlertUpdated")) == 2


async def test_a_repeat_about_another_mission_is_pushed_again(db_session: AsyncSession) -> None:
    """E.g. a second stuck mission on the same robot while the first alert is still open."""
    robot = await make_robot(db_session)
    first, second = await _missions(db_session, robot.id, 2)

    assert await service.raise_alert(
        db_session, AlertCode.mission_stuck, robot_id=robot.id, mission_id=first
    )
    assert not await service.raise_alert(
        db_session, AlertCode.mission_stuck, robot_id=robot.id, mission_id=first
    )
    assert await service.raise_alert(
        db_session, AlertCode.mission_stuck, robot_id=robot.id, mission_id=second
    )
    await db_session.commit()

    (alert,) = (await service.list_alerts(db_session, _page(), states=list(AlertState))).items
    assert (alert.count, alert.mission_id) == (3, second)
    pushed = await outbox_rows(db_session, "AdminAlertRaised")
    assert [p.payload["mission_id"] for p in pushed] == [str(first), str(second)]


async def test_alerts_without_a_robot_or_parcel_dedupe_globally_or_per_event(
    db_session: AsyncSession,
) -> None:
    await service.raise_alert(db_session, AlertCode.planner_failed)
    await service.raise_alert(db_session, AlertCode.planner_failed)
    await service.raise_alert(db_session, AlertCode.event_handler_failed, event_id=1)
    await service.raise_alert(db_session, AlertCode.event_handler_failed, event_id=2)
    await db_session.commit()

    assert await count(db_session, Alert, Alert.code == AlertCode.planner_failed) == 1
    assert await count(db_session, Alert, Alert.code == AlertCode.event_handler_failed) == 2


async def test_admins_list_acknowledge_and_resolve_alerts(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    admin = await make_user(db_session, Role.admin)
    headers = await headers_for(client, admin)
    robot_id = (await make_robot(db_session)).id
    await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot_id)
    await service.raise_alert(db_session, AlertCode.planner_failed)
    await db_session.commit()

    res = await client.get(ALERTS, headers=headers)
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    offline = next(a for a in body["items"] if a["code"] == "robot_offline")
    assert offline["robot_id"] == str(robot_id)
    assert offline["message"] == "A robot stopped sending telemetry."
    assert (offline["state"], offline["count"]) == ("open", 1)

    res = await client.post(f"{ALERTS}/{offline['id']}/acknowledge", headers=headers)
    assert res.status_code == 200 and res.json()["state"] == "acknowledged"
    res = await client.post(f"{ALERTS}/{offline['id']}/acknowledge", headers=headers)
    assert res.status_code == 200  # idempotent
    res = await client.post(f"{ALERTS}/{offline['id']}/resolve", headers=headers)
    assert res.status_code == 200 and res.json()["state"] == "resolved"
    res = await client.post(f"{ALERTS}/{offline['id']}/resolve", headers=headers)
    assert res.status_code == 200
    res = await client.post(f"{ALERTS}/{offline['id']}/acknowledge", headers=headers)
    assert res.status_code == 409 and res.json()["code"] == "alert_resolved"

    open_ = (await client.get(ALERTS, headers=headers)).json()
    assert [a["code"] for a in open_["items"]] == ["planner_failed"]
    done = (await client.get(ALERTS, params={"state": "resolved"}, headers=headers)).json()
    assert [a["id"] for a in done["items"]] == [offline["id"]]
    by_robot = (
        await client.get(
            ALERTS,
            params={"robot_id": str(robot_id), "state": ["open", "resolved"]},
            headers=headers,
        )
    ).json()
    assert by_robot["total"] == 1
    by_code = (await client.get(ALERTS, params={"code": "planner_failed"}, headers=headers)).json()
    assert by_code["total"] == 1

    missing = uuid.uuid4()
    for action in ("acknowledge", "resolve"):
        res = await client.post(f"{ALERTS}/{missing}/{action}", headers=headers)
        assert res.status_code == 404


async def test_customers_and_couriers_cannot_see_alerts(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    for role in (Role.customer, Role.courier):
        user = await make_user(db_session, role)
        res = await client.get(ALERTS, headers=await headers_for(client, user))
        assert res.status_code == 403
    assert (await client.get(ALERTS)).status_code == 401


async def test_the_admin_stream_gets_new_alerts_once_and_their_updates(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    admin = await make_user(db_session, Role.admin)
    robot = await make_robot(db_session)
    await service.raise_alert(db_session, AlertCode.robot_error, robot_id=robot.id)
    await service.raise_alert(db_session, AlertCode.robot_error, robot_id=robot.id)
    await db_session.commit()
    alert_id = await _only_alert_id(db_session)
    await service.acknowledge_alert(db_session, alert_id, admin.id)
    await db_session.commit()
    await drain(dispatcher)

    events = await open_stream(client, admin, last_event_id=0)
    alerts = [e for e in events if e["event"] in ("alert", "alert.updated")]
    assert [e["event"] for e in alerts] == ["alert", "alert.updated"]
    # Snapshots are the current state of the stored alert.
    assert all(e["data"]["alert"]["id"] == str(alert_id) for e in alerts)
    assert alerts[1]["data"]["alert"]["state"] == "acknowledged"
    assert alerts[1]["data"]["alert"]["count"] == 2


def _page() -> PageParams:
    return PageParams(page=1, size=100)


async def _missions(session: AsyncSession, robot_id: uuid.UUID, n: int) -> list[uuid.UUID]:
    rows = [
        Mission(robot_id=robot_id, type=MissionType.parking, state=MissionState.COMPLETED)
        for _ in range(n)
    ]
    session.add_all(rows)
    await session.flush()
    return [m.id for m in rows]


async def _only_alert_id(session: AsyncSession) -> uuid.UUID:
    out = await service.list_alerts(session, _page(), states=list(AlertState))
    assert out.total == 1, out
    return out.items[0].id
