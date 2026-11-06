from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.core.clock import FixedClock, SystemClock, clock, reset_clock, set_clock


@pytest.fixture(autouse=True)
def _restore_clock() -> Iterator[None]:
    yield
    reset_clock()


def test_system_clock_returns_aware_utc() -> None:
    now = SystemClock().now()

    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_fixed_clock_normalises_to_utc_and_advances() -> None:
    rome = timezone(timedelta(hours=1))
    fixed = FixedClock(datetime(2026, 11, 20, 11, 0, tzinfo=rome))

    assert fixed.now() == datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    fixed.advance(timedelta(minutes=30))
    assert fixed.now() == datetime(2026, 11, 20, 10, 30, tzinfo=UTC)


def test_fixed_clock_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError):
        FixedClock(datetime(2026, 11, 20, 10, 0))


def test_set_clock_is_seen_through_the_shared_clock() -> None:
    at = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    set_clock(FixedClock(at))

    assert clock.now() == at
