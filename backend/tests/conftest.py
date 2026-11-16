"""Test harness: a dedicated `<db>_test` database migrated to head once per session,
and one rolled-back transaction per test."""

import asyncio
import os
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.core.config import BACKEND_DIR, get_settings


def _test_database_url() -> str:
    settings = get_settings()
    if settings.test_database_url:
        return settings.test_database_url
    url = make_url(settings.database_url)
    return url.set(database=f"{url.database}_test").render_as_string(hide_password=False)


TEST_DATABASE_URL = _test_database_url()
# Point the app at the test database and never at a real robot, the cloud or a real planner,
# even if the developer's .env holds real tokens.
os.environ.update(
    APP_ENV="test",
    DATABASE_URL=TEST_DATABASE_URL,
    ROBOT_MODE="fake",
    FAKE_ROBOT_HOSTS="fake-robot-1,fake-robot-2,fake-robot-3",
    ROSBRIDGE_ENABLED="false",
    TACTILE_CLOUD_URL="http://tactile-cloud.invalid",
    TACTILE_TOKEN_TR3_1="",
    TACTILE_TOKEN_TR3_2="",
    TACTILE_TOKEN_TR4_1="",
    PLANNER_MODE="reference",
    PLANNER_URL="http://planner.invalid",
    NOTIFY_EMAIL="off",
    SMTP_HOST="smtp.invalid",
    JWT_SECRET="test-only-jwt-secret-0123456789abcdef0123456789",
    COOKIE_SECURE="false",
)
get_settings.cache_clear()

from app.adapters.notify.base import EmailMessage  # noqa: E402
from app.adapters.notify.factory import get_notifier  # noqa: E402
from app.core.clock import FixedClock, reset_clock, set_clock  # noqa: E402
from app.core.db import dispose_engine, get_session  # noqa: E402
from app.main import create_app  # noqa: E402
from app.modules.notifications.router import (  # noqa: E402
    get_stream_sessions,
    get_stream_settings,
)
from app.modules.notifications.stream import StreamSettings  # noqa: E402
from app.workers import handlers as _handlers  # noqa: E402, F401  # registers event handlers
from app.workers.dispatcher import Dispatcher, SessionFactory  # noqa: E402

FROZEN_NOW = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)


class RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    async def send_email(self, message: EmailMessage) -> None:
        self.sent.append(message)

    def last_code(self, to: str) -> str:
        """The 6-digit code in the latest email to `to`."""
        message = next(m for m in reversed(self.sent) if m.to == to)
        match = re.search(r"\b(\d{6})\b", message.body)
        assert match, message.body
        return match.group(1)


async def _ensure_database(url: str) -> None:
    target = make_url(url)
    admin = create_async_engine(target.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            exists = await conn.scalar(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": target.database},
            )
            if not exists:
                await conn.execute(text(f'CREATE DATABASE "{target.database}"'))
    finally:
        await admin.dispose()


@pytest.fixture(scope="session")
def migrated_database() -> Iterator[str]:
    asyncio.run(_ensure_database(TEST_DATABASE_URL))
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.attributes["database_url"] = TEST_DATABASE_URL
    cfg.attributes["configure_logger"] = False
    command.upgrade(cfg, "head")
    yield TEST_DATABASE_URL


@pytest.fixture(scope="session")
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine(migrated_database)
    yield eng
    await eng.dispose()
    await dispose_engine()


@pytest.fixture
async def db_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Session inside an outer transaction that is always rolled back; service commits
    become savepoint releases."""
    async with engine.connect() as conn:
        outer = await conn.begin()
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield session
        finally:
            await session.close()
            await outer.rollback()


@pytest.fixture
def clock() -> Iterator[FixedClock]:
    fixed = FixedClock(FROZEN_NOW)
    set_clock(fixed)
    yield fixed
    reset_clock()


@pytest.fixture
def mail() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture
def db_lock() -> asyncio.Lock:
    """SSE streams read concurrently with the end of the request that opened them; in tests both
    use the one test connection, so they take turns."""
    return asyncio.Lock()


# Streams in tests end after a short time so the buffered ASGI response completes.
TEST_STREAM_SETTINGS = StreamSettings(max_seconds=0.3, poll_seconds=0.05, replay_minutes=60)


@pytest.fixture
def app(
    db_session: AsyncSession, db_lock: asyncio.Lock, mail: RecordingNotifier, clock: FixedClock
) -> FastAPI:
    app = create_app()

    async def _session_override() -> AsyncIterator[AsyncSession]:
        # Same contract as get_session: commit on success, roll back on error (to the savepoint).
        try:
            yield db_session
            async with db_lock:
                await db_session.commit()
        except BaseException:
            async with db_lock:
                await db_session.rollback()
            raise

    @asynccontextmanager
    async def _stream_session() -> AsyncIterator[AsyncSession]:
        async with db_lock:
            yield db_session

    app.dependency_overrides[get_session] = _session_override
    app.dependency_overrides[get_notifier] = lambda: mail
    app.dependency_overrides[get_stream_sessions] = lambda: _stream_session
    app.dependency_overrides[get_stream_settings] = lambda: TEST_STREAM_SETTINGS
    return app


@pytest.fixture
def worker_sessions(db_session: AsyncSession) -> SessionFactory:
    """Sessions for the dispatcher on the test connection: their commits are savepoints."""
    conn = db_session.bind

    @asynccontextmanager
    async def sessions() -> AsyncIterator[AsyncSession]:
        session = AsyncSession(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield session
        finally:
            await session.close()

    return sessions


@pytest.fixture
def dispatcher(worker_sessions: SessionFactory, mail: RecordingNotifier) -> Dispatcher:
    return Dispatcher(worker_sessions, mail, max_attempts=3, retry_base_seconds=10)


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
