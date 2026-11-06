"""Single source of time for domain code (D17).

Domain code calls `clock.now()` (or depends on `get_clock`), never `datetime.now()`,
so tests can freeze and advance time with `FixedClock`.
"""

from datetime import UTC, datetime, timedelta
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, timezone-aware, in UTC."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """Test clock: returns a fixed instant until advanced."""

    def __init__(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FixedClock needs a timezone-aware datetime")
        self._now = at.astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta

    def set(self, at: datetime) -> None:
        if at.tzinfo is None:
            raise ValueError("FixedClock needs a timezone-aware datetime")
        self._now = at.astimezone(UTC)


class _ClockProxy:
    """Module-level handle that delegates to the active clock, so `set_clock` reaches
    every module that imported `clock`."""

    def __init__(self) -> None:
        self._impl: Clock = SystemClock()

    def now(self) -> datetime:
        return self._impl.now()


clock = _ClockProxy()


def set_clock(impl: Clock) -> None:
    clock._impl = impl


def reset_clock() -> None:
    clock._impl = SystemClock()


def get_clock() -> Clock:
    """FastAPI dependency."""
    return clock
