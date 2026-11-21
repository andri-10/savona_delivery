from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class PlanningRunStatus(StrEnum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    SKIPPED = "SKIPPED"  # nothing to do (no idle robot / no eligible parcel)
    REJECTED = "REJECTED"  # plan failed validation; nothing dispatched
    FAILED = "FAILED"  # planner error or timeout


class PlanningTrigger(StrEnum):
    ParcelsArrived = "ParcelsArrived"
    RobotArrivedAtStop = "RobotArrivedAtStop"
    MissionFinished = "MissionFinished"
    MissionAborted = "MissionAborted"
    BatteryLow = "BatteryLow"
    ChargingCompleted = "ChargingCompleted"
    TimeWindowUpdated = "TimeWindowUpdated"
    ParcelsBackAtDepot = "ParcelsBackAtDepot"  # held parcels came back with their robot
    ParcelReleased = "ParcelReleased"  # an admin released a parcel held at the retry limit
    RobotIdle = "RobotIdle"  # a robot became available (back online, error cleared, …)
    Scheduled = "Scheduled"  # periodic re-plan while parcels wait (time windows open)
    EnergySettingsChanged = "EnergySettingsChanged"  # an admin changed the EMS settings
    EnergyLevelChanged = "EnergyLevelChanged"  # L(t) moved to the next slot of the schedule
    Manual = "Manual"


class PlanningRunOut(BaseModel):
    id: UUID
    trigger_event: PlanningTrigger
    coalesced_triggers: int = Field(description="Triggers merged into this run (debounce)")
    status: PlanningRunStatus
    dry_run: bool = Field(description="Planned and validated only; nothing was created")
    planner: Literal["reference", "http"]
    started_at: datetime
    duration_ms: int | None
    missions_planned: int
    parcels_assigned: int
    charging_decisions: int
    error: str | None = Field(description="Sanitized summary; never URLs, hosts or tokens")


class PlanningRunDetailOut(PlanningRunOut):
    request: dict[str, Any] = Field(description="Planner request (contract, outline §6.3)")
    response: dict[str, Any] | None
    validation_errors: list[str]
    mission_ids: list[UUID]
    unassigned_parcel_ids: list[UUID]


class PlanningStatusOut(BaseModel):
    state: Literal["idle", "running"]
    planner_mode: Literal["reference", "http"]
    current_run_id: UUID | None
    pending_triggers: int = Field(description="Triggers waiting for the next run")
    last_run: PlanningRunOut | None
    last_update: datetime | None


class PlanningTriggerIn(BaseModel):
    reason: str | None = Field(None, max_length=200)
    dry_run: bool = Field(False, description="Plan and validate, store the run, dispatch nothing")


class PlanningTriggerOut(BaseModel):
    accepted_at: datetime
    coalesced: bool = Field(description="True if merged into an already queued run")


class WaitingTimeOut(BaseModel):
    overall_s: float | None
    open_s: float | None
    locked_s: float | None


class RobotKpiOut(BaseModel):
    robot_id: UUID
    robot_name: str
    travel_time_s: float
    utilization: float = Field(ge=0, le=1, description="Share of time delivering")
    missions: int


class LevelChargingOut(BaseModel):
    level: int = Field(ge=1, le=4)
    charging_time_s: float


class KpisOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: datetime = Field(alias="from")
    to: datetime
    parcels_total: int
    parcels_delivered: int
    parcels_failed: int = Field(description="Failed delivery attempts (not collected)")
    undelivered_pct: float
    completion_rate: float = Field(ge=0, le=1, description="Completed / dispatched missions")
    avg_waiting_time: WaitingTimeOut = Field(description="Depot arrival → robot at building")
    avg_delivery_delay_s: float | None = Field(description="Delivered after the time window")
    fleet_travel_time_s: float
    robots: list[RobotKpiOut]
    charging_per_level: list[LevelChargingOut]
    planner_avg_ms: float | None
    planning_runs: int
