"""Static EnergyProvider: L(t) from fixed settings (no real EMS exists on the campus).

Thresholds are Table I of the paper as % of the battery (537 Wh there). The paper gives no fixed
daily profile (each simulated day had a random one); DEFAULT_SCHEDULE is an assumption shaped
like rooftop photovoltaics (best around midday, worst at night) in the paper's two-hour slots.
Admins replace both with PUT /admin/energy/settings.
"""

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable, Sequence
from zoneinfo import ZoneInfo

from app.adapters.energy.base import EnergyLevel, EnergyProfile, Slot, Threshold

# level → (e_min %, e_max %), Table I: 27/402, 54/456, 81/510, 107/537 Wh of 537 Wh
TABLE_I: dict[int, tuple[float, float]] = {1: (5, 75), 2: (10, 85), 3: (15, 95), 4: (20, 100)}

_H = dt.time
DEFAULT_SCHEDULE: tuple[Slot, ...] = (
    Slot(_H(0), _H(6), 1),
    Slot(_H(6), _H(8), 2),
    Slot(_H(8), _H(10), 3),
    Slot(_H(10), _H(16), 4),
    Slot(_H(16), _H(18), 3),
    Slot(_H(18), _H(20), 2),
    Slot(_H(20), _H(0), 1),
)

DEFAULT_PROFILE = EnergyProfile(
    thresholds=tuple(Threshold(level, *TABLE_I[level]) for level in sorted(TABLE_I)),
    schedule=DEFAULT_SCHEDULE,
)

DAY_S = 24 * 3600


def _seconds(t: dt.time) -> int:
    return t.hour * 3600 + t.minute * 60 + t.second


def _end_seconds(slot: Slot) -> int:
    return DAY_S if slot.end == dt.time(0) else _seconds(slot.end)


def schedule_problems(schedule: Sequence[Slot]) -> list[str]:
    """Empty when the slots cover the whole day exactly once (in any order)."""
    ordered = sorted(schedule, key=lambda s: _seconds(s.start))
    problems = []
    cursor = 0
    for s in ordered:
        start, end = _seconds(s.start), _end_seconds(s)
        if end <= start:
            problems.append(f"{s.start:%H:%M}-{s.end:%H:%M}: ends before it starts")
            continue
        if start < cursor:
            problems.append(f"{s.start:%H:%M}-{s.end:%H:%M}: overlaps the previous slot")
        elif start > cursor:
            problems.append(f"{_fmt(cursor)}-{s.start:%H:%M}: no level")
        cursor = max(cursor, end)
    if cursor < DAY_S:
        problems.append(f"{_fmt(cursor)}-24:00: no level")
    return problems


def _fmt(seconds: int) -> str:
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}"


def level_number_at(schedule: Sequence[Slot], local: dt.time) -> int:
    s = _seconds(local)
    for slot in schedule:
        if _seconds(slot.start) <= s < _end_seconds(slot):
            return slot.level
    raise ValueError("the energy schedule does not cover the whole day")


class StaticEnergyProvider:
    name = "static"

    def __init__(self, profile: EnergyProfile, timezone: str) -> None:
        self.profile = profile
        self.tz = ZoneInfo(timezone)
        self._thresholds = {t.level: t for t in profile.thresholds}

    def level_at(self, t: dt.datetime) -> EnergyLevel:
        level = level_number_at(self.profile.schedule, t.astimezone(self.tz).time())
        th = self._thresholds[level]
        return EnergyLevel(level=level, e_min_pct=th.e_min_pct, e_max_pct=th.e_max_pct)

    def next_change(self, t: dt.datetime) -> dt.datetime:
        """When the level may change next: the first slot boundary after `t`."""
        today = t.astimezone(self.tz).date()
        starts = sorted({s.start for s in self.profile.schedule})
        return min(
            candidate
            for day in (today, today + dt.timedelta(days=1))
            for start in starts
            if (candidate := dt.datetime.combine(day, start, self.tz)) > t
        )


def split_by_level(
    start: dt.datetime,
    end: dt.datetime,
    versions: Iterable[tuple[dt.datetime, EnergyProfile]],
    timezone: str,
) -> dict[int, float]:
    """Seconds of [start, end) spent at each level, using for every moment the profile in force
    then (`versions`: (valid from, profile), any order; before the first one the default)."""
    ordered = sorted(versions, key=lambda v: v[0])
    out: dict[int, float] = defaultdict(float)
    t = start
    while t < end:
        profile = DEFAULT_PROFILE
        next_version = end
        for valid_from, p in ordered:
            if valid_from <= t:
                profile = p
            else:
                next_version = min(next_version, valid_from)
                break
        provider = StaticEnergyProvider(profile, timezone)
        until = min(end, next_version, provider.next_change(t))
        out[provider.level_at(t).level] += (until - t).total_seconds()
        t = until
    return dict(out)
