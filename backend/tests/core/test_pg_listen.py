"""LISTEN/NOTIFY wiring on real connections (notifications only exist after a commit)."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import asyncpg
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core import outbox
from app.core.outbox import OUTBOX_CHANNEL, OutboxEvent
from app.core.pg_listen import PgListener, asyncpg_dsn

CHANNEL = "savona_test_channel"


@dataclass(frozen=True)
class Probed:
    n: int


@pytest.fixture
async def heard(migrated_database: str) -> AsyncIterator[dict[str, list[str]]]:
    received: dict[str, list[str]] = {CHANNEL: [], OUTBOX_CHANNEL: [], "connects": []}
    listener = PgListener(
        asyncpg_dsn(migrated_database),
        {c: received[c].append for c in (CHANNEL, OUTBOX_CHANNEL)},
        on_connect=lambda: received["connects"].append("up"),
    )
    stop = asyncio.Event()
    task = asyncio.create_task(listener.run(stop))
    await asyncio.wait_for(listener.connected.wait(), 5)
    yield received
    stop.set()
    await asyncio.wait_for(task, 10)


async def until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(3):
        while not condition():  # noqa: ASYNC110  # polling a plain list filled by a callback
            await asyncio.sleep(0.02)


async def test_listener_receives_committed_notifications_only(
    heard: dict[str, list[str]], migrated_database: str
) -> None:
    conn = await asyncpg.connect(asyncpg_dsn(migrated_database))
    try:
        async with conn.transaction():
            await conn.execute(f"SELECT pg_notify('{CHANNEL}', 'committed')")
        tx = conn.transaction()
        await tx.start()
        await conn.execute(f"SELECT pg_notify('{CHANNEL}', 'rolled-back')")
        await tx.rollback()
    finally:
        await conn.close()

    await until(lambda: heard[CHANNEL])
    await asyncio.sleep(0.1)
    assert heard[CHANNEL] == ["committed"]
    assert heard["connects"] == ["up"]


async def test_committing_outbox_rows_wakes_the_dispatcher(
    heard: dict[str, list[str]], engine: AsyncEngine
) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        row = outbox.add(session, Probed(n=1))
        await session.commit()
        try:
            await until(lambda: heard[OUTBOX_CHANNEL])
        finally:
            await session.execute(delete(OutboxEvent).where(OutboxEvent.id == row.id))
            await session.commit()
