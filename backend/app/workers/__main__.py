"""Worker process entry point: `python -m app.workers`.

Runs the outbox dispatcher (P2) and, later, the telemetry pollers (P3) and the planning
orchestrator (P4). Only one worker may be active: it holds a Postgres advisory lock for its
whole life; a second instance waits as a standby until the lock is free.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable

import asyncpg

from app.adapters.notify.factory import get_notifier
from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.logging import configure_logging
from app.core.outbox import OUTBOX_CHANNEL
from app.core.pg_listen import PgListener, asyncpg_dsn
from app.workers import handlers  # noqa: F401  # registers every event handler
from app.workers.dispatcher import Dispatcher

logger = logging.getLogger("app.workers")

WORKER_LOCK_ID = 4242
STANDBY_RETRY_S = 5
LOCK_CHECK_S = 10


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def acquire_worker_lock(dsn: str, stop: asyncio.Event) -> asyncpg.Connection | None:
    """Session-level advisory lock on a dedicated connection; None if stopped while waiting."""
    announced = False
    while not stop.is_set():
        conn = None
        try:
            conn = await asyncpg.connect(dsn, timeout=10)
            if await conn.fetchval("SELECT pg_try_advisory_lock($1)", WORKER_LOCK_ID):
                return conn
            if not announced:
                logger.warning("Another worker holds the lock; waiting as standby")
                announced = True
        except (OSError, asyncpg.PostgresError, TimeoutError) as exc:
            logger.warning("Cannot reach the database (%s); retrying", type(exc).__name__)
        if conn is not None:
            await conn.close()
        await _wait(stop, STANDBY_RETRY_S)
    return None


async def watch_lock(conn: asyncpg.Connection, stop: asyncio.Event) -> None:
    """Losing the lock connection means another worker may take over: stop at once."""
    while not stop.is_set():
        await _wait(stop, LOCK_CHECK_S)
        try:
            await conn.execute("SELECT 1", timeout=10)
        except (OSError, asyncpg.PostgresError, TimeoutError):
            logger.error("Lost the worker lock connection; stopping")
            stop.set()


async def supervise(name: str, run: Callable[[], Awaitable[None]], stop: asyncio.Event) -> None:
    """Restart a crashed task with backoff until shutdown."""
    backoff = 1.0
    while not stop.is_set():
        try:
            await run()
            return
        except Exception:
            logger.exception("Worker task %s crashed; restarting in %.0f s", name, backoff)
            await _wait(stop, backoff)
            backoff = min(backoff * 2, 60)


async def run() -> None:
    settings = get_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    dsn = asyncpg_dsn(settings.database_url)
    lock_conn = await acquire_worker_lock(dsn, stop)
    if lock_conn is None:
        return
    logger.info("Worker started (outbox dispatcher)")
    wake = asyncio.Event()
    dispatcher = Dispatcher(
        get_sessionmaker(),
        get_notifier(),
        max_attempts=settings.outbox_max_attempts,
        retry_base_seconds=settings.outbox_retry_base_seconds,
    )
    listener = PgListener(dsn, {OUTBOX_CHANNEL: lambda _: wake.set()}, on_connect=wake.set)
    try:
        await asyncio.gather(
            supervise(
                "outbox_dispatcher",
                lambda: dispatcher.run(stop, wake, settings.outbox_poll_seconds),
                stop,
            ),
            supervise("outbox_listener", lambda: listener.run(stop), stop),
            watch_lock(lock_conn, stop),
        )
    finally:
        with contextlib.suppress(OSError, asyncpg.PostgresError, TimeoutError):
            await lock_conn.close(timeout=5)
        await dispose_engine()
        logger.info("Worker stopped")


def main() -> None:
    configure_logging(get_settings())
    asyncio.run(run())


if __name__ == "__main__":
    main()
