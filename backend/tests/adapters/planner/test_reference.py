"""Reference planner: each paper step, hand-checked instances, determinism, contract."""

import random
from datetime import timedelta

import pytest
from pydantic import ValidationError

from app.adapters.planner import reference
from app.adapters.planner.examples import (
    T0,
    example_request,
    parcel,
    request,
    robot,
)
from app.adapters.planner.export_schema import main as export_main
from app.adapters.planner.reference import Item, best_route, plan
from app.adapters.planner.schemas import (
    BuildingIn,
    EnergyIn,
    LimitsIn,
    PlanRequest,
    PlanResponse,
    TimeWindowIn,
)


def stops_of(resp: PlanResponse, robot_id: str) -> list[tuple[str, str | None, list[str]]]:
    (mission,) = [m for m in resp.missions if m.robot_id == robot_id]
    return [(s.building, s.shelf, s.parcel_ids) for s in mission.stops]


def assigned(resp: PlanResponse) -> set[str]:
    return {p for m in resp.missions for s in m.stops for p in s.parcel_ids}


# ---------- step 1: preprocessing ----------


def test_parcels_outside_their_time_window_are_not_planned() -> None:
    later = TimeWindowIn(start=T0 + timedelta(hours=2), end=T0 + timedelta(hours=4))
    now = TimeWindowIn(start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    resp = plan(
        request(
            [robot("r1")],
            [
                parcel("a", "B1", windows=[later]),
                parcel("b", "B2", windows=[now]),
                parcel("c", "B3"),
            ],
        )
    )
    assert assigned(resp) == {"b", "c"}
    assert resp.unassigned_parcel_ids == ["a"]


def test_a_window_ending_now_is_closed() -> None:
    ended = TimeWindowIn(start=T0 - timedelta(hours=2), end=T0)
    assert plan(request([robot("r1")], [parcel("a", "B1", windows=[ended])])).missions == []


def test_capacity_overflow_keeps_the_oldest_parcels() -> None:
    parcels = [parcel(f"p{i}", f"B{i}", minutes_ago=10 * i) for i in range(1, 6)]
    resp = plan(request([robot("r1")], parcels))  # one TR3: 3 stops for 5 parcels
    assert assigned(resp) == {"p3", "p4", "p5"}  # the three oldest
    assert resp.unassigned_parcel_ids == ["p1", "p2"]


def test_only_as_many_robots_as_needed_are_used() -> None:
    resp = plan(request([robot("r1"), robot("r2"), robot("r3")], [parcel("a", "B1")]))
    assert [m.robot_id for m in resp.missions] == ["r1"]


def test_the_fullest_robot_is_picked_first() -> None:
    resp = plan(request([robot("low", battery=50), robot("high", battery=95)], [parcel("a", "B1")]))
    assert [m.robot_id for m in resp.missions] == ["high"]


def test_non_idle_robots_get_nothing() -> None:
    busy = robot("r1", state="delivering")
    resp = plan(request([busy], [parcel("a", "B1")]))
    assert resp.missions == [] and resp.charging == []


# ---------- shelves ----------


def test_one_parcel_per_shelf_by_default_even_for_the_same_building() -> None:
    resp = plan(request([robot("r1")], [parcel("a", "B1"), parcel("b", "B1", minutes_ago=20)]))
    stops = stops_of(resp, "r1")
    assert [(b, s) for b, s, _ in stops] == [("B1", "top"), ("B1", "middle"), ("DEPOT", None)]


def test_parcels_for_one_building_share_a_shelf_when_allowed() -> None:
    limits = LimitsIn(
        parcels_per_shelf=2, route_factor=1.3, stop_wait_s=120, battery_reserve_pct=20
    )
    resp = plan(
        request(
            [robot("r1")], [parcel("a", "B1"), parcel("b", "B1", minutes_ago=20)], limits=limits
        )
    )
    assert stops_of(resp, "r1")[0] == ("B1", "top", ["a", "b"])  # oldest first


def test_a_parcel_too_heavy_for_a_tr3_shelf_is_not_planned() -> None:
    resp = plan(request([robot("r1")], [parcel("heavy", "B1", weight=12)]))
    assert resp.missions == [] and resp.unassigned_parcel_ids == ["heavy"]


# ---------- step 2: clustering ----------


def test_clusters_seed_with_the_farthest_stop_and_grow_by_nearest() -> None:
    parcels = [parcel(f"p{b}", b) for b in ("B1", "B2", "B3", "B4")]
    resp = plan(request([robot("r1"), robot("r2", battery=80)], parcels))
    # B3 is farthest from the depot; B2 is nearest to it, then B4 (closer to B2 than B1 is).
    assert {b for b, _, _ in stops_of(resp, "r1")} == {"B3", "B2", "B4", "DEPOT"}
    assert [b for b, _, _ in stops_of(resp, "r2")] == ["B1", "DEPOT"]


# ---------- step 3: TSP ----------


def test_tsp_picks_the_shortest_order() -> None:
    # A line: depot (0,0) — X (10,0) — Y (20,0) — Z (30,0). Any order but X,Y,Z is longer...
    # except the reverse Z,Y,X, which is just as short: the tie goes to the smaller keys first.
    line = [
        BuildingIn(id=n, name=n, destination=n, x=x, y=0.0, allowed_models=["TR3", "TR4"])
        for n, x in (("Z", 30.0), ("X", 10.0), ("Y", 20.0))
    ]
    req = request([robot("r1")], [], buildings=line)
    geo = reference._Geometry(req)
    items = [Item(b, (f"p{b}",), T0, 1.0) for b in ("Z", "X", "Y")]

    route = best_route(items, geo)

    assert [i.building for i in route.items] == ["X", "Y", "Z"]
    assert route.length_m == pytest.approx(60.0)


def test_tsp_on_a_square_avoids_crossing() -> None:
    square = [
        BuildingIn(id=n, name=n, destination=n, x=x, y=y, allowed_models=["TR3"])
        for n, x, y in (("A", 10, 0), ("B", 10, 10), ("C", 0, 10))
    ]
    req = request([robot("r1")], [], buildings=square)
    route = best_route([Item(b, (b,), T0, 1.0) for b in ("B", "C", "A")], reference._Geometry(req))
    assert route.length_m == pytest.approx(40.0)  # the perimeter, not a diagonal


# ---------- step 4: robot-route assignment ----------


def test_locked_parcels_go_only_to_a_tr4_with_exactly_one_locked_stop() -> None:
    resp = plan(
        request(
            [robot("tr3"), robot("tr4", "TR4")],
            [parcel("lock1", "B1", locked=True), parcel("lock2", "B2", locked=True)],
        )
    )
    (mission,) = resp.missions
    assert mission.robot_id == "tr4"
    assert [(s.building, s.shelf, s.is_return) for s in mission.stops] == [
        (mission.stops[0].building, "locked", False),
        ("DEPOT", None, True),
    ]
    assert len(assigned(resp)) == 1  # one locked delivery per TR4 mission


def test_without_a_tr4_locked_parcels_wait() -> None:
    resp = plan(request([robot("tr3")], [parcel("lock", "B1", locked=True)]))
    assert resp.missions == [] and resp.unassigned_parcel_ids == ["lock"]


def test_a_locked_stop_serves_one_customer() -> None:
    limits = LimitsIn(
        parcels_per_shelf=2, route_factor=1.3, stop_wait_s=120, battery_reserve_pct=20
    )
    resp = plan(
        request(
            [robot("tr4", "TR4")],
            [
                parcel("a", "B1", locked=True, customer="anna"),
                parcel("b", "B1", locked=True, customer="bruno"),
            ],
            limits=limits,
        )
    )
    (mission,) = resp.missions
    assert len(mission.stops[0].parcel_ids) == 1


def test_a_tr4_does_standard_deliveries_only_with_its_open_shelf_enabled() -> None:
    no_shelf = plan(request([robot("tr4", "TR4")], [parcel("a", "B1")]))
    assert no_shelf.missions == []
    with_shelf = plan(request([robot("tr4", "TR4", open_shelves=1)], [parcel("a", "B1")]))
    assert stops_of(with_shelf, "tr4") == [("B1", "top", ["a"]), ("DEPOT", None, [])]


def test_a_tr3_never_gets_more_than_three_stops_and_returns_last() -> None:
    parcels = [parcel(f"p{i}", f"B{i % 5 + 1}", minutes_ago=i) for i in range(8)]
    resp = plan(request([robot("r1"), robot("r2"), robot("r3")], parcels))
    for mission in resp.missions:
        assert len(mission.stops) <= 4
        assert mission.stops[-1].is_return and mission.stops[-1].building == "DEPOT"
        assert all(not s.is_return for s in mission.stops[:-1])
        assert [s.shelf for s in mission.stops[:-1]] == ["top", "middle", "bottom"][
            : len(mission.stops) - 1
        ]


def test_a_route_the_battery_cannot_cover_is_not_assigned() -> None:
    # 22 % with a 20 % floor leaves 11.5 Wh; B3 and back needs ~6 Wh moving + 2 Wh waiting.
    near = plan(request([robot("r1", battery=22)], [parcel("a", "B3")]))
    assert assigned(near) == {"a"}
    # 21 % leaves 5.8 Wh: not enough.
    short = plan(request([robot("r1", battery=21)], [parcel("a", "B3")]))
    assert short.missions == []


def test_a_building_closed_to_the_model_is_not_served_b5() -> None:
    tr4_only = [
        BuildingIn(
            id="B1", name="B1", destination="B1_ENTRANCE", x=38.2, y=10.4, allowed_models=["TR4"]
        )
    ]
    resp = plan(request([robot("r1")], [parcel("a", "B1")], buildings=tr4_only))
    assert resp.missions == []


def test_the_locked_pass_takes_the_tr4_before_the_standard_pass() -> None:
    resp = plan(
        request(
            [robot("tr4", "TR4", open_shelves=1)],
            [parcel("lock", "B1", locked=True), parcel("open", "B2")],
        )
    )
    assert assigned(resp) == {"lock"}


# ---------- step 5: charging ----------


def test_idle_robots_at_or_below_e_min_charge_to_e_max() -> None:
    energy = EnergyIn(level=2, e_min_pct=10, e_max_pct=85)
    resp = plan(
        request(
            [
                robot("flat", battery=10),
                robot("ok", battery=11),
                robot("busy", battery=5, state="charging"),
            ],
            [],
            energy=energy,
        )
    )
    assert [(c.robot_id, c.action, c.target_pct) for c in resp.charging] == [("flat", "start", 85)]


def test_a_robot_given_a_mission_is_not_also_sent_to_charge() -> None:
    energy = EnergyIn(level=1, e_min_pct=5, e_max_pct=75)
    limits = LimitsIn(parcels_per_shelf=1, route_factor=1.3, stop_wait_s=120, battery_reserve_pct=0)
    resp = plan(
        request([robot("r1", battery=5)], [parcel("a", "B1")], energy=energy, limits=limits)
    )
    assert resp.missions == [] or resp.charging == []


# ---------- hand-checked example, determinism, contract ----------


def test_the_published_example_plan() -> None:
    resp = plan(example_request())
    assert stops_of(resp, "tr3-1") == [
        ("B3", "top", ["p-3"]),
        ("B2", "middle", ["p-2"]),
        ("B4", "bottom", ["p-4"]),
        ("DEPOT", None, []),
    ]
    assert stops_of(resp, "tr3-2") == [("B1", "top", ["p-1"]), ("DEPOT", None, [])]
    assert [(c.robot_id, c.target_pct) for c in resp.charging] == [("tr4-1", 100)]
    assert resp.unassigned_parcel_ids == ["p-5", "p-6"]  # later window; TR4 too low to go


def test_the_same_situation_always_gives_the_same_plan() -> None:
    req = example_request()
    rng = random.Random(7)  # noqa: S311  # a shuffle, not a secret
    shuffled = req.model_copy(
        update={
            "robots": rng.sample(req.robots, len(req.robots)),
            "parcels": rng.sample(req.parcels, len(req.parcels)),
            "buildings": rng.sample(req.buildings, len(req.buildings)),
        }
    )
    assert plan(req) == plan(req) == plan(shuffled)


def test_requests_are_strict_and_responses_tolerant() -> None:
    data = example_request().model_dump(mode="json")
    with pytest.raises(ValidationError):
        PlanRequest.model_validate(data | {"surprise": 1})
    resp = PlanResponse.model_validate(
        {"contract_version": "0.1", "missions": [], "diagnostics": {"x": 1}}
    )
    assert resp.missions == []


def test_the_exported_contract_files_are_up_to_date() -> None:
    assert export_main(["--check"]) == 0, "run: uv run python -m app.adapters.planner.export_schema"
