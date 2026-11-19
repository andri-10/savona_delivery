"""Static EMS: L(t) from the fixed schedule, coverage checks, charging time per level."""

import datetime as dt

import pytest

from app.adapters.energy.base import EnergyProfile, Slot
from app.adapters.energy.static import (
    DEFAULT_PROFILE,
    DEFAULT_SCHEDULE,
    StaticEnergyProvider,
    schedule_problems,
    split_by_level,
)

ROME = "Europe/Rome"
H = dt.time


def at(day: int, hour: int, minute: int = 0) -> dt.datetime:
    """Campus local time on November `day` 2026 (UTC+1)."""
    return dt.datetime(2026, 11, day, hour, minute, tzinfo=dt.timezone(dt.timedelta(hours=1)))


@pytest.mark.parametrize(
    ("hour", "level", "e_min", "e_max"),
    [(3, 1, 5, 75), (7, 2, 10, 85), (9, 3, 15, 95), (12, 4, 20, 100), (23, 1, 5, 75)],
)
def test_the_level_follows_the_daily_schedule_in_campus_time(
    hour: int, level: int, e_min: float, e_max: float
) -> None:
    provider = StaticEnergyProvider(DEFAULT_PROFILE, ROME)

    got = provider.level_at(at(20, hour).astimezone(dt.UTC))

    assert (got.level, got.e_min_pct, got.e_max_pct) == (level, e_min, e_max)


def test_the_default_schedule_covers_the_day_in_two_hour_steps() -> None:
    assert schedule_problems(DEFAULT_SCHEDULE) == []
    for s in DEFAULT_SCHEDULE:
        assert s.start.minute == 0 and s.start.hour % 2 == 0


@pytest.mark.parametrize(
    ("schedule", "problem"),
    [
        ([Slot(H(0), H(12), 1)], "12:00-24:00: no level"),
        ([Slot(H(0), H(12), 1), Slot(H(11), H(0), 2)], "11:00-00:00: overlaps the previous slot"),
        ([Slot(H(0), H(10), 1), Slot(H(12), H(0), 2)], "10:00-12:00: no level"),
        ([Slot(H(10), H(8), 1)], "10:00-08:00: ends before it starts"),
    ],
)
def test_gaps_overlaps_and_reversed_slots_are_reported(
    schedule: list[Slot], problem: str
) -> None:
    assert problem in schedule_problems(schedule)


def test_the_next_change_is_the_next_slot_boundary_even_across_midnight() -> None:
    provider = StaticEnergyProvider(DEFAULT_PROFILE, ROME)

    assert provider.next_change(at(20, 11)) == at(20, 16)
    assert provider.next_change(at(20, 21)) == at(21, 0)
    assert provider.next_change(at(20, 0)) == at(20, 6)


def test_charging_time_is_split_by_the_level_in_force_at_each_moment() -> None:
    # 09:00-11:00 with the default profile: one hour at L3, one at L4.
    assert split_by_level(at(20, 9), at(20, 11), [], ROME) == {3: 3600.0, 4: 3600.0}

    # From 10:30 an admin made the whole day level 2.
    flat = EnergyProfile(DEFAULT_PROFILE.thresholds, (Slot(H(0), H(0), 2),))
    split = split_by_level(at(20, 9), at(20, 11), [(at(20, 10, 30), flat)], ROME)

    assert split == {3: 3600.0, 4: 1800.0, 2: 1800.0}


def test_a_whole_day_slot_is_valid() -> None:
    assert schedule_problems([Slot(H(0), H(0), 4)]) == []
