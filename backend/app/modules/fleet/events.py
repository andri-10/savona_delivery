import uuid
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class MissionPlanned:
    """A mission is stored and waits for dispatch (handled with retry=False)."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionLoaded:
    """Depot staff confirmed the load (B10): the mission may now be dispatched."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotHoldChanged:
    robot_id: uuid.UUID
    on_hold: bool

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotDestinationsChanged:
    """An admin pointed the robot at another return point and/or charger. Kept in the outbox as
    the audit trail (who, before, after); the admin stream shows the robot again."""

    robot_id: uuid.UUID
    admin_id: uuid.UUID
    return_destination_id: uuid.UUID | None
    charging_destination_id: uuid.UUID | None
    previous_return_destination_id: uuid.UUID | None
    previous_charging_destination_id: uuid.UUID | None

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionRejected:
    """`validate_mission()` refused the mission; nothing was sent to the robot."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID
    codes: list[str]
    parcel_ids: list[uuid.UUID] = field(default_factory=list)

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionDispatched:
    """The robot accepted `execute_mission` (2xx), or telemetry showed it running a mission
    whose dispatch had no answer. Parcels on board go OUT_FOR_DELIVERY."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID
    parcel_ids: list[uuid.UUID] = field(default_factory=list)

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionConfirmed:
    """Telemetry shows the robot running the mission (IN_PROGRESS)."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotArrivedAtStop:
    robot_id: uuid.UUID
    mission_id: uuid.UUID
    stop_seq: int  # 1-based, MissionStop.seq
    parcel_ids: list[uuid.UUID] = field(default_factory=list)

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotLeftStop:
    """`outcome` CONFIRMED (collected) or TIMED_OUT, by the B8 heuristic in telemetry.py."""

    robot_id: uuid.UUID
    mission_id: uuid.UUID
    stop_seq: int
    outcome: str
    parcel_ids: list[uuid.UUID] = field(default_factory=list)

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionFinished:
    """The robot is back at the return point. Parcels still on board failed (D18)."""

    robot_id: uuid.UUID
    mission_id: uuid.UUID
    parcel_ids: list[uuid.UUID] = field(default_factory=list)

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionAborted:
    """Stopped, failed on the robot, given up (offline/error) or never started (dispatch)."""

    robot_id: uuid.UUID
    mission_id: uuid.UUID
    reason: str  # AbortReason
    parcel_ids: list[uuid.UUID] = field(default_factory=list)
    # resolved_by_admin only: the staff confirmed the parcels are at the depot.
    parcels_at_depot: bool = False

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotStateChanged:
    robot_id: uuid.UUID
    from_state: str
    to_state: str
    at: datetime | None = None  # None in events stored before P5
    battery_pct: float | None = None

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotMoved:
    """Throttled position/battery update for the live map (no history: see RobotSample)."""

    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotOffline:
    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotError:
    """A health flag went false or the robot reports an error message (kept on the robot row,
    sanitized; not in the event)."""

    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class RobotRecovered:
    """Online and healthy without a break for TELEMETRY_ALERT_CLEAR_SECONDS (once per
    recovery): its robot_offline / robot_error alerts are resolved."""

    robot_id: uuid.UUID
    healthy_since: datetime

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class BatteryLow:
    robot_id: uuid.UUID
    battery_pct: float

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class ChargingCompleted:
    robot_id: uuid.UUID
    battery_pct: float

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionDispatchFailed:
    """`execute_mission` was refused or not delivered (`uncertain`: the robot may have it)."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID
    uncertain: bool
    parcel_ids: list[uuid.UUID] = field(default_factory=list)

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionStuck:
    """Watchdog: no progress on a sent mission since `since` (admin alert only)."""

    robot_id: uuid.UUID
    mission_id: uuid.UUID
    since: datetime

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class ParcelsBackAtDepot:
    """The robot is idle at its return point again: parcels held as FAILED after an aborted
    mission are physically back (D18) and can be planned again."""

    robot_id: uuid.UUID
    parcel_ids: list[uuid.UUID] = field(default_factory=list)

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"
