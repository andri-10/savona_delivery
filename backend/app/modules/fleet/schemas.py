from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RobotModel(StrEnum):
    TR3 = "TR3"
    TR4 = "TR4"


class RobotState(StrEnum):
    OFFLINE = "OFFLINE"
    IDLE = "IDLE"
    DELIVERING = "DELIVERING"
    RETURNING = "RETURNING"
    GOING_TO_CHARGE = "GOING_TO_CHARGE"
    CHARGING = "CHARGING"
    ERROR = "ERROR"


class MissionState(StrEnum):
    PLANNED = "PLANNED"
    # Claimed for dispatch in its own committed step before `execute_mission` is called. A
    # mission left here (crash, or no answer from the robot) is never sent again
    # automatically: telemetry or an admin resolves it.
    DISPATCHING = "DISPATCHING"
    DISPATCHED = "DISPATCHED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    ABORTED = "ABORTED"


class MissionType(StrEnum):
    delivery = "delivery"
    parking = "parking"


class Shelf(StrEnum):
    top = "top"
    middle = "middle"
    bottom = "bottom"
    locked = "locked"


class StopOutcome(StrEnum):
    """How the robot left a stop. Told apart heuristically until blocker B8 is resolved."""

    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    TIMED_OUT = "TIMED_OUT"


class AbortReason(StrEnum):
    """Fixed reasons only: free text could carry robot URLs/IPs from exception messages."""

    stopped_by_admin = "stopped_by_admin"
    stopped_on_robot = "stopped_on_robot"
    dispatch_failed = "dispatch_failed"
    validation_failed = "validation_failed"  # refused by validate_mission(); never sent
    robot_error = "robot_error"
    robot_offline = "robot_offline"
    resolved_by_admin = "resolved_by_admin"  # no answer from the robot: closed in our records
    unknown = "unknown"


class DestinationKind(StrEnum):
    delivery = "delivery"
    parking = "parking"
    charging = "charging"


class RobotHealthOut(BaseModel):
    """Flags from the robot's `GET /status`; any false or a non-empty message means ERROR."""

    localization_ok: bool
    navigation_ok: bool
    configuration_ok: bool
    network_ok: bool
    cameras_ok: bool
    cloud_ok: bool
    error_message: str


class PointOut(BaseModel):
    name: str
    x: float = Field(description="Meters, robot map frame")
    y: float
    yaw: float = Field(description="Radians")


class RobotOut(BaseModel):
    id: UUID
    name: str
    model: RobotModel
    state: RobotState
    battery_pct: float | None
    speed_mps: float | None = Field(description="Current speed (rosbridge odom, else estimated)")
    x: float | None
    y: float | None
    yaw: float | None
    open_shelves: int
    locked_compartments: int
    current_mission_id: UUID | None
    last_seen_at: datetime | None
    on_hold: bool = Field(
        description="Not offered to planning until an admin releases it (set after a stop, an "
        "error or a lost dispatch, or by an admin)"
    )
    hold_reason: str | None


class MissionOut(BaseModel):
    id: UUID
    robot_id: UUID
    robot_name: str
    planning_run_id: UUID | None
    type: MissionType
    state: MissionState
    stop_count: int = Field(description="Delivery stops, without the return point")
    parcel_count: int
    created_at: datetime
    loaded_at: datetime | None = Field(
        description="Depot staff confirmed the load; with real robots a PLANNED mission waits "
        "for this before it is sent (B10)"
    )
    started_at: datetime | None
    finished_at: datetime | None


class RobotDetailOut(RobotOut):
    health: RobotHealthOut | None
    max_speed_mps: float
    battery_capacity_wh: float
    charging: bool
    wait_remaining_s: float | None = Field(description="Countdown while waiting at a stop")
    current_mission: MissionOut | None
    route: list[PointOut] = Field(description="Destinations of the current mission, in order")
    return_destination_name: str | None = Field(description="Where missions end (depot)")
    charging_destination_name: str | None = Field(description="Target of the Charge action")


class RobotSampleOut(BaseModel):
    ts: datetime
    x: float | None
    y: float | None
    yaw: float | None
    battery_pct: float | None
    speed_mps: float | None
    state: RobotState


class TelemetryOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    robot_id: UUID
    from_: datetime = Field(alias="from")
    to: datetime
    samples: list[RobotSampleOut] = Field(description="Downsampled (about one per 10 s)")


class SayIn(BaseModel):
    message: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")


class RobotHoldIn(BaseModel):
    reason: str | None = Field(None, max_length=40, pattern=r"^[^\x00-\x1f\x7f]*$")


class RobotActionOut(BaseModel):
    robot_id: UUID
    action: Literal["charge", "home", "say", "hold", "release"]
    accepted_at: datetime


class RobotStopOut(BaseModel):
    robot_id: UUID
    acknowledged_at: datetime = Field(description="When the robot answered `stop_mission`")
    had_active_mission: bool = Field(description="Whether our records showed a mission")


class MissionResolveIn(BaseModel):
    parcels_at_depot: bool = Field(
        description="true: the staff have the mission's parcels at the depot (the robot never "
        "left, or was unloaded) → they are planned again; false: they are with the robot → "
        "FAILED until it is back at its depot or `parcels-back` is called"
    )


class ParcelsBackOut(BaseModel):
    mission_id: UUID
    parcel_ids: list[UUID] = Field(description="Parcels moved FAILED → AT_DEPOT")


class MissionStopOut(BaseModel):
    seq: int = Field(description="1-based; the return point is last")
    destination_id: UUID
    destination_name: str
    building_name: str | None
    is_return: bool
    shelf: Shelf | None = Field(description="Null for the return point and parking missions")
    parcel_ids: list[UUID]
    arrived_at: datetime | None
    left_at: datetime | None
    outcome: StopOutcome | None = Field(
        description="Null for the return point and for a parking mission's destination"
    )


class MissionDetailOut(MissionOut):
    stops: list[MissionStopOut]
    aborted_reason: AbortReason | None


class DestinationOut(BaseModel):
    id: UUID
    name: str
    x: float
    y: float
    yaw: float
    kind: DestinationKind
    building_id: UUID | None
    building_name: str | None
    synced_at: datetime | None = Field(description="Last pull from the Tactile cloud")
    stale: bool = Field(
        description="No longer on the Tactile cloud map: kept because something uses it; "
        "planning and dispatch refuse it"
    )


class DestinationSyncStatus(StrEnum):
    succeeded = "succeeded"
    partial = "partial"  # some robots' listings failed: nothing was marked missing or deleted
    failed = "failed"


class DestinationSyncOut(BaseModel):
    """A pull only: nothing is ever written to the Tactile cloud (`GET /items/Destination` with
    each robot's token; fake robots serve the same listing). `kind` and the building mapping are
    local. A destination that vanished upstream is deleted only when nothing refers to it; one
    still used by a building, a robot (return/charging point) or any mission is kept and marked
    `stale` (missing), so planning and dispatch refuse it."""

    id: UUID
    status: DestinationSyncStatus
    started_at: datetime
    synced_at: datetime = Field(description="When the sync finished")
    created: int
    updated: int = Field(description="Existing destinations whose pose changed or came back")
    unchanged: int
    stale: int = Field(description="Missing upstream but still in use: kept, marked stale")
    deleted: int = Field(description="Missing upstream and used nowhere: removed")
    invalid: int = Field(description="Cloud items skipped (name empty or over 100 characters)")
    conflicts: list[str] = Field(
        description="Names two robots' listings disagree on (pose): left as they were"
    )
    sources_ok: int = Field(description="Robots whose listing was read")
    sources_failed: int
    error: str | None = Field(description="Why the sync failed (fixed text)")


class MapConfigOut(BaseModel):
    """Calibration for Leaflet CRS.Simple: robot meters → image pixels."""

    image_url: str | None = Field(
        description="Same-origin backend path; never a robot or Tactile cloud URL"
    )
    width_px: int
    height_px: int
    scale_px_per_m: float
    origin_px: tuple[float, float] = Field(description="Pixel of the map-frame origin (0, 0)")
    rotation_deg: float


class RobotUpdateIn(BaseModel):
    """Where the robot goes home and where it charges: nothing else that changes how it drives.
    Each field is optional; `charging_destination_id: null` removes the charger."""

    model_config = ConfigDict(extra="forbid")

    return_destination_id: UUID | None = Field(
        None, description="Its depot / return point: the last destination of every mission"
    )
    charging_destination_id: UUID | None = Field(
        None, description="Its charging base (parking missions to charge, B3); null = none"
    )

    @model_validator(mode="after")
    def _return_point_cannot_be_removed(self) -> "RobotUpdateIn":
        if "return_destination_id" in self.model_fields_set and self.return_destination_id is None:
            raise ValueError("return_destination_id cannot be null: every robot needs one")
        if not self.model_fields_set:
            raise ValueError("nothing to change")
        return self
