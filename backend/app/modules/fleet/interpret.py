"""Turning one robot reading into facts: `interpret(prev, curr, mission, rules)`.

Pure (no I/O, no clock): everything it needs comes in, everything it decides comes out, so the
whole interpretation of `GET /status` lives here with table-driven tests (B8: the meaning of
`occupied`, the index and the wait countdown on the real robot is still to be confirmed).

It is *level*-triggered against what we stored, not edge-triggered against the previous reading
alone: a stop counts as reached when the robot waits there and our stop row has no `arrived_at`
yet, so a worker restart neither repeats nor misses an event.

Reading the manual's status (docs/context/03-robots.md §4):
- `current_destination_index` i: the destination the robot drives to or waits at;
- `wait_remaining_time > 0`: waiting at stop i for the customer;
- the robot runs *our* mission when `current_mission_destinations` are our destination names;
- finished: our route, index at the last destination, not occupied, not waiting, not aborted;
- `last_mission_aborted`: stopped (on the robot, or by our `stop_mission`).

rosbridge (`ros`, optional, LAN/fake robots with ROSBRIDGE_ENABLED) only *adds* evidence: a
fresh `battery_state` tells charging from not charging, and (only with
ROSBRIDGE_TAP_CONFIRMS_STOP, on by default for fake robots only, B8) the customer's tap on
`input_at_waypoint/input` confirms a stop the countdown heuristic would have timed out. Without
it (`ros` None, or its topics silent/stale) every decision is exactly the polling one.
"""

import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from app.adapters.robots.base import RobotStatus
from app.modules.fleet.schemas import (
    AbortReason,
    MissionState,
    MissionType,
    RobotState,
    StopOutcome,
)

ACTIVE = (MissionState.DISPATCHING, MissionState.DISPATCHED, MissionState.IN_PROGRESS)
# B8: left with more than this still on the countdown → someone tapped. Generous, because the
# countdown is rounded and readings are timestamped on our side, not the robot's.
LEFT_EARLY_S = 3.0


@dataclass(frozen=True)
class StopView:
    seq: int  # 1-based; destination index = seq - 1
    is_return: bool
    arrived: bool
    left: bool


@dataclass(frozen=True)
class MissionView:
    id: uuid.UUID
    type: MissionType
    state: MissionState
    destinations: tuple[str, ...]  # names in order, return point last
    stops: tuple[StopView, ...]
    claimed_at: datetime | None
    stop_requested: bool = False
    # (x, y) of the last destination: the return point for a delivery, the charger for a
    # parking mission. A mission is only finished there.
    end_point: tuple[float, float] | None = None

    @property
    def active(self) -> bool:
        return self.state in ACTIVE


@dataclass(frozen=True)
class RobotView:
    """What we stored about the robot (the previous reading and our bookkeeping)."""

    state: RobotState
    state_since: datetime | None
    last_seen_at: datetime | None
    last_index: int | None
    last_wait_s: float | None
    battery_pct: float | None
    battery_low_reported: bool
    charger: tuple[float, float] | None  # its charging destination (x, y)
    return_point: tuple[float, float] | None = None  # its return destination (x, y)
    last_x: float | None = None
    last_y: float | None = None
    last_healthy_at: datetime | None = None  # last answer with every health flag fine


@dataclass(frozen=True)
class RosView:
    """What rosbridge adds to a reading (subscribe-only, `adapters/robots/tactile_rosbridge.py`).

    `charging`: from a *fresh* `battery_state` (power_supply_status), None when unknown or stale.
    `taps`: when `input_at_waypoint/input` messages arrived (our clock), most recent last.
    `asked_at`: when this reading's `/status` was requested (taps after it are not counted)."""

    charging: bool | None = None
    taps: tuple[datetime, ...] = ()
    asked_at: datetime | None = None


@dataclass(frozen=True)
class Rules:
    offline_after_s: float = 15
    give_up_s: float = 120
    dispatch_resolve_s: float = 30
    battery_low_pct: float = 20
    battery_low_reset_pct: float = 25  # hysteresis: report again only after recovering
    charge_done_pct: float = 100
    charger_radius_m: float = 0.5
    robot_time_scale: float = 1
    return_radius_m: float = 1.0
    # B8: a rosbridge tap may confirm a stop (ROSBRIDGE_TAP_CONFIRMS_STOP; fake robots only by
    # default until the field test shows the topic fires on the customer's tap only).
    ros_taps_confirm: bool = False


# ---------- facts ----------


@dataclass(frozen=True)
class WentOffline:
    pass


@dataclass(frozen=True)
class Errored:
    pass


@dataclass(frozen=True)
class BatteryLowFact:
    battery_pct: float


@dataclass(frozen=True)
class ChargingDone:
    battery_pct: float


@dataclass(frozen=True)
class Confirmed:
    """The robot runs the mission; from DISPATCHING this also resolves an unanswered dispatch."""


@dataclass(frozen=True)
class Arrived:
    seq: int


@dataclass(frozen=True)
class Left:
    seq: int
    outcome: StopOutcome


@dataclass(frozen=True)
class Finished:
    pass


@dataclass(frozen=True)
class Aborted:
    reason: AbortReason


@dataclass(frozen=True)
class BackAtDepot:
    """Idle at its return point with no mission: parcels held after an abort can be released."""


Fact = (
    WentOffline
    | Errored
    | BatteryLowFact
    | ChargingDone
    | Confirmed
    | Arrived
    | Left
    | Finished
    | Aborted
    | BackAtDepot
)


@dataclass
class Interpretation:
    robot_state: RobotState
    facts: list[Fact] = field(default_factory=list)
    battery_low_reported: bool = False


# ---------- interpretation ----------


def interpret(
    prev: RobotView,
    curr: RobotStatus | None,
    at: datetime,
    mission: MissionView | None,
    rules: Rules,
    ros: RosView | None = None,
) -> Interpretation:
    """`curr` None: the robot did not answer this time. `ros` None: polling only."""
    mission = mission if mission is not None and mission.active else None
    if curr is None:
        return _no_answer(prev, at, mission, rules)
    ros = ros or RosView()

    out = Interpretation(robot_state=prev.state, battery_low_reported=prev.battery_low_reported)
    ours = mission is not None and _runs(curr, mission, rules)
    healthy = curr.healthy

    if not healthy and prev.state is not RobotState.ERROR:
        out.facts.append(Errored())
    if mission is not None:
        _mission_progress(prev, curr, at, mission, ours, rules, out, ros)
        given_up = (
            not healthy
            and prev.state is RobotState.ERROR
            and _unhealthy_for(prev, at) >= rules.give_up_s
            and not (ours and _progressing(prev, curr))  # still driving our route: wait
            and not any(isinstance(f, Finished | Aborted) for f in out.facts)
        )
        if given_up:
            out.facts.append(Aborted(AbortReason.robot_error))

    ended = any(isinstance(f, Finished | Aborted) for f in out.facts)
    running = mission is not None and ours and not ended
    out.robot_state = _robot_state(
        prev, curr, mission if running else None, rules, healthy, ros.charging
    )
    if (
        out.robot_state is RobotState.IDLE
        and not running
        and not curr.mission_in_progress
        and _near(curr, prev.return_point, rules.return_radius_m)
    ):
        out.facts.append(BackAtDepot())
    if prev.state is RobotState.CHARGING and out.robot_state in (
        RobotState.IDLE,
        RobotState.DELIVERING,
        RobotState.GOING_TO_CHARGE,
    ):
        out.facts.append(ChargingDone(curr.battery_percentage))
    _battery(prev, curr, out, rules, on_mission=running)
    return out


def _no_answer(
    prev: RobotView, at: datetime, mission: MissionView | None, rules: Rules
) -> Interpretation:
    out = Interpretation(robot_state=prev.state, battery_low_reported=prev.battery_low_reported)
    silent_for = (at - prev.last_seen_at).total_seconds() if prev.last_seen_at else math.inf
    if silent_for < rules.offline_after_s:
        return out  # one missed poll is not "offline"
    out.robot_state = RobotState.OFFLINE
    if prev.state is not RobotState.OFFLINE:
        out.facts.append(WentOffline())
    elif mission is not None and _unhealthy_for(prev, at) >= rules.give_up_s:
        out.facts.append(Aborted(AbortReason.robot_offline))
    return out


def _mission_progress(
    prev: RobotView,
    curr: RobotStatus,
    at: datetime,
    mission: MissionView,
    ours: bool,
    rules: Rules,
    out: Interpretation,
    ros: RosView,
) -> None:
    if not ours:
        # The robot does not show our route: it never got it, or lost it.
        idle = not curr.mission_in_progress
        waited = (at - mission.claimed_at).total_seconds() if mission.claimed_at else math.inf
        # A dispatch may still be in flight: even after a stop, wait as long as for any
        # unanswered dispatch before deciding the robot does not have it.
        settled = (
            mission.state is not MissionState.DISPATCHING or waited >= rules.dispatch_resolve_s
        )
        if mission.stop_requested and idle and settled:
            out.facts.append(Aborted(AbortReason.stopped_by_admin))
        elif idle and waited >= rules.dispatch_resolve_s:
            reason = (
                AbortReason.dispatch_failed
                if mission.state is MissionState.DISPATCHING
                else AbortReason.unknown
            )
            out.facts.append(Aborted(reason))
        return

    last = len(mission.destinations) - 1
    index = curr.current_destination_index
    if curr.last_mission_aborted:
        reason = (
            AbortReason.stopped_by_admin if mission.stop_requested else AbortReason.stopped_on_robot
        )
        _passed_stops(prev, curr, at, mission, rules, out, ros, upto=index)
        out.facts.append(Aborted(reason))
        return
    if mission.state is not MissionState.IN_PROGRESS:
        out.facts.append(Confirmed())
    _passed_stops(prev, curr, at, mission, rules, out, ros, upto=index)
    stop = _stop(mission, index + 1)
    if (
        stop is not None
        and not stop.is_return
        and not stop.arrived
        and curr.wait_remaining_time > 0
    ):
        out.facts.append(Arrived(stop.seq))
    # B8: `occupied` may already be false on the last leg; only the last destination counts.
    at_end = _near(curr, mission.end_point, rules.return_radius_m)
    if index >= last and not curr.occupied and curr.wait_remaining_time <= 0 and at_end:
        out.facts.append(Finished())


def _passed_stops(
    prev: RobotView,
    curr: RobotStatus,
    at: datetime,
    mission: MissionView,
    rules: Rules,
    out: Interpretation,
    ros: RosView,
    *,
    upto: int,
) -> None:
    """Stops before index `upto` (destination indexes) that we have not recorded as left."""
    gap_robot_s = (
        (at - prev.last_seen_at).total_seconds() * rules.robot_time_scale
        if prev.last_seen_at
        else math.inf
    )
    passed = [s for s in mission.stops if not (s.is_return or s.left or s.seq - 1 >= upto)]
    for stop in passed:
        if not stop.arrived:
            out.facts.append(Arrived(stop.seq))
        outcome = classify_stop_outcome(prev, stop, gap_robot_s, rules)
        # Several stops passed in one reading: a tap cannot be told apart between them.
        alone = len(passed) == 1
        if (
            outcome is StopOutcome.TIMED_OUT
            and alone
            and rules.ros_taps_confirm
            and _tapped(prev, stop, ros, at)
        ):
            outcome = StopOutcome.CONFIRMED
        out.facts.append(Left(stop.seq, outcome))


def _tapped(prev: RobotView, stop: StopView, ros: RosView, at: datetime) -> bool:
    """B8: a rosbridge `input_at_waypoint/input` message (the customer tapped "go") arrived
    while the robot went from *waiting at this stop* (seen in the previous reading) to past it:
    after the previous request started, up to this reading's request. A stop we never saw the
    robot wait at is never upgraded, so a tap at another stop or on the way cannot count."""
    if not ros.taps or not _seen_waiting_at(prev, stop) or prev.last_seen_at is None:
        return False
    until = ros.asked_at or at
    return any(prev.last_seen_at < t <= until for t in ros.taps)


def _seen_waiting_at(prev: RobotView, stop: StopView) -> bool:
    return (
        stop.arrived
        and prev.last_index == stop.seq - 1
        and prev.last_wait_s is not None
        and prev.last_wait_s > 0
    )


def classify_stop_outcome(
    prev: RobotView, stop: StopView, gap_robot_s: float, rules: Rules
) -> StopOutcome:
    """TODO(B8): polling heuristic, failing safe (a parcel is never wrongly DELIVERED; a wrong
    TIMED_OUT only brings it back as FAILED). With rosbridge and ROSBRIDGE_TAP_CONFIRMS_STOP, a
    tap seen on `input_at_waypoint/input` also confirms the stop (`_tapped`); its meaning on the
    real robot is still to be checked (B8):
    - we saw the robot waiting at this stop in the previous reading: CONFIRMED if the countdown
      still had more than LEFT_EARLY_S left when it moved on (robot time elapsed since then
      subtracted, measured from the previous request's start so it is never underestimated);
    - anything else (never seen waiting, a gap, a restart): TIMED_OUT."""
    if _seen_waiting_at(prev, stop):
        assert prev.last_wait_s is not None
        left_with = prev.last_wait_s - gap_robot_s
        return StopOutcome.CONFIRMED if left_with > LEFT_EARLY_S else StopOutcome.TIMED_OUT
    return StopOutcome.TIMED_OUT


def _robot_state(
    prev: RobotView,
    curr: RobotStatus,
    mission: MissionView | None,
    rules: Rules,
    healthy: bool,
    ros_charging: bool | None = None,
) -> RobotState:
    if not healthy:
        return RobotState.ERROR
    if mission is not None:
        if mission.type is MissionType.parking:
            to_charger = mission.end_point is not None and mission.end_point == prev.charger
            return RobotState.GOING_TO_CHARGE if to_charger else RobotState.RETURNING
        last = len(mission.destinations) - 1
        return (
            RobotState.RETURNING
            if curr.current_destination_index >= last
            else (RobotState.DELIVERING)
        )
    if curr.mission_in_progress:
        return RobotState.DELIVERING  # busy with a mission we did not send (screen, portal)
    if ros_charging is not None:
        # rosbridge battery_state (fresh): the robot's own charging flag decides.
        if ros_charging and curr.battery_percentage < rules.charge_done_pct:
            return RobotState.CHARGING
        return RobotState.IDLE
    if _at_charger(prev, curr, rules) and curr.battery_percentage < rules.charge_done_pct:
        charging_before = prev.state in (RobotState.GOING_TO_CHARGE, RobotState.CHARGING)
        rising = prev.battery_pct is not None and curr.battery_percentage > prev.battery_pct
        # TODO(B3): /status has no charging flag; docked + (sent to charge or battery rising).
        if charging_before or rising:
            return RobotState.CHARGING
    return RobotState.IDLE


def _battery(
    prev: RobotView, curr: RobotStatus, out: Interpretation, rules: Rules, *, on_mission: bool
) -> None:
    pct = curr.battery_percentage
    if prev.battery_low_reported and pct >= rules.battery_low_reset_pct:
        out.battery_low_reported = False
    charging = out.robot_state in (RobotState.CHARGING, RobotState.GOING_TO_CHARGE)
    # On a mission the battery was validated with a reserve: report once it is back.
    if pct < rules.battery_low_pct and not (out.battery_low_reported or charging or on_mission):
        out.facts.append(BatteryLowFact(pct))
        out.battery_low_reported = True


def _runs(curr: RobotStatus, mission: MissionView, rules: Rules) -> bool:
    """The robot shows our route. Before we have seen it running, a finished or aborted route
    with the same names may still be the previous mission: then it must also look busy.

    Exception: a parking mission (to the charger) can be over between two polls. Its route
    shown finished, not aborted, with the robot at its end is taken as ours: at worst a
    previous identical trip makes us mark a trip done where the robot already is. Never for
    deliveries: a previous delivery on the same route also ends at the depot."""
    names = tuple(d.name for d in curr.current_mission_destinations)
    if names != mission.destinations:
        return False
    if mission.state is MissionState.IN_PROGRESS or curr.mission_in_progress:
        return True
    return (
        mission.type is MissionType.parking
        and not curr.last_mission_aborted
        and _near(curr, mission.end_point, rules.return_radius_m)
    )


def _stop(mission: MissionView, seq: int) -> StopView | None:
    return next((s for s in mission.stops if s.seq == seq), None)


def _at_charger(prev: RobotView, curr: RobotStatus, rules: Rules) -> bool:
    if prev.charger is None:
        return False
    return math.hypot(curr.x - prev.charger[0], curr.y - prev.charger[1]) <= rules.charger_radius_m


def _unhealthy_for(prev: RobotView, at: datetime) -> float:
    """Time since the last healthy answer (not since the last state change, so flapping
    ERROR/OFFLINE cannot postpone giving up). Unknown: as long as we know of."""
    since = prev.last_healthy_at or prev.state_since or prev.last_seen_at
    return (at - since).total_seconds() if since else math.inf


def _progressing(prev: RobotView, curr: RobotStatus) -> bool:
    if prev.last_index is not None and curr.current_destination_index != prev.last_index:
        return True
    if prev.last_x is None or prev.last_y is None:
        return False
    return math.hypot(curr.x - prev.last_x, curr.y - prev.last_y) > 0.2


def _near(curr: RobotStatus, point: tuple[float, float] | None, radius: float) -> bool:
    return point is not None and math.hypot(curr.x - point[0], curr.y - point[1]) <= radius
