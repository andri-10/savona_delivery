"""The simulated robot. Pure state + `step(dt)`, so tests drive time explicitly.

Semantics follow docs/context/03-robots.md §4 (our reading of the manual, to be checked on the
real robot, blocker B8):
- `current_destination_index` points at the destination the robot drives to or waits at;
- `wait_remaining_time > 0` while waiting at a stop; it continues on a tap or at 0;
- `occupied` is true while a mission runs; the last destination is the return point;
- `stop_mission` aborts: `last_mission_aborted = true`, the robot stays where it is.
"""

import hmac
import math
import random
from dataclasses import dataclass, field
from typing import Any, Literal

from app.config import Destination, Settings

MissionType = Literal["delivery", "clear", "parking"]
MAX_DELIVERY_DESTINATIONS = 4  # 3 stops (top, middle, bottom shelf) + the return point


class MissionRefused(Exception):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class StopLog:
    """Debug record of how the robot left each stop (what B8 is about)."""

    index: int
    name: str
    outcome: Literal["tapped", "timed_out"]
    wait_left_s: float


@dataclass
class FakeRobot:
    settings: Settings
    known_destinations: list[Destination]
    x: float = 0.0
    y: float = 0.0
    yaw: float = 0.0
    battery_wh: float = 0.0
    destinations: list[Destination] = field(default_factory=list)
    index: int = 0
    wait_remaining: float = 0.0
    occupied: bool = False
    last_mission_type: str = ""  # empty before the first mission (what B8 notes for idle)
    last_mission_aborted: bool = False
    navigation_is_fine: bool = True
    error_message: str = ""
    charging: bool = False
    access_code: str | None = None
    door_opened: bool = False
    forced_occupied: bool = False
    stop_log: list[StopLog] = field(default_factory=list)
    missions_received: int = 0
    auto_tap_probability: float = 0.0  # from settings; /debug/auto_tap changes it
    # Simulated customers take exactly this long to come and tap (None: any time in the wait).
    auto_tap_after_s: float | None = None
    # Destinations where the next simulated customer does not come (one-shot each): a stop
    # that times out on purpose, whatever the auto-tap probability.
    no_show: set[str] = field(default_factory=set)
    wrong_codes: int = 0  # keypad entries that did not match the mission's access code
    # Customer taps that made the robot leave a stop (rosbridge `input_at_waypoint/input`).
    # Never reset: the rosbridge simulation publishes the increase.
    taps_total: int = 0
    time_scale: float = 1.0  # background clock; 0 = frozen (tests then use /debug/step)
    _mission_type: MissionType | None = None
    _tap_requested: bool = False
    _auto_tap_at: float | None = None  # wait_remaining value at which the "customer" taps
    _rng: random.Random = field(default_factory=random.Random)

    @classmethod
    def create(cls, settings: Settings, known: list[Destination]) -> "FakeRobot":
        robot = cls(settings=settings, known_destinations=known)
        robot.reset()
        return robot

    def reset(self) -> None:
        s = self.settings
        self.x, self.y, self.yaw = s.start_x, s.start_y, s.start_yaw
        self.battery_wh = s.battery_wh * max(0.0, min(100.0, s.battery_pct)) / 100
        self.destinations, self.index, self.wait_remaining = [], 0, 0.0
        self.occupied = self.forced_occupied = self.charging = self.door_opened = False
        self.last_mission_type, self.last_mission_aborted = "", False
        self.navigation_is_fine, self.error_message = True, ""
        self.access_code, self._mission_type = None, None
        self._tap_requested, self._auto_tap_at = False, None
        self.stop_log, self.missions_received = [], 0
        self.no_show, self.wrong_codes = set(), 0
        self.auto_tap_after_s = None
        self.auto_tap_probability, self.time_scale = s.auto_tap_probability, s.time_scale
        self._rng = random.Random(s.seed)  # noqa: S311  # simulation, not security
        self._charge_if_docked()

    # ---------- the manual's API ----------

    @property
    def battery_percentage(self) -> float:
        return round(100 * self.battery_wh / self.settings.battery_wh, 2)

    @property
    def busy(self) -> bool:
        return self.occupied or self.forced_occupied

    @property
    def moving(self) -> bool:
        return (
            self.occupied
            and bool(self.destinations)
            and self.wait_remaining <= 0
            and self.navigation_is_fine
            and self.battery_wh > 0
            and not self.charging
        )

    @property
    def docked(self) -> bool:
        charger = next(
            (d for d in self.known_destinations if d.name == self.settings.charging_destination),
            None,
        )
        return (
            charger is not None
            and math.isclose(self.x, charger.x, abs_tol=0.01)
            and math.isclose(self.y, charger.y, abs_tol=0.01)
        )

    def status(self) -> dict[str, Any]:
        """Exactly the keys, order and types of the manual's `GET /status` example."""
        healthy = self.navigation_is_fine
        return {
            "current_mission_destinations": [d.model_dump() for d in self.destinations],
            "x": round(self.x, 4),
            "y": round(self.y, 4),
            "yaw": round(self.yaw, 4),
            "battery_percentage": self.battery_percentage,
            "current_destination_index": self.index,
            # The manual's idle example has the integer 0; a running countdown is a float.
            "wait_remaining_time": round(self.wait_remaining, 2) if self.wait_remaining else 0,
            "loop_mission": False,
            "last_mission_type": self.last_mission_type,
            "last_mission_aborted": self.last_mission_aborted,
            "occupied": self.busy,
            "paused": False,
            "localization_received": True,
            "odom_received": True,
            "localization_is_fine": True,
            "navigation_is_fine": healthy,
            "configuration_is_fine": True,
            "network_is_fine": True,
            "cameras_are_fine": True,
            "cloud_is_fine": True,
            "error_message": self.error_message,
        }

    def execute_mission(
        self,
        destinations: list[Destination],
        mission_type: MissionType,
        loop_mission: bool,
        access_code: str | None,
    ) -> None:
        if loop_mission:
            raise MissionRefused(400, "loop_mission must be false (never sent by the backend)")
        if not destinations:
            raise MissionRefused(400, "destinations must not be empty")
        if mission_type == "delivery" and len(destinations) > MAX_DELIVERY_DESTINATIONS:
            raise MissionRefused(400, "delivery: at most 3 stops + the return point")
        if access_code is not None:
            if self.settings.robot_model != "TR4":
                raise MissionRefused(400, "access_code: only a TR4 has a locked compartment")
            if mission_type != "delivery" or len(destinations) != 2:
                raise MissionRefused(400, "access_code: one locked delivery stop + return point")
        self._check_known(destinations)
        if self.busy:
            raise MissionRefused(409, "a mission is running")
        if not self.navigation_is_fine:
            raise MissionRefused(409, "robot in error")
        self.missions_received += 1
        self.destinations = list(destinations)
        self.index, self.wait_remaining = 0, 0.0
        self.occupied, self.charging, self.door_opened = True, False, False
        self.last_mission_type, self.last_mission_aborted = mission_type, False
        self.access_code = access_code
        self._mission_type = mission_type
        self._tap_requested, self._auto_tap_at = False, None

    def stop_mission(self) -> None:
        if self.occupied:
            self.last_mission_aborted = True
        self.occupied, self.wait_remaining = False, 0.0
        self._mission_type, self._tap_requested, self._auto_tap_at = None, False, None

    # ---------- debug ----------

    def tap(self, code: str | None = None) -> bool:
        """The customer taps "go" on the screen. Only meaningful while waiting at a stop.
        `code`: what the customer typed on a TR4 keypad; a missing or wrong one leaves the door
        shut. (Simulated auto-tap customers know the code.)"""
        if self.wait_remaining <= 0:
            return False
        if self.access_code is not None and not hmac.compare_digest(
            (code or "").encode(), self.access_code.encode()
        ):
            self.wrong_codes += 1
            return False
        self._tap_requested = True
        return True

    def fail(self, message: str) -> None:
        self.navigation_is_fine, self.error_message = False, message

    def recover(self) -> None:
        self.navigation_is_fine, self.error_message = True, ""

    def set_battery(self, pct: float) -> None:
        self.battery_wh = self.settings.battery_wh * max(0.0, min(100.0, pct)) / 100

    def debug_state(self) -> dict[str, Any]:
        return {
            "robot_id": self.settings.robot_id,
            "model": self.settings.robot_model,
            "status": self.status(),
            "charging": self.charging,
            "access_code_set": self.access_code is not None,  # never the code itself
            "door_opened": self.door_opened,
            "wrong_codes": self.wrong_codes,
            "no_show": sorted(self.no_show),
            "forced_occupied": self.forced_occupied,
            "missions_received": self.missions_received,
            "stop_log": [vars(s) for s in self.stop_log],
        }

    # ---------- simulation ----------

    def step(self, dt: float) -> None:
        """Advance simulated time by `dt` seconds."""
        if dt <= 0:
            return
        if self.charging:
            self._charge(dt)
            return
        if not self.occupied or not self.navigation_is_fine or self.battery_wh <= 0:
            return
        if self.wait_remaining > 0:
            self._wait(dt)
            return
        self._drive(dt)

    def _drive(self, dt: float) -> None:
        target = self.destinations[self.index]
        dx, dy = target.x - self.x, target.y - self.y
        distance = math.hypot(dx, dy)
        reach = self.settings.speed_mps * dt
        moved = min(distance, reach)
        if distance > 0:
            self.yaw = math.atan2(dy, dx)
            self.x += dx / distance * moved
            self.y += dy / distance * moved
        self._drain(self.settings.drain_moving_wh_per_min, moved / self.settings.speed_mps)
        if reach >= distance:
            self._arrive(target)

    def _arrive(self, target: Destination) -> None:
        self.x, self.y, self.yaw = target.x, target.y, target.yaw
        last = self.index == len(self.destinations) - 1
        if last:
            self.occupied, self._mission_type = False, None
            self._charge_if_docked()
            return
        if self._mission_type == "parking":
            self.index += 1
            return
        # delivery / clear stop: speak, wait for a tap or the timeout
        self.wait_remaining = self.settings.wait_timeout_s
        self._tap_requested = False
        roll = self._rng.random()
        timeout = self.settings.wait_timeout_s
        if roll >= self.auto_tap_probability:
            self._auto_tap_at = None
        elif self.auto_tap_after_s is not None:
            self._auto_tap_at = timeout - self.auto_tap_after_s  # <= 0: never in time
        else:
            self._auto_tap_at = self._rng.uniform(0.0, timeout)
        if target.name in self.no_show:
            self.no_show.discard(target.name)
            self._auto_tap_at = None  # nobody comes this time

    def _wait(self, dt: float) -> None:
        spent = min(dt, self.wait_remaining)
        self.wait_remaining -= spent
        self._drain(self.settings.drain_waiting_wh_per_min, spent)
        auto = self._auto_tap_at is not None and self.wait_remaining <= self._auto_tap_at
        if self._tap_requested or (auto and self.wait_remaining > 0):
            self._leave_stop("tapped")
        elif self.wait_remaining <= 0:
            self._leave_stop("timed_out")

    def _leave_stop(self, outcome: Literal["tapped", "timed_out"]) -> None:
        name = self.destinations[self.index].name
        self.stop_log.append(StopLog(self.index, name, outcome, round(self.wait_remaining, 2)))
        if outcome == "tapped":
            self.taps_total += 1
            if self.access_code is not None:
                self.door_opened = True  # TR4: the right code opened (and closed) the door
        self.wait_remaining, self._tap_requested, self._auto_tap_at = 0.0, False, None
        self.index += 1

    def _drain(self, wh_per_min: float, seconds: float) -> None:
        self.battery_wh = max(0.0, self.battery_wh - wh_per_min * seconds / 60)

    def _charge(self, dt: float) -> None:
        self.battery_wh = min(
            self.settings.battery_wh, self.battery_wh + self.settings.charge_w * dt / 3600
        )
        if self.battery_wh >= self.settings.battery_wh:
            self.charging = False  # full: stays docked, idle

    def _charge_if_docked(self) -> None:
        self.charging = self.docked and self.battery_wh < self.settings.battery_wh

    def _check_known(self, destinations: list[Destination]) -> None:
        """The real robot drives to any pose; the fake refuses poses that are not on its map so
        backend bugs (wrong coordinates, made-up names) surface in tests."""
        if not self.known_destinations:
            return
        known = {d.name: d for d in self.known_destinations}
        for d in destinations:
            k = known.get(d.name)
            if k is None or not (
                math.isclose(k.x, d.x, abs_tol=1e-3) and math.isclose(k.y, d.y, abs_tol=1e-3)
            ):
                raise MissionRefused(400, f"unknown destination {d.name!r}")
