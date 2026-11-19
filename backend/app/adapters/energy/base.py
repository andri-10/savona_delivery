"""EnergyProvider: the EMS convenience level L(t) and its charging thresholds (paper, Table I).

The paper's EMS gives a level on a four-level scale per two-hour interval; each level has a
minimum energy e_min (charge at or below it) and a target e_max (charge up to it). There is no
real EMS on the campus: `static.py` answers from the admin's fixed settings. A real EMS adapter
would implement the same protocol.
"""

import datetime as dt
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class EnergyLevel:
    level: int
    e_min_pct: float
    e_max_pct: float


@dataclass(frozen=True)
class Threshold:
    level: int
    e_min_pct: float
    e_max_pct: float


@dataclass(frozen=True)
class Slot:
    """Local campus time; `end` 00:00 means midnight at the end of the day."""

    start: dt.time
    end: dt.time
    level: int


@dataclass(frozen=True)
class EnergyProfile:
    thresholds: tuple[Threshold, ...]
    schedule: tuple[Slot, ...]


class EnergyProvider(Protocol):
    name: str

    def level_at(self, t: dt.datetime) -> EnergyLevel: ...
