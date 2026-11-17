"""A small, fixed planning situation on the demo campus map: the example sent to the planner's
author with the schema, and a fixture for the tests."""

from datetime import UTC, datetime, timedelta

from app.adapters.planner.schemas import (
    BuildingIn,
    DepotIn,
    EnergyIn,
    LimitsIn,
    ParcelIn,
    PlanRequest,
    RobotIn,
    TimeWindowIn,
)

T0 = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def robot(rid: str, model: str = "TR3", *, battery: float = 90.0, **kw: object) -> RobotIn:
    base: dict[str, object] = {
        "id": rid,
        "name": rid,
        "model": model,
        "state": "idle",
        "battery_pct": battery,
        "battery_capacity_wh": 576,
        "open_shelves": 3 if model == "TR3" else 0,
        "locked_compartments": 0 if model == "TR3" else 1,
        "max_shelf_kg": 10 if model == "TR3" else 30,
        "speed_mps": 0.8,
        "consumption_moving_wh_min": 1.4,
        "consumption_waiting_wh_min": 1.0,
        "charging_power_w": 512,
        "return_destination": "DEPOT",
        "x": 0.0,
        "y": 0.0,
    }
    return RobotIn.model_validate(base | kw)


BUILDINGS = [
    BuildingIn(
        id="B1",
        name="B1 - Lecture halls",
        destination="B1_ENTRANCE",
        x=38.2,
        y=10.4,
        allowed_models=["TR3", "TR4"],
    ),
    BuildingIn(
        id="B2",
        name="B2 - Library",
        destination="B2_ENTRANCE",
        x=70.5,
        y=28.9,
        allowed_models=["TR3", "TR4"],
    ),
    BuildingIn(
        id="B3",
        name="B3 - Laboratories",
        destination="B3_ENTRANCE",
        x=93.1,
        y=16.0,
        allowed_models=["TR3", "TR4"],
    ),
    BuildingIn(
        id="B4",
        name="B4 - Residence hall",
        destination="B4_ENTRANCE",
        x=58.7,
        y=61.3,
        allowed_models=["TR3", "TR4"],
    ),
    BuildingIn(
        id="B5",
        name="B5 - Administration",
        destination="B5_SIDE_DOOR",
        x=17.0,
        y=47.5,
        allowed_models=["TR3", "TR4"],
    ),
]


def parcel(
    pid: str,
    building: str,
    *,
    minutes_ago: int = 30,
    locked: bool = False,
    customer: str | None = None,
    windows: list[TimeWindowIn] | None = None,
    weight: float = 2.0,
) -> ParcelIn:
    return ParcelIn(
        id=pid,
        customer_id=customer or f"c-{pid}",
        building=building,
        requires_locked=locked,
        weight_kg=weight,
        arrived_at=T0 - timedelta(minutes=minutes_ago),
        time_windows=windows or [],
    )


def request(robots: list[RobotIn], parcels: list[ParcelIn], **kw: object) -> PlanRequest:
    base: dict[str, object] = {
        "planning_time": T0,
        "triggers": ["ParcelsArrived"],
        "energy": EnergyIn(level=4, e_min_pct=20, e_max_pct=100),
        "limits": LimitsIn(
            parcels_per_shelf=1, route_factor=1.3, stop_wait_s=120, battery_reserve_pct=20
        ),
        "depot": DepotIn(destination="DEPOT", x=0.0, y=0.0),
        "robots": robots,
        "parcels": parcels,
        "buildings": BUILDINGS,
    }
    return PlanRequest.model_validate(base | kw)


def example_request() -> PlanRequest:
    """Two TR3 + one TR4, five standard parcels (one outside its window) and a locked one."""
    window_now = TimeWindowIn(start=T0 - timedelta(hours=1), end=T0 + timedelta(hours=1))
    window_later = TimeWindowIn(start=T0 + timedelta(hours=3), end=T0 + timedelta(hours=5))
    return request(
        [robot("tr3-1"), robot("tr3-2", battery=70), robot("tr4-1", "TR4", battery=15)],
        [
            parcel("p-1", "B1", minutes_ago=50, windows=[window_now]),
            parcel("p-2", "B2", minutes_ago=40),
            parcel("p-3", "B3", minutes_ago=30),
            parcel("p-4", "B4", minutes_ago=20),
            parcel("p-5", "B5", minutes_ago=10, windows=[window_later]),
            parcel("p-6", "B2", minutes_ago=5, locked=True),
        ],
    )
