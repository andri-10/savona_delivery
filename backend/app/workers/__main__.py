"""Worker process entry point: `python -m app.workers`.

Runs the outbox dispatcher (P2), the robot telemetry poller (P3, read-only towards the robots)
and the planning orchestrator (P4; it plans missions, the dispatcher sends them). Only one worker
may be active: it holds a Postgres advisory lock for its whole life; a second instance waits as
a standby until the lock is free.
"""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable

import asyncpg

from app.adapters.notify.factory import get_notifier
from app.adapters.planner.factory import get_planner
from app.adapters.planner.http_client import HttpPlanner
from app.adapters.robots.factory import get_robot_gateway
from app.adapters.robots.tactile_rosbridge import RosbridgeHub
from app.core.clock import clock
from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.core.logging import configure_logging
from app.core.outbox import OUTBOX_CHANNEL
from app.core.pg_listen import PgListener, asyncpg_dsn
from app.modules.fleet.telemetry import Telemetry, rules_from
from app.workers import (
    handlers,  # noqa: F401  # registers every event handler
    healthcheck,
)
from app.workers.dispatcher import Dispatcher
from app.workers.orchestrator import Orchestrator

logger = logging.getLogger("app.workers")


async def _log_planner_health(planner: HttpPlanner) -> None:
    if await planner.health():
        logger.info("Planner service at PLANNER_URL is healthy")
    else:
        logger.warning("Planner service at PLANNER_URL does not answer /health")


WORKER_LOCK_ID = 4242
# The active worker notices a lost lock within LOCK_CHECK_S + LOCK_CHECK_TIMEOUT_S; a standby
# retries less often than that, so the two rarely overlap. (Not a fence: see dispatcher docs.)
LOCK_CHECK_S = 2
LOCK_CHECK_TIMEOUT_S = 5
STANDBY_RETRY_S = 15
# Session-level advisory lock and LISTEN need a direct (session-mode) Postgres connection, not
# a transaction-pooling proxy such as pgbouncer in transaction mode.
DB_ERRORS = (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError)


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
        except DB_ERRORS as exc:
            logger.warning("Cannot reach the database (%s); retrying", type(exc).__name__)
        if conn is not None:
            await conn.close()
        await _wait(stop, STANDBY_RETRY_S)
    return None


async def watch_lock(conn: asyncpg.Connection, stop: asyncio.Event) -> None:
    """Losing the lock connection means another worker may take over: stop at once."""
    try:
        while not stop.is_set():
            await _wait(stop, LOCK_CHECK_S)
            held = await conn.fetchval(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = $1 "
                "AND pid = pg_backend_pid() AND granted",
                WORKER_LOCK_ID,
                timeout=LOCK_CHECK_TIMEOUT_S,
            )
            if not held:
                logger.error("The worker lock is no longer held; stopping")
                return
    except DB_ERRORS as exc:
        logger.error("Lost the worker lock connection (%s); stopping", type(exc).__name__)
    finally:
        stop.set()


async def supervise(name: str, run: Callable[[], Awaitable[None]], stop: asyncio.Event) -> None:
    """Restart a crashed task with backoff until shutdown."""
    backoff = 1.0
    while not stop.is_set():
        try:
            await run()
            return
        except Exception as exc:
            logger.error(
                "Worker task %s crashed (%s); restarting in %.0f s",
                name,
                type(exc).__name__,
                backoff,
            )
            logger.debug("Worker task traceback", exc_info=True)
            await _wait(stop, backoff)
            backoff = min(backoff * 2, 60)


async def _serve(dsn: str, lock_conn: asyncpg.Connection, stop: asyncio.Event) -> None:
    """Run the worker tasks while this process holds the lock; returns when `stop` is set."""
    settings = get_settings()
    wake = asyncio.Event()
    dispatcher = Dispatcher(
        get_sessionmaker(),
        get_notifier(),
        max_attempts=settings.outbox_max_attempts,
        retry_base_seconds=settings.outbox_retry_base_seconds,
    )
    listener = PgListener(dsn, {OUTBOX_CHANNEL: lambda _: wake.set()}, on_connect=wake.set)
    ros = RosbridgeHub(settings, now=clock.now) if RosbridgeHub.enabled_for(settings) else None
    telemetry = Telemetry(
        sessions=get_sessionmaker(),
        gateway=get_robot_gateway(),
        rules=rules_from(settings),
        sample_s=settings.telemetry_sample_seconds,
        position_event_s=settings.telemetry_position_event_seconds,
        planned_timeout_s=settings.telemetry_planned_timeout_seconds,
        loading_timeout_s=settings.dispatch_loading_timeout_seconds
        if settings.loading_confirmation_required
        else None,
        stuck_s=settings.telemetry_mission_stuck_seconds,
        alert_clear_s=settings.telemetry_alert_clear_seconds,
        ros=ros,
    )
    planner = get_planner()
    if isinstance(planner, HttpPlanner):  # tell the operator now, never delaying the worker
        health_check = asyncio.create_task(_log_planner_health(planner))  # noqa: F841, RUF006
    orchestrator = Orchestrator(get_sessionmaker(), planner, get_robot_gateway(), settings)
    try:
        await asyncio.gather(
            supervise("orchestrator", lambda: orchestrator.run(stop), stop),
            supervise(
                "telemetry", lambda: telemetry.run(stop, settings.telemetry_poll_seconds), stop
            ),
            supervise(
                "outbox_dispatcher",
                lambda: dispatcher.run(stop, wake, settings.outbox_poll_seconds),
                stop,
            ),
            supervise("outbox_listener", lambda: listener.run(stop), stop),
            watch_lock(lock_conn, stop),
        )
    finally:
        stop.set()
        if ros is not None:
            ros.close()
        with contextlib.suppress(*DB_ERRORS):
            await lock_conn.close(timeout=5)


async def _heartbeat(stop: asyncio.Event) -> None:
    """Liveness for the container healthcheck (`app.workers.healthcheck`): the event loop runs."""
    while not stop.is_set():
        try:
            healthcheck.beat()
        except OSError as exc:
            logger.warning("Cannot write the worker heartbeat (%s)", type(exc).__name__)
        await _wait(stop, healthcheck.HEARTBEAT_S)


async def _relay(source: asyncio.Event, target: asyncio.Event) -> None:
    await source.wait()
    target.set()


async def run() -> None:
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown.set)

    dsn = asyncpg_dsn(get_settings().database_url)
    heartbeat = asyncio.create_task(_heartbeat(shutdown))
    try:
        # A lost lock (DB restart, failover, killed connection) sends the worker back to
        # standby instead of ending the process: it takes the lock again when it can.
        while not shutdown.is_set():
            lock_conn = await acquire_worker_lock(dsn, shutdown)
            if lock_conn is None:
                break
            logger.info("Worker started (outbox dispatcher)")
            term = asyncio.Event()  # this term ends on shutdown or when the lock is lost
            relay = asyncio.create_task(_relay(shutdown, term))
            try:
                await _serve(dsn, lock_conn, term)
            finally:
                relay.cancel()
            if not shutdown.is_set():
                logger.warning("Worker lost its lock; back to standby")
    finally:
        heartbeat.cancel()
        await dispose_engine()
        logger.info("Worker stopped")


def main() -> None:
    configure_logging(get_settings())
    asyncio.run(run())


if __name__ == "__main__":
    main()
