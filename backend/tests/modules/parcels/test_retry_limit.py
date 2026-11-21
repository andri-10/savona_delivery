"""D18: a parcel back at the depot after PARCEL_RETRY_LIMIT attempts is held for an admin, who
releases it for one more attempt or closes it."""

import uuid

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.schemas import Role
from app.modules.notifications.models import Alert
from app.modules.notifications.schemas import AlertCode, AlertState
from app.modules.parcels import service
from app.modules.parcels.models import Parcel
from app.modules.parcels.schemas import ParcelCloseReason, ParcelState
from app.modules.planning.models import PlanningTriggerRow
from app.workers.dispatcher import Dispatcher
from tests.factories import headers_for, make_user
from tests.modules.notifications.helpers import drain, notifications_of, parcel_at_depot

ADMIN_PARCELS = "/api/v1/admin/parcels"


async def _fail_times(session: AsyncSession, parcel_id: str, times: int) -> Parcel:
    parcel = await session.get(Parcel, uuid.UUID(parcel_id))
    assert parcel is not None
    for _ in range(times):
        service.assign(session, parcel)
        service.start_delivery(session, parcel)
        service.fail(session, parcel, "Not collected")
        service.return_to_depot(session, parcel)
    await session.commit()
    return parcel


async def _alerts(session: AsyncSession, parcel_id: str) -> list[Alert]:
    session.expire_all()
    return list(
        await session.scalars(
            select(Alert).where(
                Alert.parcel_id == uuid.UUID(parcel_id),
                Alert.code == AlertCode.retry_limit_reached,
            )
        )
    )


async def _timeline_notes(client: AsyncClient, headers: dict[str, str], pid: str) -> list[str]:
    res = await client.get(f"{ADMIN_PARCELS}/{pid}", headers=headers)
    assert res.status_code == 200
    return [e["note"] for e in res.json()["timeline"] if e["note"]]


async def test_a_parcel_below_the_limit_goes_back_into_planning(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    pid, _, _ = await parcel_at_depot(client, db_session, customer, code="RL-ONE")

    parcel = await _fail_times(db_session, pid, 1)

    assert (parcel.state, parcel.attempts, parcel.on_hold) == (ParcelState.AT_DEPOT, 1, False)
    assert [p.id for p in await service.plannable(db_session)] == [parcel.id]


async def test_the_parcel_is_held_at_the_limit_with_an_alert_and_the_customer_told(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    customer = await make_user(db_session)
    admin = await make_user(db_session, Role.admin)
    headers = await headers_for(client, admin)
    pid, _, _ = await parcel_at_depot(client, db_session, customer, code="RL-TWO")

    parcel = await _fail_times(db_session, pid, 2)
    await drain(dispatcher)

    assert (parcel.state, parcel.attempts, parcel.on_hold) == (ParcelState.AT_DEPOT, 2, True)
    assert await service.plannable(db_session) == []
    (alert,) = await _alerts(db_session, pid)
    assert alert.state is AlertState.open
    inbox = await notifications_of(db_session, customer)
    assert inbox[-1].type == "parcel_held"
    assert "RL-TWO" in inbox[-1].body
    assert (await _timeline_notes(client, headers, pid))[-1] == (
        "Back at the depot; on hold after 2 delivery attempts"
    )
    held = (await client.get(ADMIN_PARCELS, params={"on_hold": True}, headers=headers)).json()
    assert [p["id"] for p in held["items"]] == [pid]
    assert held["items"][0]["on_hold"] is True


async def test_an_admin_releases_a_held_parcel_for_one_more_attempt(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    customer = await make_user(db_session)
    admin = await make_user(db_session, Role.admin)
    headers = await headers_for(client, admin)
    pid, _, _ = await parcel_at_depot(client, db_session, customer, code="RL-REL")
    await _fail_times(db_session, pid, 2)
    await drain(dispatcher)

    res = await client.post(f"{ADMIN_PARCELS}/{pid}/release", headers=headers)
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["state"], body["on_hold"], body["attempts"]) == ("AT_DEPOT", False, 2)
    assert body["timeline"][-1]["note"] == service.RELEASED
    await drain(dispatcher)

    assert [str(p.id) for p in await service.plannable(db_session)] == [pid]
    (alert,) = await _alerts(db_session, pid)
    assert alert.state is AlertState.resolved
    kinds = list(await db_session.scalars(select(PlanningTriggerRow.kind)))
    assert "ParcelReleased" in kinds

    again = await client.post(f"{ADMIN_PARCELS}/{pid}/release", headers=headers)
    assert again.status_code == 409 and again.json()["code"] == "parcel_not_on_hold"

    # The extra attempt fails too: held again, and a new alert opens.
    parcel = await _fail_times(db_session, pid, 1)
    await drain(dispatcher)
    assert (parcel.attempts, parcel.on_hold) == (3, True)
    states = sorted(a.state.value for a in await _alerts(db_session, pid))
    assert states == ["open", "resolved"]


async def test_an_admin_closes_a_held_parcel_and_the_customer_is_told(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    customer = await make_user(db_session)
    admin = await make_user(db_session, Role.admin)
    headers = await headers_for(client, admin)
    customer_headers = await headers_for(client, customer)
    pid, _, _ = await parcel_at_depot(client, db_session, customer, code="RL-CLOSE")
    await _fail_times(db_session, pid, 2)
    await drain(dispatcher)

    res = await client.post(
        f"{ADMIN_PARCELS}/{pid}/close", json={"reason": "returned_to_sender"}, headers=headers
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert (body["state"], body["closed_reason"], body["on_hold"]) == (
        "CLOSED",
        "returned_to_sender",
        False,
    )
    assert body["timeline"][-1] == {**body["timeline"][-1], "state": "CLOSED"}
    assert body["timeline"][-1]["note"] == "Returned to the sender"
    await drain(dispatcher)

    (alert,) = await _alerts(db_session, pid)
    assert alert.state is AlertState.resolved
    closed = (await notifications_of(db_session, customer))[-1]
    assert closed.type == "parcel_closed"
    assert "RL-CLOSE" in closed.body and "goes back to" in closed.body
    # The customer sees the final state and why.
    mine = await client.get(f"/api/v1/customer/parcels/{pid}", headers=customer_headers)
    assert mine.json()["state"] == "CLOSED"
    assert mine.json()["timeline"][-1]["note"] == "Returned to the sender"

    again = await client.post(
        f"{ADMIN_PARCELS}/{pid}/close", json={"reason": "lost"}, headers=headers
    )
    assert again.status_code == 409 and again.json()["code"] == "parcel_not_closable"


async def test_a_failed_parcel_lost_with_its_robot_can_be_closed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    headers = await headers_for(client, await make_user(db_session, Role.admin))
    pid, _, _ = await parcel_at_depot(client, db_session, customer, code="RL-LOST")
    parcel = await db_session.get(Parcel, uuid.UUID(pid))
    assert parcel is not None
    service.assign(db_session, parcel)
    service.start_delivery(db_session, parcel)
    service.fail(db_session, parcel, "Robot offline")
    await db_session.commit()

    res = await client.post(
        f"{ADMIN_PARCELS}/{pid}/close", json={"reason": "lost"}, headers=headers
    )

    assert res.status_code == 200
    assert (res.json()["state"], res.json()["closed_reason"]) == ("CLOSED", "lost")


async def test_planned_parcels_cannot_be_closed_or_released(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    headers = await headers_for(client, await make_user(db_session, Role.admin))
    pid, _, _ = await parcel_at_depot(client, db_session, customer, code="RL-BUSY")
    parcel = await db_session.get(Parcel, uuid.UUID(pid))
    assert parcel is not None
    service.assign(db_session, parcel)
    await db_session.commit()

    closing = await client.post(
        f"{ADMIN_PARCELS}/{pid}/close", json={"reason": "lost"}, headers=headers
    )
    assert closing.status_code == 409
    assert closing.json()["details"] == {"state": "ASSIGNED"}
    releasing = await client.post(f"{ADMIN_PARCELS}/{pid}/release", headers=headers)
    assert releasing.status_code == 409
    bad = await client.post(
        f"{ADMIN_PARCELS}/{pid}/close", json={"reason": "burnt"}, headers=headers
    )
    assert bad.status_code == 422
    missing = uuid.uuid4()
    assert (
        await client.post(f"{ADMIN_PARCELS}/{missing}/release", headers=headers)
    ).status_code == 404
    res = await client.post(
        f"{ADMIN_PARCELS}/{missing}/close", json={"reason": "lost"}, headers=headers
    )
    assert res.status_code == 404


async def test_only_admins_release_or_close_parcels(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    pid, _, courier_headers = await parcel_at_depot(client, db_session, customer, code="RL-AUTH")
    for headers in (await headers_for(client, customer), courier_headers):
        assert (
            await client.post(f"{ADMIN_PARCELS}/{pid}/release", headers=headers)
        ).status_code == 403
        assert (
            await client.post(
                f"{ADMIN_PARCELS}/{pid}/close", json={"reason": "lost"}, headers=headers
            )
        ).status_code == 403


async def test_unlinked_parcels_can_be_returned_to_sender(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    headers = await headers_for(client, await make_user(db_session, Role.admin))
    pid, _, _ = await parcel_at_depot(client, db_session, "nobody-here@example.org", "RL-NONE")
    await drain(dispatcher)  # unmatched_recipient alert

    res = await client.post(
        f"{ADMIN_PARCELS}/{pid}/close",
        json={"reason": ParcelCloseReason.returned_to_sender},
        headers=headers,
    )
    await drain(dispatcher)

    assert res.status_code == 200
    db_session.expire_all()
    open_alerts = await db_session.scalars(
        select(Alert).where(Alert.parcel_id == uuid.UUID(pid), Alert.state != AlertState.resolved)
    )
    assert list(open_alerts) == []
