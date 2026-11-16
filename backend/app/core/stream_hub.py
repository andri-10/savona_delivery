"""In-process fan-out for SSE connections in the API process.

The worker publishes stream entries and `NOTIFY app_events`; the API's `PgListener` calls
`hub.wake()`, and every open stream re-reads the entries after its own cursor. Streams carry
no data through the hub, so a missed wake-up only delays an event until the next poll.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

STREAM_CHANNEL = "app_events"


class StreamHub:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Event] = set()
        self.closing = False

    @contextmanager
    def subscribe(self) -> Iterator[asyncio.Event]:
        wake = asyncio.Event()
        wake.set()  # read once right away
        self._subscribers.add(wake)
        try:
            yield wake
        finally:
            self._subscribers.discard(wake)

    def wake(self, _payload: str = "") -> None:
        for wake in self._subscribers:
            wake.set()

    def close(self) -> None:
        """Server shutdown: open streams end at their next wake-up."""
        self.closing = True
        self.wake()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)
