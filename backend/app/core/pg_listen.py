"""Postgres LISTEN on a dedicated asyncpg connection, reconnecting with backoff.

Notifications are only a wake-up signal: whoever listens re-reads the database, so a
notification lost while reconnecting costs latency, never data (`on_connect` fires after every
(re)connect so listeners can catch up).
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable

import asyncpg
from sqlalchemy import make_url

logger = logging.getLogger("app.pg_listen")


def asyncpg_dsn(database_url: str) -> str:
    """SQLAlchemy URL (`postgresql+asyncpg://…`) → plain libpq DSN for asyncpg."""
    return make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)


class PgListener:
    def __init__(
        self,
        dsn: str,
        channels: dict[str, Callable[[str], None]],
        *,
        on_connect: Callable[[], None] | None = None,
        check_every_s: float = 30,
        max_backoff_s: float = 30,
    ) -> None:
        self._dsn = dsn
        self._channels = channels
        self._on_connect = on_connect
        self._check_every_s = check_every_s
        self._max_backoff_s = max_backoff_s
        self.connected = asyncio.Event()

    async def run(self, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set():
            try:
                await self._listen_until_lost(stop)
                backoff = 1.0
            except (OSError, asyncpg.PostgresError, TimeoutError) as exc:
                # Message only: asyncpg errors never contain the password, but keep it short.
                logger.warning("LISTEN connection lost (%s); retrying", type(exc).__name__)
            finally:
                self.connected.clear()
            if stop.is_set():
                break
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=backoff)
            backoff = min(backoff * 2, self._max_backoff_s)

    async def _listen_until_lost(self, stop: asyncio.Event) -> None:
        conn = await asyncpg.connect(self._dsn, timeout=10)
        try:
            for channel, callback in self._channels.items():
                await conn.add_listener(channel, self._forward(callback))
            self.connected.set()
            if self._on_connect:
                self._on_connect()
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self._check_every_s)
                except TimeoutError:
                    await conn.execute("SELECT 1", timeout=10)  # raises when the link is gone
        finally:
            try:
                await conn.close(timeout=5)
            except (OSError, asyncpg.PostgresError, TimeoutError):
                conn.terminate()

    @staticmethod
    def _forward(callback: Callable[[str], None]) -> Callable[..., None]:
        def listener(_conn: object, _pid: int, _channel: str, payload: str) -> None:
            callback(payload)

        return listener
