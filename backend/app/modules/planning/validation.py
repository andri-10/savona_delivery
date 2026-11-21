"""`validate_mission()`: the last check before any mission reaches a robot (AGENTS.md rule 3).

It runs right before every `execute_mission`, even when the planner already checked the plan, on
the robot's *live* status. It never fixes a plan: it returns every problem it finds, and the
caller refuses the whole mission. Rules (robot-integration/reference/missions.md):

1. robot idle, online (a complete fresh status), not busy by any signal, healthy, and (for a
   delivery) standing at its return point where the parcels are loaded
2. 1..min(3, open shelves) delivery stops on a TR3; a TR4 locked mission has exactly one stop;
   a TR4 open-shelf stop only when enabled (B4)
3. parcels per shelf and weight per shelf within limits; shelves in manual order; every parcel
   is at the depot and on no other active mission
4. locked parcels only in a TR4's locked compartment
5. a locked stop serves one customer and carries an access code
6. the last destination is the robot's return point (parking: its charging destination, and on
   real robots only once B3 is confirmed); no destination that vanished from the cloud map
7. every delivery destination is allowed for the robot model (B5)
8. enough battery for the route plus a reserve (paper's linear model)
9. `loop_mission` is false
"""

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from app.adapters.robots.base import Destination, RobotStatus
from app.core.config import Settings
from app.modules.fleet.schemas import RobotState, Shelf

TR3_SHELF_ORDER = (Shelf.top, Shelf.middle, Shelf.bottom)  # manual: destination 1 → top shelf
MAX_SHELF_KG = {"TR3": 10.0, "TR4": 30.0}  # manual §2: max load per shelf/compartment


@dataclass(frozen=True)
class RobotFacts:
    name: str
    model: Literal["TR3", "TR4"]
    state: RobotState
    open_shelves: int
    locked_compartments: int
    battery_capacity_wh: float
    return_destination: str | None
    charging_destination: str | None
    return_point: tuple[float, float] | None = None  # where parcels are loaded
    on_hold: bool = False  # an admin must release it first


@dataclass(frozen=True)
class ParcelFacts:
    id: str
    customer_id: str | None
    requires_locked: bool
    weight_kg: float | None
    # Physically at the depot and ready to load (AT_DEPOT, or ASSIGNED by the planner).
    loadable: bool = True
    on_other_active_mission: bool = False


@dataclass(frozen=True)
class StopFacts:
    destination: Destination
    shelf: Shelf | None
    is_return: bool = False
    # Models allowed at this destination's building (B5); None: not a building destination.
    allowed_models: frozenset[str] | None = None
    parcels: Sequence[ParcelFacts] = ()
    stale: bool = False  # vanished from the Tactile cloud map


@dataclass(frozen=True)
class MissionPlan:
    mission_type: Literal["delivery", "parking"]
    stops: Sequence[StopFacts]  # in order; for delivery the return point is the last one
    loop_mission: bool = False
    has_access_code: bool = False
    # An admin's send-home (a parking mission no planning run made): it may take a robot that
    # is on hold back to its own return point, and nowhere else. The robot stays on hold.
    sent_home_by_admin: bool = False


@dataclass(frozen=True)
class Limits:
    parcels_per_shelf: int = 1
    tr4_open_shelf_enabled: bool = False
    speed_mps: float = 0.8
    drain_moving_wh_per_min: float = 1.4
    drain_waiting_wh_per_min: float = 1.0
    stop_wait_s: float = 120
    route_factor: float = 1.3
    battery_reserve_pct: float = 20
    # B3: a parking mission to the charger is only known to work on the fake robots.
    charge_via_parking: bool = False
    depot_radius_m: float = 1.0
    max_shelf_kg: dict[str, float] = field(default_factory=lambda: dict(MAX_SHELF_KG))

    @classmethod
    def from_settings(cls, s: Settings) -> "Limits":
        return cls(
            parcels_per_shelf=s.parcels_per_shelf,
            tr4_open_shelf_enabled=s.tr4_open_shelf_enabled,
            speed_mps=s.validation_speed_mps,
            drain_moving_wh_per_min=s.validation_drain_moving_wh_per_min,
            drain_waiting_wh_per_min=s.validation_drain_waiting_wh_per_min,
            stop_wait_s=s.validation_stop_wait_s,
            route_factor=s.validation_route_factor,
            battery_reserve_pct=s.validation_battery_reserve_pct,
            charge_via_parking=s.robot_mode == "fake" or s.tactile_charge_via_parking,
            depot_radius_m=s.telemetry_return_radius_m,
        )


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    stop_seq: int | None = None  # 1-based, like MissionStop.seq

    def as_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": self.message, "stop_seq": self.stop_seq}


def validate_mission(
    robot: RobotFacts, status: RobotStatus | None, plan: MissionPlan, limits: Limits
) -> list[Problem]:
    problems: list[Problem] = []
    home_for_a_held_robot = (
        plan.sent_home_by_admin
        and plan.mission_type == "parking"
        and len(plan.stops) == 1
        and robot.return_destination is not None
        and robot.return_destination != robot.charging_destination  # never a charge trip
        and plan.stops[0].destination.name == robot.return_destination
    )
    _check_robot(robot, status, problems, hold_allowed=home_for_a_held_robot)
    if plan.loop_mission:
        problems.append(Problem("loop_mission", "loop_mission must be false"))
    if not plan.stops:
        problems.append(Problem("no_stops", "The mission has no destinations"))
        return problems
    for seq, stop in enumerate(plan.stops, start=1):
        if stop.stale:
            problems.append(Problem("destination_stale", "No longer on the robot's map", seq))
    if plan.mission_type == "parking":
        if not limits.charge_via_parking:
            # TODO(B3): unknown whether a parking mission to the charger docks a real robot.
            problems.append(Problem("charge_not_confirmed", "Charging real robots needs B3"))
        _check_parking(robot, plan, problems)
        home_trip = plan.stops[-1].destination.name != robot.charging_destination
        if home_trip and status is not None:
            _check_battery(robot, status, plan, limits, problems)  # charging needs none
    else:
        _check_delivery(robot, plan, limits, problems)
        if status is not None:
            _check_battery(robot, status, plan, limits, problems)
            # Parcels are loaded at the depot: a robot stopped elsewhere (or still on its way
            # back, B8) does not start a delivery.
            if robot.return_point is None or (
                math.hypot(status.x - robot.return_point[0], status.y - robot.return_point[1])
                > limits.depot_radius_m
            ):
                problems.append(Problem("robot_not_at_depot", "The robot is not at its depot"))
    return problems


def payload_destinations(plan: MissionPlan) -> list[Destination]:
    """Exactly what `execute_mission` will send, in order."""
    return [s.destination for s in plan.stops]


# ---------- rules ----------


def _check_robot(
    robot: RobotFacts, status: RobotStatus | None, out: list[Problem], *, hold_allowed: bool
) -> None:
    if robot.state is not RobotState.IDLE:
        out.append(Problem("robot_not_idle", f"The robot is {robot.state.value}, not IDLE"))
    if robot.on_hold and not hold_allowed:
        out.append(Problem("robot_on_hold", "The robot is on hold until an admin releases it"))
    if status is None:
        out.append(Problem("robot_offline", "No fresh status from the robot"))
        return
    missing = status.missing_safety_fields
    if missing:
        out.append(Problem("robot_status_incomplete", f"Status lacks {', '.join(missing[:5])}"))
    if status.mission_in_progress:
        out.append(Problem("robot_busy", "The robot reports a running or paused mission"))
    if not status.healthy:
        out.append(Problem("robot_unhealthy", "The robot reports a health problem"))


def _check_parking(robot: RobotFacts, plan: MissionPlan, out: list[Problem]) -> None:
    """Parking: to the robot's own charger (charging, B3), or from there back to its own return
    point (the trip home after charging, also undocking, B3). Nowhere else."""
    allowed = {robot.charging_destination, robot.return_destination} - {None}
    if len(plan.stops) != 1 or plan.stops[0].destination.name not in allowed:
        out.append(
            Problem(
                "wrong_charging_destination",
                "A parking mission goes to the robot's charger or its return point",
            )
        )
    if any(s.parcels for s in plan.stops):
        out.append(Problem("parcels_on_parking", "A parking mission carries no parcels"))
    if plan.has_access_code:
        out.append(Problem("access_code_mismatch", "Only locked deliveries carry a code"))


def _check_delivery(
    robot: RobotFacts, plan: MissionPlan, limits: Limits, out: list[Problem]
) -> None:
    *stops, last = plan.stops
    # 6: the return point closes every delivery
    if not last.is_return or last.destination.name != robot.return_destination or last.parcels:
        out.append(Problem("wrong_return_point", "The last destination must be the return point"))
    if any(s.is_return for s in stops):
        out.append(Problem("wrong_return_point", "The return point can only be last"))
    if not stops:
        out.append(Problem("no_stops", "A delivery needs at least one stop"))
        return

    locked = [s for s in stops if s.shelf is Shelf.locked]
    parcels = [p for s in stops for p in s.parcels]
    if robot.model == "TR4":
        _check_tr4(robot, plan, stops, locked, limits, out)
    else:
        max_stops = min(3, robot.open_shelves)
        if len(stops) > max_stops:
            out.append(Problem("too_many_stops", f"At most {max_stops} stops on this robot"))
        if any(p.requires_locked for p in parcels) or locked:
            out.append(
                Problem("locked_parcel_on_open_robot", "Locked parcels need a TR4 compartment")
            )
        for i, stop in enumerate(stops):
            expected = TR3_SHELF_ORDER[i] if i < len(TR3_SHELF_ORDER) else None
            if stop.shelf is not expected:
                out.append(Problem("wrong_shelf", "Stops use top, middle, bottom in order", i + 1))
        if plan.has_access_code:
            out.append(Problem("access_code_mismatch", "Only locked deliveries carry a code"))

    for i, stop in enumerate(stops):
        seq = i + 1
        if not stop.parcels:
            out.append(Problem("empty_stop", "A delivery stop must carry parcels", seq))
        if len(stop.parcels) > limits.parcels_per_shelf:
            out.append(Problem("too_many_parcels_on_shelf", "Shelf capacity exceeded", seq))
        weight = sum(p.weight_kg or 0 for p in stop.parcels)
        if weight > limits.max_shelf_kg[robot.model]:
            out.append(Problem("shelf_overweight", "Shelf weight limit exceeded", seq))
        if any(not p.loadable for p in stop.parcels):
            out.append(Problem("parcel_not_at_depot", "A parcel is not at the depot", seq))
        if any(p.on_other_active_mission for p in stop.parcels):
            out.append(Problem("parcel_on_other_mission", "A parcel is on another mission", seq))
        if stop.shelf is not Shelf.locked and any(p.requires_locked for p in stop.parcels):
            out.append(Problem("locked_parcel_on_open_shelf", "Locked parcel on a shelf", seq))
        if stop.allowed_models is None:
            out.append(Problem("unmapped_destination", "Not a building destination", seq))
        elif robot.model not in stop.allowed_models:
            out.append(Problem("destination_not_allowed", "This robot may not go there (B5)", seq))


def _check_tr4(
    robot: RobotFacts,
    plan: MissionPlan,
    stops: list[StopFacts],
    locked: list[StopFacts],
    limits: Limits,
    out: list[Problem],
) -> None:
    if locked:
        if robot.locked_compartments < 1:
            out.append(Problem("locked_parcel_on_open_robot", "No locked compartment"))
        if len(stops) != 1:
            out.append(Problem("too_many_stops", "A locked mission has exactly one stop"))
        customers = {p.customer_id for s in locked for p in s.parcels}
        if len(customers) > 1 or None in customers:
            out.append(
                Problem("locked_stop_multi_customer", "A locked stop serves one customer", 1)
            )
        if not plan.has_access_code:
            out.append(Problem("access_code_missing", "A locked delivery needs an access code"))
        return
    # TODO(B4): a TR4's open shelf for one standard stop, until the shelf mapping is known.
    if not limits.tr4_open_shelf_enabled:
        out.append(Problem("tr4_open_shelf_disabled", "TR4 open-shelf deliveries are off (B4)"))
    elif len(stops) > min(1, robot.open_shelves):
        out.append(Problem("too_many_stops", "A TR4 takes one open-shelf stop"))
    if plan.has_access_code:
        out.append(Problem("access_code_mismatch", "Only locked deliveries carry a code"))
    for i, stop in enumerate(stops):
        if stop.shelf is not Shelf.top:
            out.append(Problem("wrong_shelf", "A TR4's open shelf is its top shelf", i + 1))


def _check_battery(
    robot: RobotFacts, status: RobotStatus, plan: MissionPlan, limits: Limits, out: list[Problem]
) -> None:
    """Paper model: E = drain_moving x travel time (+ waiting at each stop) + reserve."""
    route_m = 0.0
    x, y = status.x, status.y
    for stop in plan.stops:
        route_m += math.hypot(stop.destination.x - x, stop.destination.y - y)
        x, y = stop.destination.x, stop.destination.y
    travel_min = route_m * limits.route_factor / limits.speed_mps / 60
    waits = sum(1 for s in plan.stops if not s.is_return)
    need_wh = (
        limits.drain_moving_wh_per_min * travel_min
        + limits.drain_waiting_wh_per_min * waits * limits.stop_wait_s / 60
        + robot.battery_capacity_wh * limits.battery_reserve_pct / 100
    )
    have_wh = robot.battery_capacity_wh * status.battery_percentage / 100
    if have_wh < need_wh:
        out.append(
            Problem(
                "battery_too_low",
                f"Needs about {need_wh:.0f} Wh incl. reserve, has {have_wh:.0f} Wh",
            )
        )
