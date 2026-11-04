# Reference planner (`adapters/planner/reference.py`)

A pure function `plan(req: PlanRequest) -> PlanResponse`: no DB and no I/O, deterministic. It follows the paper (`docs/context/02-planning-algorithm.md`) closely enough to be a credible stand-in, and simply enough to finish in a day.

```
distance(a, b) = req.distances_m[a][b] if given else Euclidean on building x, y
idle = [r for r in robots if r.state == "idle"]
missions = []

for parcel_class in ("locked", "standard"):
    robots_c = [r for r in idle if (r.locked_compartments > 0)] if locked else idle
    parcels_c = parcels where requires_locked == (class == locked)

    # 1. preprocessing
    eligible = [p for p in parcels_c if in_window(p, planning_time)]     # empty windows = always
    capacity(r) = 1 if class == locked (one locked delivery per TR4 mission) else min(3, r.open_shelves)
    N = sum(capacity(r) for r in robots_c)
    if N >= len(eligible): pick robots by capacity desc until covered
    else: take all robots_c; eligible = oldest N by arrived_at

    # 2. clustering (greedy, deterministic)
    # group parcels by building first: same building = same stop (one shelf can hold one parcel, by default)
    # seed each cluster with the building farthest from the depot not yet taken,
    # then add the nearest remaining buildings while the robot's capacity allows
    # 3. TSP: for each cluster (≤ 3 stops) try all permutations, choose min depot→…→depot
    # 4. robot-route assignment
    robots sorted by (capacity, battery_pct) desc; routes by (n parcels, length) desc
    first route with capacity OK and energy_needed(route, r) <= available(r) (battery above e_min)
    energy_needed = consumption_moving_wh_min * (length / speed_mps / 60) + waiting reserve
    assign → MissionOut(stops with shelves top/middle/bottom or locked, + return stop)
    remove the robot from idle; if class == locked the TR4 is no longer available for standard

# 5. charging assignment
for r in remaining idle: if battery_pct <= energy.e_min_pct → ChargingOut(start, target=e_max_pct)
unassigned = parcels at depot not in any mission
```

Parameters that must be configurable on `Robot` (and sent in the request): `payload_parcels`, `parcels_per_shelf` (default 1), speed (paper 0.8 m/s), consumption (paper 1.4 / 1.0 Wh/min), and charging power (paper 512 W).

## Tests (`tests/adapters/planner/test_reference.py`)
- A locked parcel is assigned only to TR4, with exactly 1 stop.
- A TR3 never gets > 3 stops.
- The return stop is last.
- The TSP picks the shortest order (fixture with known geometry).
- Out-of-window parcels are not assigned.
- Capacity overflow keeps the oldest parcels.
- Low battery → charging start, no mission.
- Deterministic output for the same input.
