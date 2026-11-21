"""Outbox dispatcher: delivers committed outbox events to their registered handlers.

- **At least once.** Each handler runs in its own transaction together with a `HandlerRun` row;
  the event is marked dispatched afterwards. A crash in between redelivers the event, and the
  handlers that already ran are skipped (their `HandlerRun` exists). Handlers are idempotent on
  top of that.
- **Ordered per aggregate.** An event is only picked while no earlier event of the same
  `aggregate_key` is pending (including one waiting for a retry), and a failure in a batch holds
  back the rest of that aggregate. Events without a key are independent.
- **Retries.** A failing handler does not block other aggregates. The event is retried with
  exponential backoff; after `max_attempts` it is given up (`failed_at`) and an admin alert is
  raised. Errors are stored as handler + exception class, never raw messages.
- **No retry for robot side effects.** Handlers registered with `retry=False` are never run a
  second time: their failure gives the event up immediately (see `app/core/events.py`).
- **Single instance.** The worker holds a Postgres advisory lock (see `__main__`), so this loop
  is the only writer of `dispatched_at` and of stream entries. The lock is checked every few
  seconds, not fenced per write: robot commands must additionally claim their row (P4).
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from typing import Any

from sqlalchemy import Row, and_, exists, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.adapters.notify.base import Notifier
from app.core import events
from app.core.clock import clock
from app.core.events import HandlerContext, RegisteredHandler
from app.core.outbox import HandlerRun, OutboxEvent
from app.modules.notifications import service as notifications_service
from app.modules.notifications.events import AdminAlertRaised
from app.modules.notifications.schemas import AlertCode

logger = logging.getLogger("app.workers.dispatcher")

type SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


def _pending(model: Any) -> Any:
    return and_(model.dispatched_at.is_(None), model.failed_at.is_(None))


class Dispatcher:
    def __init__(
        self,
        sessions: SessionFactory,
        notifier: Notifier,
        *,
        batch_size: int = 50,
        max_attempts: int = 5,
        retry_base_seconds: float = 5,
        max_retry_seconds: float = 300,
    ) -> None:
        self._sessions = sessions
        self._notifier = notifier
        self._batch_size = batch_size
        self._max_attempts = max_attempts
        self._retry_base = retry_base_seconds
        self._max_retry = max_retry_seconds

    async def run(self, stop: asyncio.Event, wake: asyncio.Event, poll_seconds: float) -> None:
        while not stop.is_set():
            wake.clear()
            handled = await self.run_once(stop)
            if handled >= self._batch_size:
                continue  # more may be waiting
            waiters = [asyncio.ensure_future(stop.wait()), asyncio.ensure_future(wake.wait())]
            try:
                await asyncio.wait(waiters, timeout=poll_seconds, return_when="FIRST_COMPLETED")
            finally:
                for waiter in waiters:
                    waiter.cancel()

    async def run_once(self, stop: asyncio.Event | None = None) -> int:
        """Dispatch one batch of due events; returns how many were attempted. Stops between
        events once `stop` is set (shutdown or lost worker lock)."""
        rows = await self._claim()
        held_back: set[str] = set()
        attempted = 0
        for row in rows:
            if stop is not None and stop.is_set():
                break
            if row.aggregate_key is not None and row.aggregate_key in held_back:
                continue
            attempted += 1
            if not await self._dispatch(row) and row.aggregate_key is not None:
                held_back.add(row.aggregate_key)
        return attempted

    async def _claim(self) -> list[Row[Any]]:
        earlier = aliased(OutboxEvent)
        query = (
            select(OutboxEvent.id, OutboxEvent.type, OutboxEvent.aggregate_key, OutboxEvent.payload)
            .where(
                _pending(OutboxEvent),
                or_(
                    OutboxEvent.next_attempt_at.is_(None),
                    OutboxEvent.next_attempt_at <= clock.now(),
                ),
                ~exists().where(
                    earlier.aggregate_key == OutboxEvent.aggregate_key,
                    earlier.id < OutboxEvent.id,
                    _pending(earlier),
                ),
            )
            .order_by(OutboxEvent.id)
            .limit(self._batch_size)
        )
        async with self._sessions() as session:
            return list((await session.execute(query)).all())

    async def _dispatch(self, row: Row[Any]) -> bool:
        failures: list[str] = []
        retryable = True
        handlers = events.handlers_for(row.type)
        if handlers:
            try:
                event = events.decode(row.type, row.payload)
            except ValueError as exc:
                logger.error("Outbox event #%s (%s) cannot be decoded", row.id, row.type)
                failures.append(f"decode: {type(exc).__name__}")
            else:
                for handler in handlers:
                    try:
                        await self._run_handler(row.id, handler, event)
                    except Exception as exc:
                        # Class name only: exception text may hold addresses, URLs or secrets
                        # the log redaction does not know. The traceback is DEBUG-only.
                        logger.error(
                            "Handler %s failed for outbox event #%s (%s): %s",
                            handler.name,
                            row.id,
                            row.type,
                            type(exc).__name__,
                        )
                        logger.debug("Handler traceback", exc_info=True)
                        failures.append(f"{handler.name}: {type(exc).__name__}")
                        retryable &= handler.retry
        await self._finish(row.id, failures, retryable=retryable)
        return not failures

    async def _run_handler(self, event_id: int, handler: RegisteredHandler, event: Any) -> None:
        async with self._sessions() as session, session.begin():
            first_run = await session.scalar(
                insert(HandlerRun)
                .values(event_id=event_id, handler=handler.name, handled_at=clock.now())
                .on_conflict_do_nothing()
                .returning(HandlerRun.event_id)
            )
            if first_run is None:
                return  # done before a crash or a lost "dispatched" update
            await handler.func(
                session, event, HandlerContext(event_id, self._notifier, self._sessions)
            )

    async def _finish(self, event_id: int, failures: list[str], *, retryable: bool) -> None:
        async with self._sessions() as session, session.begin():
            row = await session.get(
                OutboxEvent, event_id, with_for_update=True, populate_existing=True
            )
            if row is None or row.dispatched_at is not None or row.failed_at is not None:
                return
            now = clock.now()
            if not failures:
                row.dispatched_at = now
                row.next_attempt_at = None
                return
            row.attempts += 1
            row.last_error = "; ".join(failures)[:500]
            if retryable and row.attempts < self._max_attempts:
                delay = min(self._retry_base * 2 ** (row.attempts - 1), self._max_retry)
                row.next_attempt_at = now + timedelta(seconds=delay)
                return
            row.failed_at = now
            logger.error(
                "Outbox event #%s (%s) given up after %s attempts", row.id, row.type, row.attempts
            )
            if row.type != AdminAlertRaised.__name__:  # never alert about a failed alert
                await notifications_service.raise_alert(
                    session, AlertCode.event_handler_failed, event_id=row.id
                )
