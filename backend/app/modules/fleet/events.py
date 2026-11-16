import uuid
from dataclasses import dataclass


@dataclass(frozen=True)
class MissionPlanned:
    """A mission is stored and waits for dispatch (handled with retry=False)."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionRejected:
    """`validate_mission()` refused the mission; nothing was sent to the robot."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID
    codes: list[str]

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionDispatched:
    """The robot accepted `execute_mission` (2xx)."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"


@dataclass(frozen=True)
class MissionDispatchFailed:
    """`execute_mission` was refused or not delivered (`uncertain`: the robot may have it)."""

    mission_id: uuid.UUID
    robot_id: uuid.UUID
    uncertain: bool

    def aggregate_key(self) -> str:
        return f"robot:{self.robot_id}"
