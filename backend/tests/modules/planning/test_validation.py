"""validate_mission(): one test per rule (robot-integration/reference/missions.md)."""

from dataclasses import replace
from typing import Any

import pytest

from app.adapters.robots.base import Destination, RobotStatus
from app.modules.fleet.schemas import RobotState, Shelf
from app.modules.planning.validation import (
    Limits,
    MissionPlan,
    ParcelFacts,
    RobotFacts,
    StopFacts,
    payload_destinations,
    validate_mission,
)

DEPOT = Destination(x=0, y=0, yaw=0, name="DEPOT")
CHARGER = Destination(x=-2.5, y=1.2, yaw=3.14, name="CHARGER_1")
B1 = Destination(x=38.2, y=10.4, yaw=1.57, name="B1_ENTRANCE")
B2 = Destination(x=70.5, y=28.9, yaw=0.7, name="B2_ENTRANCE")
B3 = Destination(x=93.1, y=16.0, yaw=0.0, name="B3_ENTRANCE")
B4 = Destination(x=58.7, y=61.3, yaw=-1.57, name="B4_ENTRANCE")
BOTH = frozenset({"TR3", "TR4"})
LIMITS = Limits(charge_via_parking=True)  # as on the fake robots

# The manual's full idle status (docs/context/03-robots.md §4).
MANUAL_STATUS: dict[str, Any] = {
    "current_mission_destinations": [],
    "x": 0.0,
    "y": 0.0,
    "yaw": 0.0,
    "battery_percentage": 95.0,
    "current_destination_index": 0,
    "wait_remaining_time": 0,
    "loop_mission": False,
    "last_mission_type": "",
    "last_mission_aborted": False,
    "occupied": False,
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

TR3 = RobotFacts("tr3-1", "TR3", RobotState.IDLE, 3, 0, 576, "DEPOT", "CHARGER_1", (0.0, 0.0))
TR4 = RobotFacts("tr4-1", "TR4", RobotState.IDLE, 1, 1, 576, "DEPOT", "CHARGER_3", (0.0, 0.0))


def status(**changes: Any) -> RobotStatus:
    return RobotStatus.model_validate(MANUAL_STATUS | changes)


def parcel(n: int, *, customer: str = "c1", locked: bool = False, kg: float = 2) -> ParcelFacts:
    return ParcelFacts(f"p{n}", customer, locked, kg)


def stop(dest: Destination, shelf: Shelf | None, *parcels: ParcelFacts, **kw: Any) -> StopFacts:
    return StopFacts(dest, shelf, allowed_models=kw.pop("allowed", BOTH), parcels=parcels, **kw)


RETURN = StopFacts(DEPOT, None, is_return=True)


def tr3_plan(*stops: StopFacts, **kw: Any) -> MissionPlan:
    return MissionPlan("delivery", [*stops, RETURN], **kw)


GOOD_TR3 = tr3_plan(
    stop(B1, Shelf.top, parcel(1)),
    stop(B2, Shelf.middle, parcel(2)),
    stop(B3, Shelf.bottom, parcel(3)),
)
GOOD_TR4 = MissionPlan(
    "delivery",
    [stop(B2, Shelf.locked, parcel(1, locked=True), parcel(2, locked=True)), RETURN],
    has_access_code=True,
)
GOOD_PARKING = MissionPlan("parking", [StopFacts(CHARGER, None)])


def codes(
    robot: RobotFacts, plan: MissionPlan, st: RobotStatus | None = None, **lim: Any
) -> set[str]:
    limits = replace(LIMITS, **lim) if lim else LIMITS
    return {p.code for p in validate_mission(robot, st or status(), plan, limits)}


def test_valid_missions_pass() -> None:
    assert codes(TR3, GOOD_TR3) == set()
    assert codes(TR4, GOOD_TR4, parcels_per_shelf=2) == set()
    assert codes(TR3, GOOD_PARKING) == set()


def test_payload_is_the_stops_in_order_ending_at_the_return_point() -> None:
    assert [d.name for d in payload_destinations(GOOD_TR3)] == [
        "B1_ENTRANCE",
        "B2_ENTRANCE",
        "B3_ENTRANCE",
        "DEPOT",
    ]


# ---------- rule 1: robot idle, online, not busy, healthy ----------


@pytest.mark.parametrize("state", [s for s in RobotState if s is not RobotState.IDLE])
def test_rule1_robot_must_be_idle(state: RobotState) -> None:
    assert "robot_not_idle" in codes(replace(TR3, state=state), GOOD_TR3)


def test_rule1_robot_must_be_online() -> None:
    problems = validate_mission(TR3, None, GOOD_TR3, LIMITS)
    assert "robot_offline" in {p.code for p in problems}


@pytest.mark.parametrize(
    "flag",
    [
        {"occupied": True},
        {"paused": True},
        {"loop_mission": True},
        {"wait_remaining_time": 12.5},  # waiting at a stop, whatever `occupied` says (B8)
        {  # a mission that is not at its last destination and was not aborted
            "current_mission_destinations": [B1.model_dump(), DEPOT.model_dump()],
            "current_destination_index": 0,
        },
    ],
)
def test_rule1_robot_must_not_be_busy_by_any_signal(flag: dict[str, Any]) -> None:
    assert "robot_busy" in codes(TR3, GOOD_TR3, status(**flag))


def test_rule1_a_finished_or_aborted_mission_is_not_busy() -> None:
    route = [B1.model_dump(), DEPOT.model_dump()]
    finished = status(current_mission_destinations=route, current_destination_index=1)
    aborted = status(
        current_mission_destinations=route, current_destination_index=0, last_mission_aborted=True
    )
    assert codes(TR3, GOOD_TR3, finished) == set()
    assert codes(TR3, GOOD_TR3, aborted) == set()


@pytest.mark.parametrize("missing", ["occupied", "navigation_is_fine", "paused", "error_message"])
def test_rule1_an_incomplete_status_is_never_trusted(missing: str) -> None:
    partial = RobotStatus.model_validate({k: v for k, v in MANUAL_STATUS.items() if k != missing})
    assert "robot_status_incomplete" in codes(TR3, GOOD_TR3, partial)


def test_rule1_nan_values_are_refused_when_reading_the_status() -> None:
    with pytest.raises(ValueError):
        RobotStatus.model_validate(MANUAL_STATUS | {"battery_percentage": float("nan")})


@pytest.mark.parametrize(
    "flag", [{"navigation_is_fine": False}, {"odom_received": False}, {"error_message": "Lidar"}]
)
def test_rule1_robot_must_be_healthy(flag: dict[str, Any]) -> None:
    assert "robot_unhealthy" in codes(TR3, GOOD_TR3, status(**flag))


# ---------- rule 2: number of stops ----------


def test_rule2_a_delivery_needs_stops() -> None:
    assert "no_stops" in codes(TR3, MissionPlan("delivery", []))
    assert "no_stops" in codes(TR3, MissionPlan("delivery", [RETURN]))


def test_rule2_at_most_three_stops_on_a_tr3() -> None:
    four = tr3_plan(
        stop(B1, Shelf.top, parcel(1)),
        stop(B2, Shelf.middle, parcel(2)),
        stop(B3, Shelf.bottom, parcel(3)),
        stop(B4, None, parcel(4)),
    )
    assert "too_many_stops" in codes(TR3, four)


def test_rule2_a_two_shelf_tr3_takes_two_stops() -> None:
    assert "too_many_stops" in codes(replace(TR3, open_shelves=2), GOOD_TR3)


def test_rule2_a_tr4_locked_mission_has_exactly_one_stop() -> None:
    two = MissionPlan(
        "delivery",
        [
            stop(B1, Shelf.locked, parcel(1, locked=True)),
            stop(B2, Shelf.locked, parcel(2, locked=True)),
            RETURN,
        ],
        has_access_code=True,
    )
    assert "too_many_stops" in codes(TR4, two)


def test_rule2_tr4_open_shelf_only_when_enabled_b4() -> None:
    open_stop = tr3_plan(stop(B1, Shelf.top, parcel(1)))
    assert "tr4_open_shelf_disabled" in codes(TR4, open_stop)
    assert codes(TR4, open_stop, tr4_open_shelf_enabled=True) == set()
    two = tr3_plan(stop(B1, Shelf.top, parcel(1)), stop(B2, Shelf.top, parcel(2)))
    assert "too_many_stops" in codes(TR4, two, tr4_open_shelf_enabled=True)


# ---------- rule 3: shelf capacity, weight, order ----------


def test_rule3_one_parcel_per_shelf_by_default() -> None:
    crowded = tr3_plan(stop(B1, Shelf.top, parcel(1), parcel(2)))
    assert "too_many_parcels_on_shelf" in codes(TR3, crowded)
    assert "too_many_parcels_on_shelf" not in codes(TR3, crowded, parcels_per_shelf=2)


def test_rule3_shelf_weight_limit_per_model() -> None:
    heavy = tr3_plan(stop(B1, Shelf.top, parcel(1, kg=10.5)))
    assert "shelf_overweight" in codes(TR3, heavy)
    ok_tr4 = MissionPlan(
        "delivery",
        [stop(B1, Shelf.locked, parcel(1, locked=True, kg=25)), RETURN],
        has_access_code=True,
    )
    assert "shelf_overweight" not in codes(TR4, ok_tr4)
    too_heavy_tr4 = MissionPlan(
        "delivery",
        [stop(B1, Shelf.locked, parcel(1, locked=True, kg=31)), RETURN],
        has_access_code=True,
    )
    assert "shelf_overweight" in codes(TR4, too_heavy_tr4)


def test_rule3_tr3_shelves_follow_the_manual_order() -> None:
    swapped = tr3_plan(stop(B1, Shelf.middle, parcel(1)), stop(B2, Shelf.top, parcel(2)))
    problems = validate_mission(TR3, status(), swapped, LIMITS)
    assert [(p.code, p.stop_seq) for p in problems] == [("wrong_shelf", 1), ("wrong_shelf", 2)]


def test_rule3_parcels_must_be_at_the_depot_and_on_no_other_mission() -> None:
    away = ParcelFacts("p9", "c1", False, 1, loadable=False)
    taken = ParcelFacts("p8", "c1", False, 1, on_other_active_mission=True)
    assert "parcel_not_at_depot" in codes(TR3, tr3_plan(stop(B1, Shelf.top, away)))
    assert "parcel_on_other_mission" in codes(TR3, tr3_plan(stop(B1, Shelf.top, taken)))


def test_rule3_a_delivery_stop_carries_parcels() -> None:
    assert "empty_stop" in codes(TR3, tr3_plan(stop(B1, Shelf.top)))


# ---------- rule 4: locked parcels only in a locked compartment ----------


def test_rule4_locked_parcels_never_on_a_tr3() -> None:
    plan = tr3_plan(stop(B1, Shelf.top, parcel(1, locked=True)))
    assert {"locked_parcel_on_open_robot", "locked_parcel_on_open_shelf"} <= codes(TR3, plan)


def test_rule4_locked_parcels_never_on_a_tr4_open_shelf() -> None:
    plan = tr3_plan(stop(B1, Shelf.top, parcel(1, locked=True)))
    assert "locked_parcel_on_open_shelf" in codes(TR4, plan, tr4_open_shelf_enabled=True)


def test_rule4_a_tr4_without_a_compartment_cannot_take_locked_parcels() -> None:
    assert "locked_parcel_on_open_robot" in codes(
        replace(TR4, locked_compartments=0), GOOD_TR4, parcels_per_shelf=2
    )


# ---------- rule 5: one customer per locked stop, with an access code ----------


def test_rule5_a_locked_stop_serves_one_customer() -> None:
    mixed = MissionPlan(
        "delivery",
        [
            stop(B2, Shelf.locked, parcel(1, locked=True), parcel(2, customer="c2", locked=True)),
            RETURN,
        ],
        has_access_code=True,
    )
    assert "locked_stop_multi_customer" in codes(TR4, mixed, parcels_per_shelf=2)


def test_rule5_a_locked_delivery_needs_an_access_code() -> None:
    assert "access_code_missing" in codes(
        TR4, replace(GOOD_TR4, has_access_code=False), parcels_per_shelf=2
    )


def test_rule5_codes_only_on_locked_deliveries() -> None:
    assert "access_code_mismatch" in codes(TR3, replace(GOOD_TR3, has_access_code=True))
    assert "access_code_mismatch" in codes(TR3, replace(GOOD_PARKING, has_access_code=True))


# ---------- rule 6: return point ----------


def test_rule6_the_last_destination_is_the_return_point() -> None:
    no_return = MissionPlan("delivery", [stop(B1, Shelf.top, parcel(1)), stop(B2, None, parcel(2))])
    assert "wrong_return_point" in codes(TR3, no_return)
    elsewhere = MissionPlan(
        "delivery", [stop(B1, Shelf.top, parcel(1)), StopFacts(B4, None, is_return=True)]
    )
    assert "wrong_return_point" in codes(TR3, elsewhere)


def test_rule6_charging_real_robots_waits_for_b3() -> None:
    blocked = replace(LIMITS, charge_via_parking=False)
    problems = validate_mission(TR3, status(), GOOD_PARKING, blocked)
    assert [p.code for p in problems] == ["charge_not_confirmed"]


def test_rule6_destinations_gone_from_the_map_are_refused() -> None:
    stale = tr3_plan(stop(B1, Shelf.top, parcel(1), stale=True))
    assert [p.code for p in validate_mission(TR3, status(), stale, LIMITS)] == ["destination_stale"]


def test_rule6_parking_goes_to_the_robots_own_charger_or_home() -> None:
    other = MissionPlan("parking", [StopFacts(B1, None)])
    assert "wrong_charging_destination" in codes(TR3, other)
    home = MissionPlan("parking", [StopFacts(DEPOT, None)])
    assert codes(TR3, home) == set()  # back from the charger
    assert "wrong_charging_destination" in codes(TR4, GOOD_PARKING)  # another robot's charger
    both = MissionPlan("parking", [StopFacts(CHARGER, None), StopFacts(DEPOT, None)])
    assert "wrong_charging_destination" in codes(TR3, both)
    loaded = MissionPlan("parking", [StopFacts(CHARGER, None, parcels=[parcel(1)])])
    assert "parcels_on_parking" in codes(TR3, loaded)


# ---------- rule 7: destination allowed for the model (B5) ----------


def test_rule7_destination_must_allow_the_model() -> None:
    tr4_only = tr3_plan(stop(B1, Shelf.top, parcel(1), allowed=frozenset({"TR4"})))
    assert "destination_not_allowed" in codes(TR3, tr4_only)


def test_rule7_delivery_stops_must_be_building_destinations() -> None:
    unmapped = tr3_plan(stop(B1, Shelf.top, parcel(1), allowed=None))
    assert "unmapped_destination" in codes(TR3, unmapped)


# ---------- rule 8: battery ----------


def test_rule8_battery_must_cover_the_route_plus_the_reserve() -> None:
    # Route ≈ 2 x 97 m x 1.3 / 0.8 m/s ≈ 5.3 min → 7 Wh moving + 6 Wh waiting (3 x 2 min)
    # + 20 % reserve of 576 Wh (115 Wh) ≈ 128 Wh ≈ 22 %.
    assert "battery_too_low" not in codes(TR3, GOOD_TR3, status(battery_percentage=25))
    assert "battery_too_low" in codes(TR3, GOOD_TR3, status(battery_percentage=20))


def test_rule8_the_route_starts_where_the_robot_is() -> None:
    far = status(battery_percentage=23, x=-500, y=-500)
    assert "battery_too_low" in codes(TR3, GOOD_TR3, far)


def test_rule1_a_delivery_starts_at_the_depot_where_parcels_are_loaded() -> None:
    elsewhere = status(x=20.0, y=5.0)  # stopped on campus, or still driving back (B8)
    assert "robot_not_at_depot" in codes(TR3, GOOD_TR3, elsewhere)
    assert "robot_not_at_depot" not in codes(TR3, GOOD_TR3, status(x=0.5, y=0.5))
    assert "robot_not_at_depot" not in codes(TR3, GOOD_PARKING, elsewhere)  # charging is fine


def test_rule8_parking_to_charge_is_never_blocked_by_a_low_battery() -> None:
    assert codes(TR3, GOOD_PARKING, status(battery_percentage=3)) == set()


# ---------- rule 9: loop_mission ----------


def test_rule9_loop_mission_is_always_refused() -> None:
    assert "loop_mission" in codes(TR3, replace(GOOD_TR3, loop_mission=True))
    assert "loop_mission" in codes(TR3, replace(GOOD_PARKING, loop_mission=True))


def test_every_problem_is_reported_not_just_the_first() -> None:
    bad = tr3_plan(stop(B1, Shelf.middle, parcel(1, locked=True), parcel(2), allowed=None))
    problems = codes(replace(TR3, state=RobotState.CHARGING), bad, status(occupied=True))
    assert {
        "robot_not_idle",
        "robot_busy",
        "wrong_shelf",
        "too_many_parcels_on_shelf",
        "locked_parcel_on_open_robot",
        "unmapped_destination",
    } <= problems
