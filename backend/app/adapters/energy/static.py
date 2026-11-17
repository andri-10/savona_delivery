"""EMS convenience level L(t) and its thresholds (paper, Table I), until the energy module (P5).

There is no real EMS: the level is fixed by ENERGY_LEVEL (default 4, the strictest e_min, which
matches the validation reserve). Thresholds are % of battery capacity (537 Wh in the paper)."""

from dataclasses import dataclass
from datetime import datetime

from app.core.config import Settings

# level → (e_min %, e_max %), Table I
TABLE_I: dict[int, tuple[float, float]] = {1: (5, 75), 2: (10, 85), 3: (15, 95), 4: (20, 100)}


@dataclass(frozen=True)
class EnergyLevel:
    level: int
    e_min_pct: float
    e_max_pct: float


def level_at(_t: datetime, settings: Settings) -> EnergyLevel:
    level = settings.energy_level
    e_min, e_max = TABLE_I[level]
    return EnergyLevel(level=level, e_min_pct=e_min, e_max_pct=e_max)
