import datetime as dt
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from app.modules.fleet.schemas import RobotModel, RobotState


class EnergyThresholdOut(BaseModel):
    """Charging thresholds of one EMS convenience level L (Table I of the paper)."""

    level: int = Field(ge=1, le=4)
    e_min_pct: float = Field(ge=0, le=100, description="Charge when battery ≤ e_min")
    e_max_pct: float = Field(ge=0, le=100, description="Charge up to e_max")


class EnergySlotOut(BaseModel):
    """Which level applies when (local campus time). Fixed values; there is no real EMS."""

    start: dt.time
    end: dt.time
    level: int = Field(ge=1, le=4)


class EnergySettingsIn(BaseModel):
    thresholds: list[EnergyThresholdOut] = Field(min_length=4, max_length=4)
    schedule: list[EnergySlotOut] = Field(
        min_length=1, max_length=24, description="Must cover the whole day without overlaps"
    )


class EnergySettingsOut(EnergySettingsIn):
    updated_at: dt.datetime | None


class EquipmentOut(BaseModel):
    id: UUID
    name: str
    type: str = Field(description="charging_base | pv | battery | …")
    specs: dict[str, Any] = Field(description="Static technical characteristics")


class RobotBatteryOut(BaseModel):
    robot_id: UUID
    robot_name: str
    model: RobotModel
    state: RobotState
    battery_pct: float | None
    battery_capacity_wh: float
    charging: bool
    last_charge_ended_at: dt.datetime | None


class EnergyOverviewOut(BaseModel):
    provider: str = Field(description="Energy data source; `static` until a real EMS exists")
    current_level: int = Field(ge=1, le=4)
    current_threshold: EnergyThresholdOut
    settings: EnergySettingsOut
    equipment: list[EquipmentOut]
    robots: list[RobotBatteryOut]
