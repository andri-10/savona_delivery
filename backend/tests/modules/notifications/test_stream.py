"""SSE streams: who sees what, resume with Last-Event-ID, heartbeat, live wake-up, endings."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from fastapi.sse import ServerSentEvent
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.core.security import create_token
from app.core.stream_hub import StreamHub
from app.modules.identity.models import User
from app.modules.identity.schemas import Role
from app.modules.notifications.stream import (
    StreamContext,
    StreamSettings,
    Viewer,
    event_stream,
    parse_last_event_id,
    to_viewer,
)
from app.workers.dispatcher import Dispatcher
from tests.factories import headers_for, login, make_user
from tests.modules.logistics.helpers import ARRIVALS, add, announce, row
from tests.modules.notifications.helpers import (
    drain,
    events_of,
    open_stream,
    parcel_at_depot,
    parse_sse,
    stream_token,
)

CUSTOMER_STREAM = "/api/v1/customer/stream"
ADMIN_STREAM = "/api/v1/admin/stream"


def ids(events: list[dict[str, Any]]) -> list[int]:
    return [int(e["id"]) for e in events]


# ---------- what each viewer receives ----------


async def test_customer_stream_carries_only_the_callers_parcels_and_notifications(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    owner = await make_user(db_session)
    other = await make_user(db_session)
    mine, _, _ = await parcel_at_depot(client, db_session, owner, code="TRK-MINE")
    theirs, _, _ = await parcel_at_depot(client, db_session, other, code="TRK-THEIRS")
    await drain(dispatcher)

    events = await open_stream(client, owner, last_event_id=0)

    kinds = {e["event"] for e in events}
    assert kinds == {"parcel.updated", "notification.created"}
    for e in events:
        assert e["data"]["type"] == e["event"]  # data is the whole typed object
    parcels = {e["data"]["parcel"]["id"] for e in events if e["event"] == "parcel.updated"}
    assert parcels == {mine}
    notes = [e["data"]["notification"] for e in events if e["event"] == "notification.created"]
    assert [n["payload"]["parcel_id"] for n in notes] == [mine]
    assert theirs not in str(events)
    assert ids(events) == sorted(ids(events))


async def test_customer_stream_shows_the_current_state_of_the_parcel(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    owner = await make_user(db_session)
    await parcel_at_depot(client, db_session, owner)
    await drain(dispatcher)

    events = await open_stream(client, owner, last_event_id=0)

    updates = [e["data"]["parcel"] for e in events if e["event"] == "parcel.updated"]
    assert len(updates) == 2  # announced, then at depot: each rendered from the current row
    assert {u["state"] for u in updates} == {"AT_DEPOT"}
    assert "recipient_email" not in updates[0]  # the customer shape, not the admin one


async def test_admin_stream_carries_every_parcel_and_alerts_but_no_inbox_items(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    admin = await make_user(db_session, Role.admin)
    a = await make_user(db_session)
    first, _, _ = await parcel_at_depot(client, db_session, a)
    stray, _, _ = await parcel_at_depot(client, db_session, "nobody@example.org", code="TRK-X")
    await drain(dispatcher)

    events = await open_stream(client, admin, last_event_id=0)

    kinds = {e["event"] for e in events}
    assert kinds == {"admin.parcel.updated", "alert"}
    parcels = {e["data"]["parcel"]["id"] for e in events if e["event"] == "admin.parcel.updated"}
    assert parcels == {first, stray}
    (alert,) = [e["data"]["alert"] for e in events if e["event"] == "alert"]
    assert alert["code"] == "unmatched_recipient"
    assert alert["parcel_id"] == stray
    assert "nobody@example.org" not in alert["message"]  # fixed text per code


async def test_removed_parcels_reach_the_owner_and_admins_as_parcel_removed(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    owner = await make_user(db_session)
    other = await make_user(db_session)
    admin = await make_user(db_session, Role.admin)
    courier = await make_user(db_session, Role.courier)
    headers = await headers_for(client, courier)
    arrival_id = await announce(client, headers)
    created = await add(client, headers, arrival_id, [row("TRK-OOPS", owner.email)])
    parcel_id = created["created"][0]["id"]
    res = await client.delete(f"{ARRIVALS}/{arrival_id}/parcels/{parcel_id}", headers=headers)
    assert res.status_code == 204
    await drain(dispatcher)

    owner_events = await open_stream(client, owner, last_event_id=0)
    admin_events = await open_stream(client, admin, last_event_id=0)
    other_events = await open_stream(client, other, last_event_id=0)

    removed = {"type": "parcel.removed", "parcel_id": parcel_id}
    assert [e["data"] for e in owner_events if e["event"] == "parcel.removed"] == [removed]
    assert [e["data"] for e in admin_events if e["event"] == "parcel.removed"] == [removed]
    assert other_events == []
    # The parcel row is gone, so its earlier "announced" update is skipped, not sent empty.
    assert not [e for e in owner_events if e["event"] == "parcel.updated"]


# ---------- resume ----------


async def test_without_last_event_id_the_stream_starts_live(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    owner = await make_user(db_session)
    await parcel_at_depot(client, db_session, owner)
    await drain(dispatcher)

    assert await open_stream(client, owner) == []


async def test_last_event_id_resumes_after_that_event(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    owner = await make_user(db_session)
    await parcel_at_depot(client, db_session, owner)
    await drain(dispatcher)
    everything = await open_stream(client, owner, last_event_id=0)
    assert len(everything) == 3
    resume_after = everything[0]["id"]

    by_header = events_of(
        await client.get(
            CUSTOMER_STREAM,
            params={"token": stream_token(owner)},
            headers={"Last-Event-ID": resume_after},
        )
    )
    by_query = await open_stream(client, owner, last_event_id=resume_after)

    assert ids(by_header) == ids(everything)[1:]
    assert ids(by_query) == ids(everything)[1:]


def test_the_browsers_last_event_id_header_wins_over_the_query() -> None:
    assert parse_last_event_id("42", 7) == 42
    assert parse_last_event_id(None, 7) == 7
    assert parse_last_event_id("not-a-number", 7) == 7
    assert parse_last_event_id(None, None) is None


async def test_an_unknown_future_last_event_id_starts_live_instead_of_skipping_events(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    owner = await make_user(db_session)
    await parcel_at_depot(client, db_session, owner)
    await drain(dispatcher)

    assert await open_stream(client, owner, last_event_id=10**12) == []


async def test_replay_is_limited_to_the_replay_window(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher, clock: FixedClock
) -> None:
    owner = await make_user(db_session)
    token = await login(client, owner.email)  # before the clock moves
    await parcel_at_depot(client, db_session, owner)
    await drain(dispatcher)
    clock.advance(timedelta(minutes=61))
    stream = create_token(owner.id, "customer", "stream", timedelta(seconds=60))

    res = await client.get(CUSTOMER_STREAM, params={"token": stream, "last_event_id": 0})

    assert token
    assert events_of(res) == []


# ---------- connection behaviour ----------


async def test_stream_announces_retry_and_sends_heartbeats_when_idle(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    owner = await make_user(db_session)

    res = await client.get(CUSTOMER_STREAM, params={"token": stream_token(owner)})

    assert res.status_code == 200
    assert res.headers["cache-control"] == "no-cache"
    messages = parse_sse(res.text)
    assert messages[0] == {"comment": "connected", "retry": "3000"}
    assert {"comment": "heartbeat"} in messages


async def test_stream_tokens_are_checked_per_role(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    customer = await make_user(db_session)
    courier = await make_user(db_session, Role.courier)
    admin = await make_user(db_session, Role.admin)
    access = create_token(customer.id, "customer", "access", timedelta(minutes=15))

    assert (await client.get(CUSTOMER_STREAM)).status_code == 401
    assert (await client.get(CUSTOMER_STREAM, params={"token": access})).status_code == 401
    forbidden = [
        (CUSTOMER_STREAM, courier),
        (CUSTOMER_STREAM, admin),
        (ADMIN_STREAM, customer),
    ]
    for path, user in forbidden:
        res = await client.get(path, params={"token": stream_token(user)})
        assert res.status_code == 403, (path, user.role)


# ---------- the stream loop itself (live wake-ups, endings) ----------


@pytest.fixture
def stream_ctx(db_session: AsyncSession) -> StreamContext:
    @asynccontextmanager
    async def sessions() -> AsyncIterator[AsyncSession]:
        yield db_session

    # Long poll: in these tests only an explicit hub.wake() makes the stream read.
    return StreamContext(
        hub=StreamHub(),
        sessions=sessions,
        settings=StreamSettings(max_seconds=30, poll_seconds=30, replay_minutes=60),
    )


async def viewer_of(session: AsyncSession, user: User) -> Viewer:
    return await to_viewer(session, user.id, user.role, user.token_version)


async def next_event(stream: AsyncGenerator[ServerSentEvent]) -> ServerSentEvent:
    return await asyncio.wait_for(anext(stream), 2)


async def test_a_published_event_reaches_an_open_stream_when_the_hub_wakes_it(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    stream_ctx: StreamContext,
) -> None:
    owner = await make_user(db_session)
    stream = event_stream(stream_ctx, await viewer_of(db_session, owner), None)
    assert (await next_event(stream)).comment == "connected"
    pending = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)
    assert not pending.done()  # nothing published yet: the stream waits
    assert stream_ctx.hub.subscriber_count == 1

    parcel_id, _, _ = await parcel_at_depot(client, db_session, owner)
    await drain(dispatcher)
    stream_ctx.hub.wake("42")

    first = await asyncio.wait_for(pending, 2)
    assert first.event == "parcel.updated"
    assert str(first.data.parcel.id) == parcel_id
    await stream.aclose()


async def test_a_disconnected_client_leaves_no_subscription_behind(
    db_session: AsyncSession, stream_ctx: StreamContext
) -> None:
    owner = await make_user(db_session)
    stream = event_stream(stream_ctx, await viewer_of(db_session, owner), None)
    await next_event(stream)
    pending = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)
    assert stream_ctx.hub.subscriber_count == 1

    pending.cancel()  # what the server does when the client goes away
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert stream_ctx.hub.subscriber_count == 0


async def test_server_shutdown_ends_open_streams(
    db_session: AsyncSession, stream_ctx: StreamContext
) -> None:
    owner = await make_user(db_session)
    stream = event_stream(stream_ctx, await viewer_of(db_session, owner), None)
    await next_event(stream)
    pending = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)

    stream_ctx.hub.close()

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(pending, 2)
    assert stream_ctx.hub.subscriber_count == 0


async def test_a_password_reset_ends_an_open_stream_at_its_next_read(
    db_session: AsyncSession, stream_ctx: StreamContext
) -> None:
    owner = await make_user(db_session)
    stream = event_stream(stream_ctx, await viewer_of(db_session, owner), None)
    await next_event(stream)
    pending = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)

    owner.token_version += 1  # what confirm_password_reset does
    await db_session.commit()
    stream_ctx.hub.wake()

    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(pending, 2)


async def test_the_stream_closes_itself_after_its_maximum_lifetime(
    db_session: AsyncSession, stream_ctx: StreamContext
) -> None:
    owner = await make_user(db_session)
    ctx = StreamContext(
        hub=stream_ctx.hub,
        sessions=stream_ctx.sessions,
        settings=StreamSettings(max_seconds=0.1, poll_seconds=30, replay_minutes=60),
    )

    received = [e async for e in event_stream(ctx, await viewer_of(db_session, owner), None)]

    assert [e.comment for e in received] == ["connected"]


async def test_heartbeats_keep_coming_while_other_users_events_wake_the_stream(
    db_session: AsyncSession, stream_ctx: StreamContext
) -> None:
    owner = await make_user(db_session)
    ctx = StreamContext(
        hub=stream_ctx.hub,
        sessions=stream_ctx.sessions,
        settings=StreamSettings(max_seconds=0.5, poll_seconds=0.1, replay_minutes=60),
    )

    async def busy_neighbours() -> None:
        while True:
            ctx.hub.wake()  # events for someone else: nothing to send to this viewer
            await asyncio.sleep(0.02)

    noise = asyncio.create_task(busy_neighbours())
    try:
        received = [e async for e in event_stream(ctx, await viewer_of(db_session, owner), None)]
    finally:
        noise.cancel()

    assert [e.comment for e in received].count("heartbeat") >= 3
