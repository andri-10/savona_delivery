"""Planner contract, version 0.1 (our proposal to the planner's author, blocker B2).

One place for the shapes both planners use: the reference planner (`reference.py`) and, from
P5, the HTTP client for the PhD student's service. Exported as JSON Schema to
`docs/planner-contract.schema.json` (`python -m app.adapters.planner.export_schema`).

Units: distances in meters (robot map frame), energy in Wh, battery and thresholds in %, speed
in m/s, consumption in Wh/min, power in W, times as UTC ISO-8601. Requests are strict
(`extra="forbid"`); responses ignore unknown fields so the planner can add diagnostics.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CONTRACT_VERSION: Literal["0.1"] = "0.1"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Out(BaseModel):
    model_config = ConfigDict(extra="ignore")


class EnergyIn(_In):
    """EMS convenience level L(t) at planning time and its thresholds (paper, Table I)."""

    level: int = Field(ge=1, le=4)
    e_min_pct: float = Field(ge=0, le=100, description="Charge robots at or below this")
    e_max_pct: float = Field(ge=0, le=100, description="Charge up to this")


class LimitsIn(_In):
    """Rules the backend enforces on every mission before it reaches a robot
    (planning/validation.py). A plan that breaks them is rejected, not fixed."""

    parcels_per_shelf: int = Field(ge=1)
    route_factor: float = Field(ge=1, description="Real path length / straight line")
    stop_wait_s: float = Field(ge=0, description="Worst-case wait at each stop")
    battery_reserve_pct: float = Field(
        ge=0, le=100, description="Battery that must remain after a route"
    )


class DepotIn(_In):
    destination: str = Field(description="Robot destination name of the depot (return point)")
    x: float
    y: float


class RobotIn(_In):
    id: str
    name: str
    model: Literal["TR3", "TR4"]
    state: Literal["idle", "delivering", "charging"]
    battery_pct: float = Field(ge=0, le=100)
    battery_capacity_wh: float = Field(gt=0)
    open_shelves: int = Field(ge=0, le=3, description="Usable open shelves (0 when not used)")
    locked_compartments: int = Field(ge=0, le=1)
    max_shelf_kg: float = Field(gt=0)
    speed_mps: float = Field(gt=0)
    consumption_moving_wh_min: float = Field(ge=0)
    consumption_waiting_wh_min: float = Field(ge=0)
    charging_power_w: float = Field(gt=0)
    return_destination: str = Field(description="Where its missions end (the depot)")
    x: float
    y: float


class TimeWindowIn(_In):
    start: datetime
    end: datetime


class ParcelIn(_In):
    id: str
    customer_id: str
    building: str = Field(description="BuildingIn.id of the customer's building")
    requires_locked: bool
    weight_kg: float = Field(ge=0)
    arrived_at: datetime
    time_windows: list[TimeWindowIn] = Field(
        default_factory=list,
        description="The customer's windows on the planning day; empty = available all day",
    )


class BuildingIn(_In):
    id: str
    name: str
    destination: str = Field(description="Robot destination name serving the building")
    x: float
    y: float
    allowed_models: list[Literal["TR3", "TR4"]]


class PlanRequest(_In):
    contract_version: Literal["0.1"] = CONTRACT_VERSION
    planning_time: datetime
    triggers: list[str]
    energy: EnergyIn
    limits: LimitsIn
    depot: DepotIn
    robots: list[RobotIn]
    parcels: list[ParcelIn]
    buildings: list[BuildingIn]
    distances_m: dict[str, dict[str, float]] | None = Field(
        None, description="Optional matrix by BuildingIn.id / depot destination; else Euclidean"
    )


class StopOut(_Out):
    building: str = Field(description="BuildingIn.id; the depot destination for the return stop")
    shelf: Literal["top", "middle", "bottom", "locked"] | None = None
    parcel_ids: list[str] = Field(default_factory=list)
    is_return: bool = False


class MissionOut(_Out):
    robot_id: str
    stops: list[StopOut] = Field(description="In order; the return stop is last")
    est_duration_s: float | None = None
    est_energy_wh: float | None = None


class ChargingOut(_Out):
    robot_id: str
    action: Literal["start", "none"]
    target_pct: float | None = None


class PlanResponse(_Out):
    contract_version: str
    missions: list[MissionOut] = Field(default_factory=list)
    charging: list[ChargingOut] = Field(default_factory=list)
    unassigned_parcel_ids: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)
