# Missions: from planned stops to `execute_mission`

## Building the Tactile destinations list
Input: an internal `Mission` with ordered `MissionStop`s, each with a building → `RobotDestination` (x, y, yaw, name) and parcels.
```
destinations = [stop.destination for stop in delivery_stops] + [depot_return_destination]
mission_type = "delivery"
```
- Stop *i* (0-based) uses shelf `["top", "middle", "bottom"][i]` on TR3. Store the shelf on `MissionStop.shelf`; the courier/depot staff loads parcels accordingly. The admin and depot views show the "load list" per robot.
- **TR4**:
  - A mission with locked parcels has **exactly one** delivery stop. Shelf = `locked`, and one access code per mission.
  - TR4 open-shelf use (1 open shelf) is allowed for one standard stop when no locked parcels are on board (configurable; default off until B4 is clear).
- Return destination = the robot's depot/parking destination (config `depot_destination`, usually a destination near the charging base).

## `validate_mission(robot, mission) -> list[ValidationError]`
Reject (do not dispatch) when any of these is true:
1. The robot is not `IDLE`, is not online, or is not healthy.
2. The number of delivery stops is 0, or more than `min(3, robot.open_shelves)` on TR3.
3. Parcels per stop exceed shelf capacity (paper: 1 parcel per shelf; configurable `parcels_per_shelf`, default 1). Total weight per shelf exceeds the manual's limit (TR3 10 kg, TR4 30 kg) when weights are known.
4. Any `requires_locked` parcel is on a robot without a locked compartment.
5. A TR4 locked mission has more than one stop, or the stop's parcels belong to more than one customer.
6. The last destination is not the robot's return destination.
7. A destination is not allowed for the robot (B5: `allowed_models` on the building/destination).
8. The battery is below the energy needed for the route plus a reserve (`e_min` of the current level), using the paper's linear model.
9. `loop_mission` would be true (it never is; assert it).

On rejection: the `PlanningRun` gets the errors, the parcels stay `AT_DEPOT`, and an admin notification is created. Never "fix" a plan silently.

## Dispatch sequence (worker)
1. Mission `PLANNED` → validate → `execute_mission` (with the access code for TR4).
2. 2xx → Mission `DISPATCHED`, Robot `DELIVERING`, emit `MissionStarted`. The parcels go `OUT_FOR_DELIVERY`, and the customers are notified with the code if locked.
3. Error → Mission `ABORTED` (reason `dispatch_failed`), parcels back to `AT_DEPOT`, robot health checked, orchestrator re-triggered once.
4. The telemetry worker confirms the start (`occupied` true or index/destinations match). If the robot doesn't confirm within 20 s, the dispatch is marked as suspicious (admin alert, no automatic resend).

## Stopping
Admin `POST /admin/robots/{id}/stop` → `stop_mission` → the mission becomes `ABORTED` when telemetry sees it.
Parcels not yet confirmed delivered → `FAILED` → `AT_DEPOT` (D18).
