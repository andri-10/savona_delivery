"""interpret(): one robot reading → facts. Table-driven (B8: all status semantics live here)."""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.adapters.robots.base import RobotStatus
from app.modules.fleet.interpret import (
    Aborted,
    Arrived,
    BackAtDepot,
    BatteryLowFact,
    ChargingDone,
    Confirmed,
    Errored,
    Finished,
    Left,
    MissionView,
    RobotView,
    RosView,
    Rules,
    StopView,
    WentOffline,
    interpret,
)
from app.modules.fleet.schemas import (
    AbortReason,
    MissionState,
    MissionType,
    RobotState,
    StopOutcome,
)

NOW = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
RULES = Rules()
POINTS = {
    "B1": (38.2, 10.4),
    "B2": (70.5, 28.9),
    "DEPOT": (0.0, 0.0),
    "CHARGER_1": (-2.5, 1.2),
}
ROUTE = ("B1", "B2", "DEPOT")


def ago(seconds: float) -> datetime:
    return NOW - timedelta(seconds=seconds)


def status(route: tuple[str, ...] = (), **changes: Any) -> RobotStatus:
    base: dict[str, Any] = {
        "current_mission_destinations": [
            {"x": POINTS[n][0], "y": POINTS[n][1], "yaw": 0.0, "name": n} for n in route
        ],
        "x": 0.0,
        "y": 0.0,
        "yaw": 0.0,
        "battery_percentage": 80.0,
        "current_destination_index": 0,
        "wait_remaining_time": 0,
        "loop_mission": False,
        "last_mission_type": "delivery" if route else "",
        "last_mission_aborted": False,
        "occupied": bool(route),
        "paused": False,
        "localization_received": True,
        "odom_received": True,
        "localization_is_fine": True,
        "navigation_is_fine": True,
        "configuration_is_fine": True,
        "network_is_fine": True,
        "cameras_are_fine": True,
        "cloud_is_fine": True,
        "error_message": "",
    }
    return RobotStatus.model_validate(base | changes)


def robot(**changes: Any) -> RobotView:
    base = RobotView(
        state=RobotState.IDLE,
        state_since=ago(600),
        last_seen_at=ago(2),
        last_index=None,
        last_wait_s=None,
        battery_pct=80.0,
        battery_low_reported=False,
        charger=POINTS["CHARGER_1"],
    )
    return replace(base, **changes)


def mission(
    state: MissionState = MissionState.IN_PROGRESS,
    *,
    arrived: tuple[int, ...] = (),
    left: tuple[int, ...] = (),
    claimed_s_ago: float = 60,
    stop_requested: bool = False,
    route: tuple[str, ...] = ROUTE,
    mission_type: MissionType = MissionType.delivery,
) -> MissionView:
    stops = tuple(
        StopView(seq=i, is_return=i == len(route), arrived=i in arrived, left=i in left)
        for i in range(1, len(route) + 1)
    )
    return MissionView(
        id=uuid.uuid4(),
        type=mission_type,
        state=state,
        destinations=route,
        stops=stops,
        claimed_at=ago(claimed_s_ago),
        stop_requested=stop_requested,
        end_point=POINTS[route[-1]],
    )


def run(
    prev: RobotView,
    curr: RobotStatus | None,
    m: MissionView | None = None,
    rules: Rules = RULES,
    ros: RosView | None = None,
) -> tuple[RobotState, list[Any]]:
    result = interpret(prev, curr, NOW, m, rules, ros)
    if ros is None:
        # Polling only: an empty rosbridge view (socket down, topics stale) decides the same.
        same = interpret(prev, curr, NOW, m, rules, RosView())
        assert (same.robot_state, same.facts) == (result.robot_state, result.facts)
    return result.robot_state, result.facts


# ---------- reachability and health ----------


@pytest.mark.parametrize(
    ("prev", "m", "expected_state", "expected_facts"),
    [
        pytest.param(
            robot(last_seen_at=ago(5)), None, RobotState.IDLE, [], id="one miss is not offline"
        ),
        pytest.param(
            robot(last_seen_at=ago(20)), None, RobotState.OFFLINE, [WentOffline()], id="offline"
        ),
        pytest.param(
            robot(state=RobotState.OFFLINE, state_since=ago(20), last_seen_at=ago(40)),
            None,
            RobotState.OFFLINE,
            [],
            id="still offline, reported once",
        ),
        pytest.param(
            robot(state=RobotState.OFFLINE, state_since=ago(60), last_seen_at=ago(80)),
            mission(),
            RobotState.OFFLINE,
            [],
            id="offline on a mission, not yet given up",
        ),
        pytest.param(
            robot(state=RobotState.OFFLINE, state_since=ago(130), last_seen_at=ago(150)),
            mission(),
            RobotState.OFFLINE,
            [Aborted(AbortReason.robot_offline)],
            id="offline past give-up: mission aborted",
        ),
        pytest.param(
            robot(last_seen_at=None), None, RobotState.OFFLINE, [WentOffline()], id="never seen"
        ),
    ],
)
def test_no_answer(
    prev: RobotView, m: MissionView | None, expected_state: RobotState, expected_facts: list[Any]
) -> None:
    assert run(prev, None, m) == (expected_state, expected_facts)


def test_a_robot_that_answers_again_is_back_online() -> None:
    prev = robot(state=RobotState.OFFLINE, last_seen_at=ago(300))
    assert run(prev, status()) == (RobotState.IDLE, [])


@pytest.mark.parametrize(
    "broken", [{"navigation_is_fine": False}, {"odom_received": False}, {"error_message": "Lidar"}]
)
def test_a_health_problem_is_an_error_reported_once(broken: dict[str, Any]) -> None:
    assert run(robot(), status(**broken)) == (RobotState.ERROR, [Errored()])
    assert run(robot(state=RobotState.ERROR), status(**broken)) == (RobotState.ERROR, [])


def test_an_error_past_give_up_aborts_the_mission() -> None:
    prev = robot(state=RobotState.ERROR, state_since=ago(130))
    curr = status(ROUTE, navigation_is_fine=False)
    assert run(prev, curr, mission()) == (RobotState.ERROR, [Aborted(AbortReason.robot_error)])
    recent = robot(state=RobotState.ERROR, state_since=ago(30))
    assert run(recent, curr, mission()) == (RobotState.ERROR, [])


def test_an_error_while_still_driving_our_route_is_not_given_up() -> None:
    """E.g. cloud_is_fine false in LAN mode: the robot goes on delivering."""
    prev = robot(state=RobotState.ERROR, state_since=ago(300), last_x=10.0, last_y=3.0)
    curr = status(ROUTE, cloud_is_fine=False, x=14.0, y=4.0)
    assert run(prev, curr, mission())[1] == []


def test_flapping_between_error_and_offline_does_not_postpone_giving_up() -> None:
    prev = robot(state=RobotState.ERROR, state_since=ago(5), last_healthy_at=ago(300))
    curr = status(ROUTE, network_is_fine=False)
    assert run(prev, curr, mission())[1] == [Aborted(AbortReason.robot_error)]


def test_unknown_bookkeeping_counts_as_long_ago() -> None:
    prev = robot(
        state=RobotState.OFFLINE, state_since=None, last_seen_at=ago(18000), last_healthy_at=None
    )
    assert run(prev, None, mission())[1] == [Aborted(AbortReason.robot_offline)]


def test_recovery_from_an_error() -> None:
    assert run(robot(state=RobotState.ERROR), status()) == (RobotState.IDLE, [])


# ---------- missions ----------


@pytest.mark.parametrize("state", [MissionState.DISPATCHED, MissionState.DISPATCHING])
def test_a_running_mission_is_confirmed(state: MissionState) -> None:
    assert run(robot(), status(ROUTE), mission(state)) == (RobotState.DELIVERING, [Confirmed()])


def test_arrival_at_a_stop_is_recorded_once() -> None:
    waiting = status(ROUTE, wait_remaining_time=45.0)
    assert run(robot(), waiting, mission()) == (RobotState.DELIVERING, [Arrived(1)])
    assert run(robot(), waiting, mission(arrived=(1,))) == (RobotState.DELIVERING, [])


@pytest.mark.parametrize(
    ("last_wait", "gap_s", "scale", "outcome"),
    [
        pytest.param(40.0, 2, 1, StopOutcome.CONFIRMED, id="left with 38 s left: tapped"),
        pytest.param(1.5, 2, 1, StopOutcome.TIMED_OUT, id="countdown ran out"),
        pytest.param(2.8, 2, 1, StopOutcome.TIMED_OUT, id="0.8 s left: timed out"),
        pytest.param(15.0, 2, 10, StopOutcome.TIMED_OUT, id="fake at x10: 15 s minus 20 s"),
        pytest.param(40.0, 2, 10, StopOutcome.CONFIRMED, id="fake at x10: 40 s minus 20 s"),
    ],
)
def test_leaving_a_stop_collected_or_timed_out_b8(
    last_wait: float, gap_s: float, scale: float, outcome: StopOutcome
) -> None:
    prev = robot(last_seen_at=ago(gap_s), last_index=0, last_wait_s=last_wait)
    rules = replace(RULES, robot_time_scale=scale)

    state, facts = run(
        prev, status(ROUTE, current_destination_index=1), mission(arrived=(1,)), rules
    )

    assert facts == [Left(1, outcome)]
    assert state is RobotState.DELIVERING


@pytest.mark.parametrize("gap_s", [1, 2, 60], ids=["1 s", "2 s", "60 s"])
def test_a_stop_we_never_saw_waiting_is_never_delivered(gap_s: float) -> None:
    """B8 fail-safe: the index may advance on arrival, a stop may be skipped, the countdown may
    be missing. Without seeing the wait, the parcel comes back (FAILED), never DELIVERED."""
    prev = robot(last_seen_at=ago(gap_s), last_index=0, last_wait_s=0)
    facts = run(prev, status(ROUTE, current_destination_index=1), mission())[1]
    assert facts == [Arrived(1), Left(1, StopOutcome.TIMED_OUT)]


def test_an_index_that_advances_on_arrival_does_not_deliver() -> None:
    prev = robot(last_seen_at=ago(2), last_index=0, last_wait_s=0)
    curr = status(ROUTE, current_destination_index=1, wait_remaining_time=30.0)
    facts = run(prev, curr, mission())[1]
    assert Left(1, StopOutcome.CONFIRMED) not in facts


def test_several_stops_passed_between_readings_are_all_recorded() -> None:
    prev = robot(last_seen_at=ago(2), last_index=0, last_wait_s=30.0)
    facts = run(prev, status(ROUTE, current_destination_index=2), mission(arrived=(1,)))[1]
    assert facts == [Left(1, StopOutcome.CONFIRMED), Arrived(2), Left(2, StopOutcome.TIMED_OUT)]


def test_a_slow_previous_answer_cannot_turn_a_timeout_into_a_delivery() -> None:
    """The previous reading is timestamped when it was *asked for*: with 2 s latency then, the
    gap counts 3.2 s, not the 1.5 s between the two answers."""
    prev = robot(last_seen_at=ago(3.2), last_index=0, last_wait_s=3.0)
    facts = run(prev, status(ROUTE, current_destination_index=1), mission(arrived=(1,)))[1]
    assert facts == [Left(1, StopOutcome.TIMED_OUT)]


def test_heading_back_is_returning() -> None:
    curr = status(ROUTE, current_destination_index=2)
    m = mission(arrived=(1, 2), left=(1, 2))
    assert run(robot(), curr, m) == (RobotState.RETURNING, [])


HOME = robot(state=RobotState.RETURNING, return_point=POINTS["DEPOT"])


def test_back_at_the_return_point_the_mission_is_finished() -> None:
    curr = status(ROUTE, current_destination_index=2, occupied=False)
    m = mission(arrived=(1, 2), left=(1, 2))
    assert run(HOME, curr, m) == (RobotState.IDLE, [Finished(), BackAtDepot()])


def test_not_occupied_on_the_last_leg_is_not_finished_b8() -> None:
    on_the_way = status(ROUTE, current_destination_index=2, occupied=False, x=30.0, y=8.0)
    m = mission(arrived=(1, 2), left=(1, 2))
    state, facts = run(HOME, on_the_way, m)
    assert Finished() not in facts
    assert state is RobotState.RETURNING


@pytest.mark.parametrize(
    ("stop_requested", "reason"),
    [(False, AbortReason.stopped_on_robot), (True, AbortReason.stopped_by_admin)],
)
def test_an_aborted_mission(stop_requested: bool, reason: AbortReason) -> None:
    prev = robot(last_seen_at=ago(2), last_index=1, last_wait_s=0)
    curr = status(ROUTE, current_destination_index=1, occupied=False, last_mission_aborted=True)
    m = mission(arrived=(1,), left=(1,), stop_requested=stop_requested)
    assert run(prev, curr, m) == (RobotState.IDLE, [Aborted(reason)])


def test_stopped_while_we_had_not_seen_it_run() -> None:
    m = mission(MissionState.DISPATCHED, claimed_s_ago=3, stop_requested=True)
    assert run(robot(), status(), m) == (RobotState.IDLE, [Aborted(AbortReason.stopped_by_admin)])


def test_a_stop_during_an_unanswered_dispatch_waits_for_the_dispatch_to_settle() -> None:
    early = mission(MissionState.DISPATCHING, claimed_s_ago=3, stop_requested=True)
    assert run(robot(), status(), early)[1] == []  # the request may still reach the robot
    late = mission(MissionState.DISPATCHING, claimed_s_ago=40, stop_requested=True)
    assert run(robot(), status(), late)[1] == [Aborted(AbortReason.stopped_by_admin)]


def test_idle_at_the_return_point_releases_held_parcels() -> None:
    home = robot(return_point=POINTS["DEPOT"])
    assert run(home, status())[1] == [BackAtDepot()]
    assert run(home, status(x=20.0))[1] == []  # stopped somewhere on campus


# ---------- unanswered dispatches (never resent) ----------


@pytest.mark.parametrize(
    ("claimed_s_ago", "curr", "expected"),
    [
        pytest.param(10, status(), [], id="idle robot, too early to decide"),
        pytest.param(
            40, status(), [Aborted(AbortReason.dispatch_failed)], id="idle past the timeout"
        ),
        pytest.param(
            40,
            status(("B2", "DEPOT")),
            [],
            id="busy with another mission: wait",
        ),
        pytest.param(40, status(ROUTE), [Confirmed()], id="it is running ours"),
    ],
)
def test_a_dispatching_mission_is_resolved_from_telemetry(
    claimed_s_ago: float, curr: RobotStatus, expected: list[Any]
) -> None:
    m = mission(MissionState.DISPATCHING, claimed_s_ago=claimed_s_ago)
    assert run(robot(), curr, m)[1] == expected


def test_a_dispatched_mission_the_robot_never_ran_is_aborted_as_unknown() -> None:
    m = mission(MissionState.DISPATCHED, claimed_s_ago=40)
    assert run(robot(), status(), m)[1] == [Aborted(AbortReason.unknown)]


def test_the_previous_finished_mission_on_the_same_route_is_not_ours() -> None:
    finished_before = status(ROUTE, current_destination_index=2, occupied=False)
    m = mission(MissionState.DISPATCHED, claimed_s_ago=1)
    assert run(robot(), finished_before, m) == (RobotState.IDLE, [])


def test_a_previous_aborted_mission_on_the_same_route_is_not_ours() -> None:
    aborted_before = status(ROUTE, occupied=False, last_mission_aborted=True)
    m = mission(MissionState.DISPATCHED, claimed_s_ago=1)
    assert run(robot(), aborted_before, m) == (RobotState.IDLE, [])


def test_finished_missions_are_ignored() -> None:
    assert run(robot(), status(), mission(MissionState.COMPLETED)) == (RobotState.IDLE, [])


# ---------- battery and charging ----------


def test_battery_low_is_reported_once_per_crossing() -> None:
    low = status(battery_percentage=15.0)
    first = interpret(robot(), low, NOW, None, RULES)
    assert first.facts == [BatteryLowFact(15.0)] and first.battery_low_reported
    again = interpret(robot(battery_low_reported=True), low, NOW, None, RULES)
    assert again.facts == [] and again.battery_low_reported
    recovered = interpret(
        robot(battery_low_reported=True), status(battery_percentage=30), NOW, None, RULES
    )
    assert recovered.battery_low_reported is False


def test_battery_low_waits_until_the_mission_is_over() -> None:
    curr = status(ROUTE, battery_percentage=15.0)
    assert BatteryLowFact(15.0) not in run(robot(), curr, mission())[1]


def test_charging_at_the_charger_and_completion() -> None:
    at_charger: dict[str, Any] = {"x": -2.5, "y": 1.2}
    sent = robot(state=RobotState.GOING_TO_CHARGE, battery_pct=40)
    assert run(sent, status(battery_percentage=40.5, **at_charger)) == (RobotState.CHARGING, [])
    charging = robot(state=RobotState.CHARGING, battery_pct=99.9)
    assert run(charging, status(battery_percentage=100, **at_charger)) == (
        RobotState.IDLE,
        [ChargingDone(100)],
    )
    docked_idle = robot(battery_pct=60)
    assert run(docked_idle, status(battery_percentage=60.4, **at_charger))[0] is RobotState.CHARGING
    assert run(docked_idle, status(battery_percentage=60, **at_charger))[0] is RobotState.IDLE


def test_a_parking_mission_to_the_charger_is_going_to_charge() -> None:
    m = mission(MissionState.DISPATCHED, route=("CHARGER_1",), mission_type=MissionType.parking)
    curr = status(("CHARGER_1",), last_mission_type="parking")
    assert run(robot(), curr, m) == (RobotState.GOING_TO_CHARGE, [Confirmed()])


def test_a_parking_mission_finishes_at_the_charger_not_at_the_depot() -> None:
    m = mission(route=("CHARGER_1",), mission_type=MissionType.parking)
    docked = status(("CHARGER_1",), occupied=False, x=-2.5, y=1.2, last_mission_type="parking")
    prev = robot(state=RobotState.GOING_TO_CHARGE, battery_pct=40, return_point=POINTS["DEPOT"])
    state, facts = run(prev, replace_battery(docked, 41.0), m)
    assert facts == [Finished()]
    assert state is RobotState.CHARGING


def test_a_parking_trip_over_between_two_polls_is_finished_not_aborted() -> None:
    m = mission(MissionState.DISPATCHED, route=("CHARGER_1",), mission_type=MissionType.parking)
    docked = status(("CHARGER_1",), occupied=False, x=-2.5, y=1.2, last_mission_type="parking")
    assert run(robot(), docked, m)[1] == [Confirmed(), Finished()]
    aborted = status(("CHARGER_1",), occupied=False, last_mission_aborted=True, x=-2.5, y=1.2)
    assert Finished() not in run(robot(), aborted, m)[1]


def replace_battery(curr: RobotStatus, pct: float) -> RobotStatus:
    return curr.model_copy(update={"battery_percentage": pct})


def test_a_mission_we_did_not_send_keeps_the_robot_busy() -> None:
    assert run(robot(), status(("B2", "DEPOT"))) == (RobotState.DELIVERING, [])


# ---------- rosbridge evidence (P5): only ever adds to polling ----------


TAPS_ON = replace(RULES, ros_taps_confirm=True)


@pytest.mark.parametrize(
    ("taps_s_ago", "outcome"),
    [
        pytest.param((), StopOutcome.TIMED_OUT, id="no tap: the heuristic decides"),
        pytest.param((30,), StopOutcome.CONFIRMED, id="tapped after we saw it waiting"),
        pytest.param((59,), StopOutcome.CONFIRMED, id="right after the previous request"),
        pytest.param((60,), StopOutcome.TIMED_OUT, id="not after the previous request"),
        pytest.param((90,), StopOutcome.TIMED_OUT, id="before we saw it waiting"),
        pytest.param((-1,), StopOutcome.TIMED_OUT, id="after this reading"),
    ],
)
def test_a_rosbridge_tap_confirms_a_stop_the_countdown_timed_out_b8(
    taps_s_ago: tuple[float, ...], outcome: StopOutcome
) -> None:
    """Seen waiting with 30 s left, next reading 60 s later: polling says TIMED_OUT; the
    customer's tap on input_at_waypoint/input in between says collected."""
    prev = robot(last_seen_at=ago(60), last_index=0, last_wait_s=30.0)
    ros = RosView(taps=tuple(ago(s) for s in taps_s_ago))
    m = mission(arrived=(1,))

    facts = run(prev, status(ROUTE, current_destination_index=1), m, TAPS_ON, ros=ros)[1]

    assert facts == [Left(1, outcome)]


def test_taps_count_only_up_to_this_readings_request() -> None:
    prev = robot(last_seen_at=ago(60), last_index=0, last_wait_s=30.0)
    ros = RosView(taps=(ago(2),), asked_at=ago(5))  # the answer came 5 s after asking
    facts = run(
        prev, status(ROUTE, current_destination_index=1), mission(arrived=(1,)), TAPS_ON, ros=ros
    )[1]
    assert facts == [Left(1, StopOutcome.TIMED_OUT)]


def test_taps_never_count_without_rosbridge_tap_confirms_stop_b8() -> None:
    prev = robot(last_seen_at=ago(60), last_index=0, last_wait_s=30.0)
    ros = RosView(taps=(ago(30),))
    facts = run(prev, status(ROUTE, current_destination_index=1), mission(arrived=(1,)), ros=ros)[1]
    assert facts == [Left(1, StopOutcome.TIMED_OUT)]  # RULES: off (real robots by default)


def test_a_tap_at_another_stop_never_confirms_this_one() -> None:
    # Last seen waiting at stop 1; now past stop 2 as well: never upgraded (two stops passed).
    prev = robot(last_seen_at=ago(60), last_index=0, last_wait_s=30.0)
    ros = RosView(taps=(ago(20),))
    facts = run(
        prev, status(ROUTE, current_destination_index=2), mission(arrived=(1,)), TAPS_ON, ros=ros
    )[1]
    assert facts == [Left(1, StopOutcome.TIMED_OUT), Arrived(2), Left(2, StopOutcome.TIMED_OUT)]
    # Last seen driving to stop 2 (never waiting there): a tap does not confirm stop 2.
    m = mission(arrived=(1, 2), left=(1,))
    driving = robot(last_seen_at=ago(60), last_index=1, last_wait_s=0)
    facts = run(driving, status(ROUTE, current_destination_index=2), m, TAPS_ON, ros=ros)[1]
    assert facts == [Left(2, StopOutcome.TIMED_OUT)]


def test_with_several_stops_passed_in_one_reading_taps_are_not_used() -> None:
    prev = robot(last_seen_at=ago(300), last_index=0, last_wait_s=0)
    ros = RosView(taps=(ago(200), ago(100)))
    facts = run(prev, status(ROUTE, current_destination_index=2), mission(), TAPS_ON, ros=ros)[1]
    assert facts == [
        Arrived(1),
        Left(1, StopOutcome.TIMED_OUT),
        Arrived(2),
        Left(2, StopOutcome.TIMED_OUT),
    ]


def test_a_tap_never_turns_a_collected_stop_into_anything_else() -> None:
    prev = robot(last_seen_at=ago(2), last_index=0, last_wait_s=40.0)
    facts = run(
        prev, status(ROUTE, current_destination_index=1), mission(arrived=(1,)), ros=RosView()
    )[1]
    assert facts == [Left(1, StopOutcome.CONFIRMED)]


AT_CHARGER: dict[str, Any] = {"x": -2.5, "y": 1.2}


@pytest.mark.parametrize(
    ("prev_state", "charging", "pct", "expected", "facts"),
    [
        pytest.param(RobotState.IDLE, True, 60.0, RobotState.CHARGING, [], id="flag: charging"),
        pytest.param(
            RobotState.CHARGING, False, 97.0, RobotState.IDLE, [ChargingDone(97.0)], id="done"
        ),
        pytest.param(
            RobotState.CHARGING,
            True,
            100.0,
            RobotState.IDLE,
            [ChargingDone(100.0)],
            id="charge-done level reached",
        ),
        pytest.param(
            RobotState.GOING_TO_CHARGE, False, 60.0, RobotState.IDLE, [], id="docked, not yet"
        ),
        pytest.param(
            RobotState.CHARGING, None, 60.4, RobotState.CHARGING, [], id="stale: heuristic"
        ),
    ],
)
def test_the_battery_state_charging_flag_decides_when_fresh_b3(
    prev_state: RobotState,
    charging: bool | None,
    pct: float,
    expected: RobotState,
    facts: list[Any],
) -> None:
    prev = robot(state=prev_state, battery_pct=60.0)
    curr = status(battery_percentage=pct, **AT_CHARGER)
    assert run(prev, curr, ros=RosView(charging=charging)) == (expected, facts)


def test_the_charging_flag_never_hides_a_mission_in_progress() -> None:
    curr = status(ROUTE, current_destination_index=0)
    state = run(robot(), curr, mission(), ros=RosView(charging=True))[0]
    assert state is RobotState.DELIVERING


def test_a_parking_trip_home_from_the_charger_is_returning_and_finishes_home() -> None:
    m = mission(MissionState.DISPATCHED, route=("DEPOT",), mission_type=MissionType.parking)
    on_the_way = status(("DEPOT",), x=-1.0, y=0.5, last_mission_type="parking")
    assert run(robot(), on_the_way, m) == (RobotState.RETURNING, [Confirmed()])
    home = status(("DEPOT",), occupied=False, last_mission_type="parking")
    prev = robot(state=RobotState.RETURNING, return_point=POINTS["DEPOT"])
    assert run(prev, home, mission(route=("DEPOT",), mission_type=MissionType.parking)) == (
        RobotState.IDLE,
        [Finished(), BackAtDepot()],
    )
