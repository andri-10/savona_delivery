"""Outbox dispatcher: at-least-once delivery, per-aggregate order, retries, redelivery."""

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import events, outbox
from app.core.clock import FixedClock
from app.core.events import HandlerContext, RegisteredHandler
from app.core.outbox import HandlerRun, OutboxEvent
from app.modules.notifications.models import StreamEntry
from app.workers.dispatcher import Dispatcher
from tests.modules.notifications.helpers import count, drain, outbox_rows


@dataclass(frozen=True)
class Pinged:
    group: str | None
    n: int

    def aggregate_key(self) -> str | None:
        return f"ping:{self.group}" if self.group else None


@dataclass(frozen=True)
class NobodyListens:
    n: int


@dataclass
class Recorder:
    log: list[int] = field(default_factory=list)
    second_log: list[int] = field(default_factory=list)
    failing: set[int] = field(default_factory=set)
    second_failing: set[int] = field(default_factory=set)


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    recorder = Recorder()

    async def record(session: AsyncSession, event: Pinged, ctx: HandlerContext) -> None:
        if event.n in recorder.failing:
            raise RuntimeError("smtp://user:secret@host refused")  # must not be stored
        recorder.log.append(event.n)

    async def second(session: AsyncSession, event: Pinged, ctx: HandlerContext) -> None:
        # Writes, then fails: its write must be rolled back, the first handler's kept.
        outbox.add(session, NobodyListens(n=event.n))
        await session.flush()
        if event.n in recorder.second_failing:
            raise ValueError("second handler failed")
        recorder.second_log.append(event.n)

    monkeypatch.setitem(events._event_types, "Pinged", Pinged)
    monkeypatch.setitem(
        events._handlers,
        "Pinged",
        [RegisteredHandler("tests.record", record), RegisteredHandler("tests.second", second)],
    )
    return recorder


async def emit(session: AsyncSession, *pings: Any) -> list[int]:
    rows = [outbox.add(session, p) for p in pings]
    await session.commit()
    return [r.id for r in rows]


async def row(session: AsyncSession, event_id: int) -> OutboxEvent:
    session.expire_all()
    found = await session.get(OutboxEvent, event_id)
    assert found is not None
    return found


async def test_handlers_run_and_events_are_marked_dispatched(
    db_session: AsyncSession, dispatcher: Dispatcher, rec: Recorder
) -> None:
    ids = await emit(db_session, Pinged("a", 1), Pinged(None, 2))

    await drain(dispatcher)

    assert rec.log == [1, 2]
    for event_id in ids:
        assert (await row(db_session, event_id)).dispatched_at is not None
        assert await count(db_session, HandlerRun, HandlerRun.event_id == event_id) == 2


async def test_events_without_handlers_are_marked_dispatched(
    db_session: AsyncSession, dispatcher: Dispatcher
) -> None:
    (event_id,) = await emit(db_session, NobodyListens(n=1))

    await drain(dispatcher)

    assert (await row(db_session, event_id)).dispatched_at is not None


async def test_events_of_one_aggregate_are_handled_in_insertion_order(
    db_session: AsyncSession, dispatcher: Dispatcher, rec: Recorder
) -> None:
    await emit(db_session, *(Pinged("a" if n % 2 else "b", n) for n in range(1, 9)))

    await drain(dispatcher)

    assert [n for n in rec.log if n % 2] == [1, 3, 5, 7]
    assert [n for n in rec.log if not n % 2] == [2, 4, 6, 8]


async def test_a_failing_event_holds_back_its_aggregate_but_not_other_aggregates(
    db_session: AsyncSession, dispatcher: Dispatcher, rec: Recorder, clock: FixedClock
) -> None:
    first, second, other = await emit(db_session, Pinged("a", 1), Pinged("a", 2), Pinged("b", 3))
    rec.failing.add(1)

    await drain(dispatcher)

    assert rec.log == [3]
    failed = await row(db_session, first)
    assert failed.attempts == 1
    assert failed.dispatched_at is None
    assert failed.next_attempt_at == clock.now() + timedelta(seconds=10)
    assert failed.last_error == "tests.record: RuntimeError"  # never the exception text
    assert (await row(db_session, second)).dispatched_at is None  # waits behind event 1
    assert (await row(db_session, other)).dispatched_at is not None

    assert await dispatcher.run_once() == 0  # nothing due before the backoff ends

    rec.failing.clear()
    clock.advance(timedelta(seconds=10))
    await drain(dispatcher)

    assert rec.log == [3, 1, 2]


async def test_retries_back_off_exponentially_then_give_up_with_an_admin_alert(
    db_session: AsyncSession, dispatcher: Dispatcher, rec: Recorder, clock: FixedClock
) -> None:
    failing, _ = await emit(db_session, Pinged("a", 1), Pinged("a", 2))
    rec.failing.add(1)

    await drain(dispatcher)
    assert (await row(db_session, failing)).next_attempt_at == clock.now() + timedelta(seconds=10)
    clock.advance(timedelta(seconds=10))
    await drain(dispatcher)
    assert (await row(db_session, failing)).next_attempt_at == clock.now() + timedelta(seconds=20)
    clock.advance(timedelta(seconds=20))
    await drain(dispatcher)  # third attempt = max_attempts: given up

    given_up = await row(db_session, failing)
    assert given_up.attempts == 3
    assert given_up.failed_at == clock.now()
    assert rec.log == [2]  # the rest of the aggregate goes on after giving up
    (alert,) = await outbox_rows(db_session, "AdminAlertRaised")
    assert alert.payload["code"] == "event_handler_failed"
    assert alert.payload["event_id"] == failing
    assert alert.dispatched_at is not None  # published to the admin stream
    entry = await db_session.scalar(select(StreamEntry).where(StreamEntry.event_id == alert.id))
    assert entry is not None and entry.admin and entry.user_ids == []


async def test_a_redelivered_event_skips_the_handlers_that_already_ran(
    db_session: AsyncSession, dispatcher: Dispatcher, rec: Recorder
) -> None:
    (event_id,) = await emit(db_session, Pinged("a", 1))
    await drain(dispatcher)
    # Crash after the handlers committed but before "dispatched" was saved:
    await db_session.execute(
        update(OutboxEvent).where(OutboxEvent.id == event_id).values(dispatched_at=None)
    )
    await db_session.commit()

    await drain(dispatcher)

    assert rec.log == [1]
    assert rec.second_log == [1]
    assert (await row(db_session, event_id)).dispatched_at is not None
    assert len(await outbox_rows(db_session, "NobodyListens")) == 1


async def test_a_failed_handler_rolls_back_only_its_own_work_and_alone_is_retried(
    db_session: AsyncSession, dispatcher: Dispatcher, rec: Recorder, clock: FixedClock
) -> None:
    (event_id,) = await emit(db_session, Pinged("a", 1))
    rec.second_failing.add(1)

    await drain(dispatcher)

    assert rec.log == [1]
    assert await outbox_rows(db_session, "NobodyListens") == []  # rolled back with the failure
    assert (await row(db_session, event_id)).last_error == "tests.second: ValueError"

    rec.second_failing.clear()
    clock.advance(timedelta(seconds=10))
    await drain(dispatcher)

    assert rec.log == [1]  # the first handler is not run again
    assert rec.second_log == [1]
    assert len(await outbox_rows(db_session, "NobodyListens")) == 1
