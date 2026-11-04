# Telemetry worker

`backend/app/workers/telemetry.py`: one asyncio task per robot.

## Sources
- **Polling** (always available): `gateway.get_status()` every `TELEMETRY_POLL_SECONDS`.
- **rosbridge** (`ROBOT_MODE=lan` and `ROSBRIDGE_ENABLED`): roslibpy client in a thread, **subscribe only**:
  - `/<ns>/pose`: position (≤ 5 Hz, throttle)
  - `/<ns>/odom`: speed = hypot(twist.linear.x, twist.linear.y)
  - `/<ns>/battery_state`: percentage, power_supply_status (charging)
  - `/<ns>/input_at_waypoint/remaining_time`: wait countdown
  - `/<ns>/input_at_waypoint/input`: the customer tapped "go" (sets `confirmed_flag` for the current stop, B8)
  - `/<ns>/plan`: current route polyline (for the map)

  With rosbridge connected, polling continues at a slower 10 s rate as a consistency check. If rosbridge drops, polling goes back to normal speed.

## State diff → events
Keep the previous `RobotStatus` in memory (plus the last persisted state in the DB, for restarts). On each new reading:

| Condition | Event |
|---|---|
| No reading for `TELEMETRY_OFFLINE_AFTER_SECONDS` | `RobotOffline` (once) |
| `healthy` becomes false | `RobotError(message)` |
| `wait_remaining_time` goes 0 → > 0 at index i (not the last) | `RobotArrivedAtStop(mission_id, stop_seq=i)` |
| `current_destination_index` increases from i (a delivery stop) | `RobotLeftStop(stop_seq=i, outcome=classify_stop_outcome(...))` |
| Mission active and the robot reached the last destination (`occupied` false, index == last, no wait) | `MissionFinished` |
| `last_mission_aborted` becomes true | `MissionAborted` |
| battery < e_min(current level), not charging and not on a mission | `BatteryLow` (once per crossing) |
| charging ends (status/percentage ≥ e_max or undock) | `ChargingCompleted` |

The exact semantics of `occupied` and the index on the real robot must be verified in week 5 (B8). Keep **all** interpretation in one pure function `interpret(prev, curr, ctx) -> list[Event]` with table-driven unit tests, so the fix is in one place.

## `classify_stop_outcome` (B8 heuristic)
```
CONFIRMED  if the input_at_waypoint/input message was seen for this stop
CONFIRMED  elif the last wait_remaining_time seen before leaving was > 1.0 s   (left early → someone tapped)
TIMED_OUT  otherwise
```
`RobotLeftStop` handler: CONFIRMED → parcels `DELIVERED`, access code expired, "delivered" notification. TIMED_OUT → parcels stay on the robot (marked `FAILED` when the mission finishes, then back to `AT_DEPOT`).

## Persistence
- Update the `robots` row (state, battery, x, y, yaw, speed, last_seen_at) at most every 2 s.
- `robot_samples`: one row every 10 s per robot (downsampled), kept for 30 days.
- Publish `robot.updated` SSE through outbox/NOTIFY at most 1/s per robot.
