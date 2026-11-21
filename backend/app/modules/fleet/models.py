import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin, str_enum
from app.modules.fleet.schemas import (
    AbortReason,
    DestinationKind,
    DestinationSyncStatus,
    MissionState,
    MissionType,
    RobotModel,
    RobotState,
    Shelf,
    StopOutcome,
)

# A robot runs at most one mission at a time: the dispatch claim relies on this index, so two
# dispatchers (or a redelivered event) can never both send a mission to one robot.
ACTIVE_MISSION_STATES = ("DISPATCHING", "DISPATCHED", "IN_PROGRESS")
# One *open* mission per robot, planned ones included: planning can never stack missions.
OPEN_MISSION_STATES = ("PLANNED", *ACTIVE_MISSION_STATES)


class RobotDestination(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Local mirror of the Tactile cloud destinations (read-only there). Seeded from the campus
    map file in dev; synced from the cloud in phase 5."""

    __tablename__ = "robot_destinations"

    name: Mapped[str] = mapped_column(String(100), unique=True)
    x: Mapped[float]  # meters, robot map frame
    y: Mapped[float]
    yaw: Mapped[float]  # radians
    kind: Mapped[DestinationKind] = mapped_column(str_enum(DestinationKind, "destination_kind"))
    synced_at: Mapped[datetime | None]
    stale: Mapped[bool] = mapped_column(default=False)


class DestinationSync(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One admin-triggered pull of the Tactile cloud destinations (read-only there)."""

    __tablename__ = "destination_syncs"

    status: Mapped[DestinationSyncStatus] = mapped_column(
        str_enum(DestinationSyncStatus, "destination_sync_status", 10)
    )
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime]
    created: Mapped[int] = mapped_column(default=0)
    updated: Mapped[int] = mapped_column(default=0)
    unchanged: Mapped[int] = mapped_column(default=0)
    stale: Mapped[int] = mapped_column(default=0)
    deleted: Mapped[int] = mapped_column(default=0)
    invalid: Mapped[int] = mapped_column(default=0)
    conflicts: Mapped[list[str]] = mapped_column(JSONB, default=list)
    sources_ok: Mapped[int] = mapped_column(default=0)
    sources_failed: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(String(200))
    triggered_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )


class Robot(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One Tactile robot. `base_url` (B7) is admin-only: never logged or returned by the API.
    Cloud tokens stay in the environment (`TACTILE_TOKEN_<NAME>`)."""

    __tablename__ = "robots"
    __table_args__ = (
        CheckConstraint("open_shelves >= 0 AND locked_compartments >= 0", name="capacity"),
    )

    name: Mapped[str] = mapped_column(String(50), unique=True)
    model: Mapped[RobotModel] = mapped_column(str_enum(RobotModel, "robot_model", 5))
    namespace: Mapped[str | None] = mapped_column(String(50))
    base_url: Mapped[str | None] = mapped_column(String(200))
    open_shelves: Mapped[int]
    locked_compartments: Mapped[int]
    max_speed_mps: Mapped[float]
    battery_capacity_wh: Mapped[float]
    return_destination_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("robot_destinations.id", ondelete="SET NULL")
    )
    charging_destination_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("robot_destinations.id", ondelete="SET NULL")
    )
    # Last known telemetry (updated by the telemetry worker).
    state: Mapped[RobotState] = mapped_column(
        str_enum(RobotState, "robot_state"), default=RobotState.OFFLINE
    )
    battery_pct: Mapped[float | None]
    x: Mapped[float | None]
    y: Mapped[float | None]
    yaw: Mapped[float | None]
    speed_mps: Mapped[float | None]
    wait_remaining_s: Mapped[float | None]
    charging: Mapped[bool] = mapped_column(default=False)
    health: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    last_seen_at: Mapped[datetime | None]
    # Telemetry bookkeeping, persisted so a worker restart does not repeat or miss events.
    state_since: Mapped[datetime | None]
    destination_index: Mapped[int | None]  # robot's index in the last reading
    battery_low_reported: Mapped[bool] = mapped_column(default=False, server_default="false")
    # Out of service for planning until an admin releases it: set by an admin, or automatically
    # after a mission that may have reached the robot ended badly (stop, error, lost dispatch).
    on_hold: Mapped[bool] = mapped_column(default=False, server_default="false")
    hold_reason: Mapped[str | None] = mapped_column(String(40))
    last_healthy_at: Mapped[datetime | None]  # give-up clock for OFFLINE/ERROR missions
    # Neither OFFLINE nor ERROR since (None while it is): clears its alerts once long enough.
    healthy_since: Mapped[datetime | None]
    recovery_reported: Mapped[bool] = mapped_column(default=False, server_default="false")


class RobotSample(Base):
    """Downsampled telemetry history (about one row per 10 s per robot)."""

    __tablename__ = "robot_samples"
    __table_args__ = (Index("ix_robot_samples_robot_ts", "robot_id", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    robot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("robots.id", ondelete="CASCADE"))
    ts: Mapped[datetime]
    x: Mapped[float | None]
    y: Mapped[float | None]
    yaw: Mapped[float | None]
    battery_pct: Mapped[float | None]
    speed_mps: Mapped[float | None]
    state: Mapped[RobotState] = mapped_column(str_enum(RobotState, "robot_state"))
    destination_index: Mapped[int | None]


class Mission(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "missions"
    __table_args__ = (
        Index(
            "uq_missions_one_open_per_robot",
            "robot_id",
            unique=True,
            postgresql_where=text(
                "state IN (" + ", ".join(f"'{s}'" for s in OPEN_MISSION_STATES) + ")"
            ),
        ),
        Index("ix_missions_state", "state"),
    )

    robot_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("robots.id", ondelete="RESTRICT"), index=True
    )
    planning_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("planning_runs.id", ondelete="SET NULL"), index=True
    )
    type: Mapped[MissionType] = mapped_column(str_enum(MissionType, "mission_type"))
    state: Mapped[MissionState] = mapped_column(
        str_enum(MissionState, "mission_state"), default=MissionState.PLANNED
    )
    aborted_reason: Mapped[AbortReason | None] = mapped_column(
        str_enum(AbortReason, "abort_reason", 30)
    )
    validation_errors: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    dispatch_claimed_at: Mapped[datetime | None]
    # No answer from the robot to execute_mission: it may be driving. Never resent.
    dispatch_uncertain: Mapped[bool] = mapped_column(default=False)
    stop_requested_at: Mapped[datetime | None]  # an admin's stop_mission was acknowledged
    loaded_at: Mapped[datetime | None]  # depot staff confirmed the shelves are loaded (B10)
    stuck_alerted_at: Mapped[datetime | None]  # watchdog: alerted for no progress (P6)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class MissionStop(UUIDPrimaryKeyMixin, Base):
    """Ordered destinations of a mission (1-based `seq`); the return point is the last stop."""

    __tablename__ = "mission_stops"
    __table_args__ = (UniqueConstraint("mission_id", "seq"),)

    mission_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("missions.id", ondelete="CASCADE"))
    seq: Mapped[int]
    destination_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("robot_destinations.id", ondelete="RESTRICT")
    )
    is_return: Mapped[bool] = mapped_column(default=False)
    shelf: Mapped[Shelf | None] = mapped_column(str_enum(Shelf, "shelf", 10))
    arrived_at: Mapped[datetime | None]
    left_at: Mapped[datetime | None]
    outcome: Mapped[StopOutcome | None] = mapped_column(str_enum(StopOutcome, "stop_outcome"))


class AccessCode(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """TR4 door code of one locked stop (D13). Only the owner of the parcel sees it, through
    GET /customer/parcels/{id}/access-code, between departure and the end of the stop. The
    plaintext is never stored, logged or put in an event: `code_encrypted` (Fernet) is what the
    robot and the owner get, and it is wiped when the stop ends; `code_hash` (keyed) remains for
    audit."""

    __tablename__ = "access_codes"

    stop_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mission_stops.id", ondelete="CASCADE"), unique=True
    )
    code_hash: Mapped[str] = mapped_column(String(64))
    code_encrypted: Mapped[str | None] = mapped_column(String(200))
    expires_at: Mapped[datetime | None]  # set when the stop or its mission ends


class MissionStopParcel(Base):
    __tablename__ = "mission_stop_parcels"

    stop_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mission_stops.id", ondelete="CASCADE"), primary_key=True
    )
    parcel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("parcels.id", ondelete="RESTRICT"), primary_key=True, index=True
    )
