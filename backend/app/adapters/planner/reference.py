"""Reference planner: the paper's steps (docs/context/02-planning-algorithm.md), as a pure,
deterministic function `plan(request) -> response`. No database, no I/O, no clock.

Delivery assignment runs twice, first for parcels needing a locked compartment (only robots
with one), then for standard parcels (the remaining idle robots); then charging decisions.

1. preprocessing  parcels whose customer's time window contains the planning time; capacity N
                  of the idle robots; enough: fewest robots (largest first) covering the load,
                  else every robot and the N oldest parcels
2. clustering     greedy and deterministic: seed with the stop farthest from the depot, add the
                  nearest remaining stops while the robot's capacity allows (the paper solves an
                  integer program here; greedy is our stand-in)
3. TSP            exact by permutations (at most 3 stops) depot → … → depot
4. assignment     robots by (capacity, battery) desc, routes by (parcels, length) desc; first
                  robot whose capacity, shelf weight, building rules and energy fit
5. charging       remaining idle robots at or below e_min(L) charge up to e_max(L)

A "stop" is one shelf: parcels for the same building share it up to `parcels_per_shelf` and the
shelf weight limit; a locked stop serves one customer (one access code per mission).
"""

import itertools
import math
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from app.adapters.planner.schemas import (
    CONTRACT_VERSION,
    ChargingOut,
    MissionOut,
    ParcelIn,
    PlanRequest,
    PlanResponse,
    RobotIn,
    StopOut,
)

TR3_SHELVES = ("top", "middle", "bottom")
MAX_STOPS = 3  # manual: 3 delivery destinations + the return point


@dataclass(frozen=True)
class Item:
    """One stop (= one shelf or the locked compartment) with its parcels."""

    building: str
    parcel_ids: tuple[str, ...]
    arrived_at: datetime  # oldest parcel
    weight_kg: float

    @property
    def key(self) -> tuple[str, tuple[str, ...]]:
        return (self.building, self.parcel_ids)


@dataclass(frozen=True)
class Route:
    items: tuple[Item, ...]  # in visiting order
    length_m: float

    @property
    def parcels(self) -> int:
        return sum(len(i.parcel_ids) for i in self.items)


class _Geometry:
    def __init__(self, req: PlanRequest) -> None:
        self._points = {b.id: (b.x, b.y) for b in req.buildings}
        self._points[req.depot.destination] = (req.depot.x, req.depot.y)
        self._matrix = req.distances_m
        self.depot = req.depot.destination

    def d(self, a: str, b: str) -> float:
        if a == b:
            return 0.0
        if self._matrix is not None and b in self._matrix.get(a, {}):
            return self._matrix[a][b]
        (ax, ay), (bx, by) = self._points[a], self._points[b]
        return math.hypot(ax - bx, ay - by)

    def tour(self, buildings: Sequence[str]) -> float:
        path = [self.depot, *buildings, self.depot]
        return sum(self.d(a, b) for a, b in itertools.pairwise(path))


def plan(req: PlanRequest) -> PlanResponse:
    geo = _Geometry(req)
    idle = sorted((r for r in req.robots if r.state == "idle"), key=lambda r: r.id)
    allowed: dict[str, set[str]] = {b.id: set(b.allowed_models) for b in req.buildings}
    missions: list[MissionOut] = []
    used: set[str] = set()

    locked_robots = [r for r in idle if r.locked_compartments > 0]
    locked_items = _items(req, [p for p in req.parcels if p.requires_locked], locked=True)
    missions += _assign_class(
        req, geo, allowed, locked_items, locked_robots, locked=True, used=used
    )

    open_robots = [r for r in idle if r.id not in used and r.open_shelves > 0]
    open_items = _items(req, [p for p in req.parcels if not p.requires_locked], locked=False)
    missions += _assign_class(req, geo, allowed, open_items, open_robots, locked=False, used=used)

    charging = [
        ChargingOut(robot_id=r.id, action="start", target_pct=req.energy.e_max_pct)
        for r in idle
        if r.id not in used and r.battery_pct <= req.energy.e_min_pct
    ]
    planned = {p for m in missions for s in m.stops for p in s.parcel_ids}
    return PlanResponse(
        contract_version=CONTRACT_VERSION,
        missions=missions,
        charging=charging,
        unassigned_parcel_ids=sorted(p.id for p in req.parcels if p.id not in planned),
        meta={"planner": "reference"},
    )


# ---------- step 1: preprocessing ----------


def in_window(parcel: ParcelIn, t: datetime) -> bool:
    return not parcel.time_windows or any(w.start <= t < w.end for w in parcel.time_windows)


def _items(req: PlanRequest, parcels: Sequence[ParcelIn], *, locked: bool) -> list[Item]:
    """Eligible parcels grouped into shelves: same building (and, for the locked compartment,
    the same customer), up to `parcels_per_shelf` parcels, oldest first."""
    groups: dict[tuple[str, str], list[ParcelIn]] = defaultdict(list)
    for p in sorted(parcels, key=lambda p: (p.arrived_at, p.id)):
        if in_window(p, req.planning_time):
            groups[(p.building, p.customer_id if locked else "")].append(p)
    per_shelf = req.limits.parcels_per_shelf
    items = []
    for (building, _), group in sorted(groups.items()):
        for i in range(0, len(group), per_shelf):
            chunk = group[i : i + per_shelf]
            items.append(
                Item(
                    building=building,
                    parcel_ids=tuple(p.id for p in chunk),
                    arrived_at=chunk[0].arrived_at,
                    weight_kg=sum(p.weight_kg for p in chunk),
                )
            )
    return items


def capacity(robot: RobotIn, *, locked: bool) -> int:
    """Stops per mission: one locked delivery (one code per mission) or min(3, open shelves)."""
    if locked:
        return 1 if robot.locked_compartments > 0 else 0
    return min(MAX_STOPS, robot.open_shelves)


def select(
    items: list[Item], robots: list[RobotIn], cap: Callable[[RobotIn], int]
) -> tuple[list[Item], list[RobotIn]]:
    ordered = sorted(robots, key=lambda r: (-cap(r), -r.battery_pct, r.id))
    total = sum(cap(r) for r in ordered)
    if total >= len(items):
        chosen, covered = [], 0
        for r in ordered:
            if covered >= len(items):
                break
            chosen.append(r)
            covered += cap(r)
        return items, chosen
    oldest = sorted(items, key=lambda i: (i.arrived_at, i.key))[:total]
    return oldest, ordered


# ---------- step 2: clustering ----------


def cluster(
    items: list[Item], robots: list[RobotIn], cap: Callable[[RobotIn], int], geo: _Geometry
) -> list[list[Item]]:
    remaining = sorted(items, key=lambda i: i.key)
    clusters = []
    for robot in sorted(robots, key=lambda r: (-cap(r), -r.battery_pct, r.id)):
        if not remaining:
            break
        seed = min(remaining, key=lambda i: (-geo.d(geo.depot, i.building), i.key))  # farthest
        group = [seed]
        remaining.remove(seed)
        while len(group) < cap(robot) and remaining:
            nearest = min(
                remaining,
                key=lambda i: (min(geo.d(g.building, i.building) for g in group), i.key),
            )
            group.append(nearest)
            remaining.remove(nearest)
        clusters.append(group)
    return clusters


# ---------- step 3: TSP ----------


def best_route(items: Sequence[Item], geo: _Geometry) -> Route:
    best: Route | None = None
    for order in itertools.permutations(sorted(items, key=lambda i: i.key)):
        length = geo.tour([i.building for i in order])
        if best is None or length < best.length_m - 1e-9:
            best = Route(items=tuple(order), length_m=length)
    assert best is not None
    return best


# ---------- step 4: robot-route assignment ----------


def energy_needed_wh(route: Route, robot: RobotIn, req: PlanRequest) -> float:
    minutes = route.length_m * req.limits.route_factor / robot.speed_mps / 60
    waiting = req.limits.stop_wait_s / 60 * len(route.items)
    return robot.consumption_moving_wh_min * minutes + robot.consumption_waiting_wh_min * waiting


def energy_available_wh(robot: RobotIn, req: PlanRequest) -> float:
    floor_pct = max(req.energy.e_min_pct, req.limits.battery_reserve_pct)
    return robot.battery_capacity_wh * (robot.battery_pct - floor_pct) / 100


def fits(
    route: Route,
    robot: RobotIn,
    req: PlanRequest,
    allowed: dict[str, set[str]],
    cap: Callable[[RobotIn], int],
) -> bool:
    return (
        len(route.items) <= cap(robot)
        and all(i.weight_kg <= robot.max_shelf_kg for i in route.items)
        and all(robot.model in allowed.get(i.building, set()) for i in route.items)
        and energy_needed_wh(route, robot, req) <= energy_available_wh(robot, req)
    )


def _assign_class(
    req: PlanRequest,
    geo: _Geometry,
    allowed: dict[str, set[str]],
    items: list[Item],
    robots: list[RobotIn],
    *,
    locked: bool,
    used: set[str],
) -> list[MissionOut]:
    def cap(r: RobotIn) -> int:
        return capacity(r, locked=locked)

    robots = [r for r in robots if cap(r) > 0]
    if not items or not robots:
        return []
    items, chosen = select(items, robots, cap)
    routes = [best_route(c, geo) for c in cluster(items, chosen, cap, geo)]
    free = sorted(robots, key=lambda r: (-cap(r), -r.battery_pct, r.id))
    missions = []
    for route in sorted(routes, key=lambda r: (-r.parcels, -r.length_m, [i.key for i in r.items])):
        robot = next((r for r in free if fits(route, r, req, allowed, cap)), None)
        if robot is None:
            continue  # its parcels stay unassigned
        free.remove(robot)
        used.add(robot.id)
        missions.append(_mission(route, robot, req, locked=locked))
    return missions


def _mission(route: Route, robot: RobotIn, req: PlanRequest, *, locked: bool) -> MissionOut:
    shelves: Sequence[str] = ["locked"] * len(route.items) if locked else TR3_SHELVES
    stops = [
        StopOut(building=item.building, shelf=shelf, parcel_ids=list(item.parcel_ids))
        for item, shelf in zip(route.items, shelves, strict=False)
    ]
    stops.append(StopOut(building=robot.return_destination, is_return=True))
    duration = (
        route.length_m * req.limits.route_factor / robot.speed_mps
        + req.limits.stop_wait_s * len(route.items)
    )
    return MissionOut(
        robot_id=robot.id,
        stops=stops,
        est_duration_s=round(duration, 1),
        est_energy_wh=round(energy_needed_wh(route, robot, req), 2),
    )
