# Fake robot server (`fake-robot/`)

A small FastAPI app that behaves like one Tactile robot. Run one process per robot (`docker compose` services `fake-robot-1..3`, each on its own port, e.g. 18081–18083 on the host and 18080 inside the container).

## Config (env)
```
ROBOT_ID=tr3-1
ROBOT_MODEL=TR3            # TR3 | TR4
START_X=0 START_Y=0 START_YAW=0
SPEED_MPS=0.8              # paper value; real max 1.2
WAIT_TIMEOUT_S=60          # wait at each stop (portal setting on the real robot)
TIME_SCALE=10              # 10 = ten times faster than real time
BATTERY_WH=576 DRAIN_MOVING_WH_PER_MIN=1.4 DRAIN_WAITING_WH_PER_MIN=1.0 CHARGE_W=512
CHARGING_DESTINATION=CHARGER_1
DESTINATIONS_FILE=/data/destinations.json   # same {x,y,yaw,name} items as the Tactile cloud
```

## Endpoints (identical paths and JSON to the manual)
- `POST /execute_mission`:
  - accepts `destinations`, `mission_type`, `loop_mission`, optional `access_code`
  - returns 409 if a mission is running
  - returns 400 for delivery with > 4 destinations (3 stops + return)
- `POST /stop_mission`: aborts, sets `last_mission_aborted=true`, and the robot stays where it is.
- `GET /status`: **all fields** from the manual example, with the same names and types.
- `POST /say`: logs the message, returns 200.

Debug-only (prefix `/debug`, never used by the backend in production code paths):
- `POST /debug/tap`: simulate the customer tapping the screen at the current stop; body `{"code": "123456"}` = what they typed on the TR4 keypad (a wrong code leaves the door shut and counts in `wrong_codes`; no body skips the keypad). The code goes in the body, never the URL (access logs).
- `POST /debug/auto_tap?probability=1&after_s=25`: simulated customers tap with that chance; `after_s` makes them come exactly that long (robot time) after arrival, so telemetry sees the robot waiting first (B8 heuristic)
- `POST /debug/no_show?destination=B3_ENTRANCE` / `DELETE /debug/no_show`: nobody comes at the robot's next visit to that destination (one-shot), so that stop times out
- `POST /debug/offline?seconds=30`: stop answering (sleep/503)
- `POST /debug/fail`: set `navigation_is_fine=false` and `error_message`
- `POST /debug/battery?pct=12`
- `GET /debug/state`: internal state for tests
- `GET /items/Destination`: serve `DESTINATIONS_FILE` in Directus shape `{"data": [...]}` (lets cloud-mode code be tested against the fake)

## Simulation (background asyncio loop, tick 100 ms × TIME_SCALE)
- **Moving**: straight line toward the current destination at `SPEED_MPS`, updating yaw; drains battery.
- **Arrive**:
  - delivery/clear stop (not last): set `wait_remaining_time = WAIT_TIMEOUT_S` and count down. On `/debug/tap`, or with `AUTO_TAP_PROBABILITY` (default 0.8) at a random moment, it continues; otherwise it continues at 0.
  - TR4 + access_code: same, but continuing means the door was opened and closed.
- **Last destination**: `occupied=false` and the mission ends. If it is the `CHARGING_DESTINATION`, the robot charges until 100 % or the next mission.
- `parking`: no waiting.
- A seedable RNG (`SEED`) gives reproducible tests.

## Tests (`fake-robot/tests`)
- A mission ends at the return point.
- The index advances per stop.
- Wait countdown and tap.
- stop_mission sets aborted.
- The battery drains while moving and charges at the charger.
- Status JSON keys exactly equal the manual's list.
