"""The robot gateway: the only way the backend talks to a Tactile robot.

Side effects are limited to the manual's `execute_mission`, `stop_mission` and `say` (D12).
Nothing here publishes on rosbridge, and `loop_mission` is always false.
"""

import uuid
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, SecretStr, field_validator

MissionKind = Literal["delivery", "clear", "parking"]


class Destination(BaseModel):
    """A pose in the robot's map frame, same shape as the manual and the cloud items."""

    model_config = ConfigDict(allow_inf_nan=False)

    x: float
    y: float
    yaw: float
    name: str


# Fields a dispatch decision depends on: all must be present in the robot's answer.
SAFETY_FIELDS = (
    "x",
    "y",
    "battery_percentage",
    "current_destination_index",
    "current_mission_destinations",
    "wait_remaining_time",
    "loop_mission",
    "last_mission_aborted",
    "occupied",
    "paused",
    "localization_received",
    "odom_received",
    "localization_is_fine",
    "navigation_is_fine",
    "configuration_is_fine",
    "network_is_fine",
    "cameras_are_fine",
    "cloud_is_fine",
    "error_message",
)


class RobotStatus(BaseModel):
    """`GET /status` (docs/context/03-robots.md §4). Unknown extra fields are kept.

    Defaults let telemetry read a partial answer, but `validate_mission()` refuses to dispatch
    unless every field in `SAFETY_FIELDS` was actually sent. NaN/inf are refused outright (ROS
    uses NaN for "unknown" battery)."""

    model_config = ConfigDict(extra="allow", allow_inf_nan=False)

    x: float
    y: float
    yaw: float
    battery_percentage: float
    current_destination_index: int = 0
    current_mission_destinations: list[Destination] = []
    wait_remaining_time: float = 0
    loop_mission: bool = False
    occupied: bool = False
    paused: bool = False
    # TODO(B8): the value when idle is unknown ("" on the fake robot); any string is accepted.
    last_mission_type: str | None = None
    last_mission_aborted: bool = False
    localization_received: bool = True
    odom_received: bool = True
    localization_is_fine: bool = True
    navigation_is_fine: bool = True
    configuration_is_fine: bool = True
    network_is_fine: bool = True
    cameras_are_fine: bool = True
    cloud_is_fine: bool = True
    error_message: str = ""

    @field_validator("last_mission_type", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    @field_validator("error_message", mode="before")
    @classmethod
    def _none_is_empty(cls, value: object) -> object:
        return "" if value is None else value

    @property
    def missing_safety_fields(self) -> list[str]:
        return [f for f in SAFETY_FIELDS if f not in self.model_fields_set]

    @property
    def mission_in_progress(self) -> bool:
        """Any sign of a running mission, not only `occupied` (its meaning is unconfirmed, B8)."""
        unfinished = bool(self.current_mission_destinations) and (
            self.current_destination_index < len(self.current_mission_destinations) - 1
            and not self.last_mission_aborted
        )
        return (
            self.occupied
            or self.paused
            or self.loop_mission
            or self.wait_remaining_time > 0
            or unfinished
        )

    @property
    def healthy(self) -> bool:
        return (
            self.localization_received
            and self.odom_received
            and self.localization_is_fine
            and self.navigation_is_fine
            and self.configuration_is_fine
            and self.network_is_fine
            and self.cameras_are_fine
            and self.cloud_is_fine
            and not self.error_message.strip()
        )


@dataclass(frozen=True)
class RobotRef:
    """What an adapter needs to reach one robot. `base_url` and `cloud_token` are secrets: never
    logged, never returned by the API."""

    id: uuid.UUID
    name: str
    model: Literal["TR3", "TR4"]
    namespace: str | None
    base_url: str | None
    cloud_token: SecretStr | None
    charging_destination: Destination | None


class RobotError(Exception):
    """Base class. Messages are fixed texts: never URLs, IPs, tokens or response bodies."""


class RobotUnavailable(RobotError):
    """No usable answer. `maybe_sent` is True when the request may have reached the robot (read
    timeout, dropped connection, 5xx): for `execute_mission` the outcome is then *unknown*."""

    def __init__(self, message: str, *, maybe_sent: bool) -> None:
        super().__init__(message)
        self.maybe_sent = maybe_sent


class RobotRejected(RobotError):
    """The robot answered 4xx: the command was refused and not executed."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"robot refused the request ({status_code})")
        self.status_code = status_code


class MissionInvalid(RobotError):
    """Refused by the adapter before anything was sent (e.g. no destinations)."""


class NotSupported(RobotError):
    """Needs an answer to an open blocker (e.g. B1 access code field, B3 charging)."""

    def __init__(self, blocker: str, message: str) -> None:
        super().__init__(f"{message} (blocker {blocker})")
        self.blocker = blocker


class RobotGateway(Protocol):
    async def execute_mission(
        self,
        robot: RobotRef,
        destinations: list[Destination],
        mission_type: MissionKind,
        access_code: str | None = None,
    ) -> None:
        """Send one mission. Never retried: a failure raises and the caller decides."""
        ...

    async def go_charge(self, robot: RobotRef) -> None:
        """A `parking` mission to the robot's charging destination (B3). Only
        `fleet/dispatch.py` calls it, after `validate_mission()`; never retried."""
        ...

    async def stop_mission(self, robot: RobotRef) -> None: ...

    async def get_status(self, robot: RobotRef) -> RobotStatus: ...

    async def say(self, robot: RobotRef, message: str) -> None: ...

    async def list_destinations(self, robot: RobotRef) -> list[Destination]: ...
