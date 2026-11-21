"""Inbox notifications created by event handlers, owner-only inbox endpoints, optional email."""

from datetime import timedelta

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.core.outbox import OutboxEvent
from app.modules.identity.schemas import Role
from app.modules.notifications.models import StreamEntry
from app.modules.parcels import service as parcels_service
from app.modules.parcels.models import Parcel
from app.workers.dispatcher import Dispatcher
from tests.conftest import RecordingNotifier
from tests.factories import customer_id_of, headers_for, make_user
from tests.modules.logistics.helpers import ARRIVALS, add, announce, arrive, row
from tests.modules.notifications.helpers import (
    INBOX,
    count,
    drain,
    notifications_of,
    outbox_rows,
    parcel_at_depot,
)


async def test_customer_is_notified_once_when_their_parcel_reaches_the_depot(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    customer = await make_user(db_session)
    parcel_id, _, _ = await parcel_at_depot(client, db_session, customer, code="TRK-AT-DEPOT")

    await drain(dispatcher)

    res = await client.get(INBOX, headers=await headers_for(client, customer))
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 1
    (item,) = body["items"]
    assert item["type"] == "parcel_at_depot"
    assert "TRK-AT-DEPOT" in item["body"]
    assert item["payload"]["parcel_id"] == parcel_id
    assert item["read_at"] is None


async def test_nothing_is_created_before_the_dispatcher_runs(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    await parcel_at_depot(client, db_session, customer)

    assert await notifications_of(db_session, customer) == []


async def test_inbox_is_newest_first_and_filters_unread(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    customer = await make_user(db_session)
    await parcel_at_depot(client, db_session, customer, code="TRK-FIRST")
    await parcel_at_depot(client, db_session, customer, code="TRK-SECOND")
    await drain(dispatcher)
    headers = await headers_for(client, customer)

    items = (await client.get(INBOX, headers=headers)).json()["items"]
    assert ["TRK-SECOND" in items[0]["body"], "TRK-FIRST" in items[1]["body"]] == [True, True]

    res = await client.post(f"{INBOX}/{items[1]['id']}/read", headers=headers)
    assert res.status_code == 204

    unread = (await client.get(INBOX, headers=headers, params={"unread_only": True})).json()
    assert [n["id"] for n in unread["items"]] == [items[0]["id"]]
    assert unread["total"] == 1


async def test_marking_read_twice_keeps_the_first_read_time(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher, clock: FixedClock
) -> None:
    customer = await make_user(db_session)
    await parcel_at_depot(client, db_session, customer)
    await drain(dispatcher)
    headers = await headers_for(client, customer)
    (item,) = (await client.get(INBOX, headers=headers)).json()["items"]

    await client.post(f"{INBOX}/{item['id']}/read", headers=headers)
    first_read = (await client.get(INBOX, headers=headers)).json()["items"][0]["read_at"]
    clock.advance(timedelta(minutes=5))
    res = await client.post(f"{INBOX}/{item['id']}/read", headers=headers)

    assert res.status_code == 204
    assert (await client.get(INBOX, headers=headers)).json()["items"][0]["read_at"] == first_read


async def test_customers_never_see_or_mark_other_customers_notifications(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    owner = await make_user(db_session)
    other = await make_user(db_session)
    await parcel_at_depot(client, db_session, owner)
    await drain(dispatcher)
    (item,) = (await client.get(INBOX, headers=await headers_for(client, owner))).json()["items"]
    other_headers = await headers_for(client, other)

    assert (await client.get(INBOX, headers=other_headers)).json() == {
        "items": [],
        "total": 0,
        "page": 1,
        "size": 20,
    }
    res = await client.post(f"{INBOX}/{item['id']}/read", headers=other_headers)
    assert res.status_code == 404
    assert res.json()["code"] == "not_found"
    assert (await notifications_of(db_session, owner))[0].read_at is None


async def test_marking_an_unknown_notification_is_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    res = await client.post(
        f"{INBOX}/00000000-0000-0000-0000-000000000000/read",
        headers=await headers_for(client, customer),
    )
    assert res.status_code == 404


async def test_inbox_is_for_customers_only(client: AsyncClient, db_session: AsyncSession) -> None:
    courier = await make_user(db_session, Role.courier)
    res = await client.get(INBOX, headers=await headers_for(client, courier))
    assert res.status_code == 403
    assert (await client.get(INBOX)).status_code == 401


async def test_a_customer_who_verifies_after_arrival_is_notified_once(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    late = await make_user(db_session, verified=False)
    parcel_id, _, _ = await parcel_at_depot(client, db_session, late.email)
    # Verification links the parcel (identity → parcels.link_unmatched) after it is at the depot.
    customer_id = await customer_id_of(db_session, late)
    late.email_verified = True
    await parcels_service.link_unmatched(db_session, late.email, customer_id)
    await db_session.commit()

    await drain(dispatcher)

    (note,) = await notifications_of(db_session, late)
    assert note.type == "parcel_at_depot"
    assert note.payload["parcel_id"] == parcel_id


async def test_linking_before_arrival_and_the_arrival_still_notify_only_once(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    late = await make_user(db_session, verified=False)
    courier = await make_user(db_session, Role.courier)
    headers = await headers_for(client, courier)
    arrival_id = await announce(client, headers)
    await add(client, headers, arrival_id, [row("TRK-LINK", late.email)])
    customer_id = await customer_id_of(db_session, late)
    late.email_verified = True
    await parcels_service.link_unmatched(db_session, late.email, customer_id)
    await db_session.commit()
    await arrive(client, headers, arrival_id)
    # Both the link event and the AT_DEPOT event now describe "at the depot".

    await drain(dispatcher)

    assert [n.type for n in await notifications_of(db_session, late)] == ["parcel_at_depot"]


async def test_failed_delivery_attempts_are_notified_each_time(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    customer = await make_user(db_session)
    parcel_id, _, _ = await parcel_at_depot(client, db_session, customer, code="TRK-FAIL")
    parcel = await db_session.get(Parcel, parcel_id)
    assert parcel is not None
    for _ in range(2):
        parcels_service.assign(db_session, parcel)
        parcels_service.start_delivery(db_session, parcel)
        parcels_service.fail(db_session, parcel, "Nobody at the door")
        parcels_service.return_to_depot(db_session, parcel)
    await db_session.commit()

    await drain(dispatcher)

    inbox = await notifications_of(db_session, customer)
    types = [n.type for n in inbox]
    # The second failure reaches the retry limit (D18): the parcel is held at the depot.
    assert types == [
        "parcel_at_depot",
        *["parcel_on_its_way", "parcel_failed"] * 2,
        "parcel_held",
    ]
    first_failure, last_failure = inbox[2], inbox[4]
    assert "TRK-FAIL" in first_failure.body
    assert "Nobody at the door" not in first_failure.body  # internal notes stay internal
    assert "delivered again" in first_failure.body
    assert "campus staff will decide" in last_failure.body
    assert "2 times" in inbox[5].body


async def test_customer_is_told_when_the_courier_removes_their_announced_parcel(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    customer = await make_user(db_session)
    courier = await make_user(db_session, Role.courier)
    headers = await headers_for(client, courier)
    arrival_id = await announce(client, headers)
    created = await add(
        client, headers, arrival_id, [row("TRK-GONE", customer.email), row("TRK-STRAY")]
    )
    res = await client.delete(f"{ARRIVALS}/{arrival_id}", headers=headers)
    assert res.status_code == 204

    await drain(dispatcher)

    (note,) = await notifications_of(db_session, customer)
    assert note.type == "parcel_removed"
    assert "TRK-GONE" in note.body and "Riviera Express" in note.body
    assert note.payload["parcel_id"] is None  # nothing left to open
    assert created["created"][1]["customer_matched"] is False


async def test_unmatched_recipients_raise_an_admin_alert_unless_linked_meanwhile(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    late = await make_user(db_session, verified=False)
    courier = await make_user(db_session, Role.courier)
    headers = await headers_for(client, courier)
    arrival_id = await announce(client, headers)
    created = await add(
        client, headers, arrival_id, [row("TRK-NOBODY"), row("TRK-LATE", late.email)]
    )
    late.email_verified = True
    await parcels_service.link_unmatched(
        db_session, late.email, await customer_id_of(db_session, late)
    )
    await db_session.commit()

    await drain(dispatcher)

    (alert,) = await outbox_rows(db_session, "AdminAlertRaised")
    assert alert.payload["code"] == "unmatched_recipient"
    assert alert.payload["severity"] == "warning"
    assert alert.payload["parcel_id"] == created["created"][0]["id"]


async def test_email_copy_is_sent_only_to_users_who_turned_it_on(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    mail: RecordingNotifier,
) -> None:
    wants = await make_user(db_session)
    quiet = await make_user(db_session)
    res = await client.patch(
        "/api/v1/me", headers=await headers_for(client, wants), json={"notify_email": True}
    )
    assert res.status_code == 200
    await parcel_at_depot(client, db_session, wants, code="TRK-MAIL")
    await parcel_at_depot(client, db_session, quiet, code="TRK-QUIET")
    mail.sent.clear()

    await drain(dispatcher)

    (email,) = mail.sent
    assert email.to == wants.email
    assert email.subject == "Your parcel is at the campus depot"
    assert "TRK-MAIL" in email.body
    assert len(await notifications_of(db_session, quiet)) == 1  # in-app only


async def test_a_redelivered_event_creates_no_second_notification_entry_or_email(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    mail: RecordingNotifier,
) -> None:
    customer = await make_user(db_session)
    customer.notify_email = True
    await db_session.commit()
    await parcel_at_depot(client, db_session, customer)
    mail.sent.clear()
    await drain(dispatcher)
    entries = await count(db_session, StreamEntry)
    # Simulate a crash after the handlers committed, for every event: all are delivered again.
    await db_session.execute(update(OutboxEvent).values(dispatched_at=None))
    await db_session.commit()

    assert await drain(dispatcher) > 0

    assert len(await notifications_of(db_session, customer)) == 1
    assert len(mail.sent) == 1
    assert await count(db_session, StreamEntry) == entries
    assert len(await outbox_rows(db_session, "NotificationCreated")) == 1
