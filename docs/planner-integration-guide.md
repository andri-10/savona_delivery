# Planner integration guide

This guide is for the author of the planner service (the ITSC 2026 event-triggered planner). It covers how the Savona delivery backend calls your planner, what it sends, what it expects back, and how to test your service against the backend before it drives real robots.

The contract is our proposal (version **0.1**). If something does not fit your algorithm, tell us. A change is one edit on our side and both files below are regenerated.

| File | What it is |
|---|---|
| `docs/planner-contract.schema.json` | JSON Schema of the request (`PlanRequest`) and the response (`PlanResponse`) |
| `docs/planner-contract.example.json` | A complete example request and the answer of our reference planner |
| `backend/app/adapters/planner/schemas.py` | The same contract as Pydantic models (Python 3.12, Pydantic 2); you may copy them |
| `backend/app/adapters/planner/reference.py` | Our reference implementation of the paper's steps; a pure function `plan(request) -> response` |

## 1. How the backend calls you

```
POST {PLANNER_URL}/plan      Content-Type: application/json   body: PlanRequest
  → 200 application/json     body: PlanResponse
GET  {PLANNER_URL}/health    → 200 (checked once when our worker starts, only logged)
```

- **When.** The backend's planning worker runs the planner when a paper trigger happens:
  - a van arrives with parcels;
  - a robot reaches a stop or finishes its mission;
  - a battery gets low;
  - charging completes;
  - a customer changes their time windows.

  It also runs when an admin asks, when the EMS level or settings change, and every 10 minutes while parcels wait. Triggers that arrive close together are merged into one call, and **at most one call runs at a time**.
- **Timeout.** The call must answer within `PLANNER_TIMEOUT_S` (default 30 s).
- **No retries.** If the call fails, times out or returns something unusable:
  - the backend does not retry within that run;
  - the run is recorded as `FAILED` with a short reason, admins get a `planner_failed` alert, and nothing changes (parcels stay at the depot);
  - the next trigger calls you again.
- **Authentication (optional).** If `PLANNER_TOKEN` is set on our side, every call carries `Authorization: Bearer <token>`. Redirects are not followed.
- **Stateless.** Each request is a full snapshot. You do not need to keep state between calls, but you may.
- **Your answer is a proposal.** We check it against the contract and the robot rules (section 4). Missions that break a rule are refused and listed in the planning run; valid missions in the same answer are kept.

## 2. The request (`PlanRequest`)

Units: meters (robot map frame), Wh, %, m/s, Wh/min, W. Times are ISO-8601 in UTC. All ids are opaque strings (UUIDs in practice; the example uses readable ones). The request is strict: unknown fields are an error on our side, so we never send any.

| Field | Content |
|---|---|
| `contract_version` | `"0.1"` |
| `planning_time` | t, when the run started |
| `triggers` | The events merged into this run, e.g. `["ParcelsArrived", "RobotIdle"]` |
| `energy` | `{level, e_min_pct, e_max_pct}`: the EMS convenience level L(t) at t and its thresholds (Table I of the paper, as % of the battery) |
| `limits` | Rules we enforce on every mission: `parcels_per_shelf` (1), `route_factor` (real path ÷ straight line, 1.3), `stop_wait_s` (worst-case wait per stop, 120), `battery_reserve_pct` (battery that must remain after a route, 20) |
| `depot` | `{destination, x, y}`: the robots' return point |
| `robots[]` | `id`, `name`, `model` (`TR3`/`TR4`), `state` (`idle`/`delivering`/`charging`), `battery_pct`, `battery_capacity_wh`, `open_shelves` (usable open shelves), `locked_compartments` (0/1), `max_shelf_kg`, `speed_mps`, `consumption_moving_wh_min`, `consumption_waiting_wh_min`, `charging_power_w`, `return_destination`, `x`, `y` |
| `parcels[]` | Parcels waiting at the depot: `id`, `customer_id`, `building` (a `buildings[].id`), `requires_locked`, `weight_kg`, `arrived_at`, `time_windows[]` (`{start, end}` on the planning day; empty = available all day) |
| `buildings[]` | `id`, `name`, `destination` (the robot destination at its entrance), `x`, `y`, `allowed_models` |
| `distances_m` | Optional matrix keyed by building id and the depot destination; when absent, use Euclidean distances × `route_factor` |

Only robots that can take work right now are `idle`: they have been idle for 20 s, are healthy, are at the depot and have no mission of ours. Busy robots come as `delivering` and charging robots as `charging`. Robots that are on hold, offline, in error or without a fresh status are not sent at all. Parcels at the retry limit, unlinked parcels and (on real robots, until the TR4 access-code API is known) locked parcels are not sent.

## 3. The response (`PlanResponse`)

Unknown fields are ignored, so you can add diagnostics in `meta` or elsewhere.

| Field | Content |
|---|---|
| `contract_version` | Must be `"0.1"`, otherwise the whole answer is refused |
| `missions[]` | `robot_id`, `stops[]` in driving order, optional `est_duration_s` and `est_energy_wh` |
| `stops[]` | `building` (a `buildings[].id`; for the return stop, the depot destination), `shelf` (`top`/`middle`/`bottom`/`locked`, null on the return stop), `parcel_ids`, `is_return` |
| `charging[]` | `robot_id`, `action` (`start`/`none`), optional `target_pct` (e_max) |
| `unassigned_parcel_ids` | Parcels you did not plan (informational) |
| `meta` | Anything, e.g. `{"planner": "phd-v1", "solver_ms": 120}`; it is stored with the run |

### Example

Request (shortened; the full one is in `docs/planner-contract.example.json`):

```json
{
  "contract_version": "0.1",
  "planning_time": "2026-11-20T09:00:00Z",
  "triggers": ["ParcelsArrived"],
  "energy": {"level": 3, "e_min_pct": 15, "e_max_pct": 95},
  "limits": {"parcels_per_shelf": 1, "route_factor": 1.3, "stop_wait_s": 120, "battery_reserve_pct": 20},
  "depot": {"destination": "DEPOT", "x": 0.0, "y": 0.0},
  "robots": [{"id": "tr3-1", "name": "tr3-1", "model": "TR3", "state": "idle", "battery_pct": 90.0,
              "battery_capacity_wh": 576.0, "open_shelves": 3, "locked_compartments": 0, "max_shelf_kg": 10.0,
              "speed_mps": 0.8, "consumption_moving_wh_min": 1.4, "consumption_waiting_wh_min": 1.0,
              "charging_power_w": 512.0, "return_destination": "DEPOT", "x": 0.0, "y": 0.0}],
  "parcels": [{"id": "p-1", "customer_id": "c-1", "building": "B1", "requires_locked": false, "weight_kg": 1.5,
               "arrived_at": "2026-11-20T08:40:00Z", "time_windows": []}],
  "buildings": [{"id": "B1", "name": "B1 – Lecture halls", "destination": "B1_ENTRANCE", "x": 38.2, "y": 10.4,
                 "allowed_models": ["TR3", "TR4"]}]
}
```

Response:

```json
{
  "contract_version": "0.1",
  "missions": [
    {"robot_id": "tr3-1",
     "stops": [
       {"building": "B1", "shelf": "top", "parcel_ids": ["p-1"]},
       {"building": "DEPOT", "is_return": true}
     ],
     "est_duration_s": 248.7, "est_energy_wh": 5.0}
  ],
  "charging": [],
  "unassigned_parcel_ids": [],
  "meta": {"planner": "phd-v1"}
}
```

## 4. Rules a mission must follow

Our backend checks every proposed mission twice: when your answer arrives, and again right before the mission is sent to the robot, against the robot's live status. A mission that breaks a rule is refused as a whole; nothing is "repaired".

1. The robot is in the request and `idle`, and it gets at most one mission per answer. Each parcel appears at most once in the whole answer.
2. Stops are in driving order, and **the last stop is the return stop** (`is_return: true`, the depot destination, no parcels).
3. **TR3:** 1 to `min(3, open_shelves)` delivery stops, each on its own shelf. Shelves follow the robot's manual: stop 1 is `top`, stop 2 is `middle`, stop 3 is `bottom`.
4. Per shelf, at most `parcels_per_shelf` parcels and at most `max_shelf_kg` in total. The parcels must belong to that stop's building.
5. **Locked parcels** (`requires_locked`) go only in a TR4's `locked` compartment. A TR4 locked mission has **exactly one delivery stop, for one customer**, because the door code is per mission. Open-shelf stops on a TR4 are refused for now.
6. The building must allow the robot's model (`allowed_models`).
7. **Battery:** the robot needs enough energy for the route plus the reserve. The route energy is (path length × `route_factor` ÷ speed) × moving consumption + stops × `stop_wait_s` × waiting consumption, and the battery left after it must be ≥ `battery_reserve_pct`.
8. `charging[].action = "start"` is recorded as a charging decision. Sending a robot to its charger stays switched off until the charging API is confirmed with Tactile.

Refusal reasons are stored per run (admin page "Planning runs"), for example `planner_parcel_twice`, `planner_return_not_last`, `wrong_shelf`, `locked_parcel_on_open_robot`, `battery_too_low`.

## 5. Run `planner-mock` (what your service replaces)

`planner-mock/` is a small FastAPI app that serves our reference planner over exactly this API. Use it to see real requests, and as a model for your service.

```bash
# with the whole stack (backend + fake robots), using the HTTP planner:
PLANNER_MODE=http docker compose --profile planner-mock up -d --build
curl -s localhost:8100/health      # {"status":"ok","contract_version":"0.1"}

# alone, without docker:
cd planner-mock && uv sync && PYTHONPATH=../backend uv run uvicorn planner_mock.main:app --port 8100
```

Its debug switches make it misbehave, so you can see how the backend reacts:

| Call | Effect |
|---|---|
| `POST /debug/mode {"mode": "slow", "delay_s": 40}` | Answers after 40 s (past the 30 s timeout: run FAILED, "did not answer in time") |
| `POST /debug/mode {"mode": "error"}` | HTTP 500 |
| `POST /debug/mode {"mode": "malformed"}` | A body that is not JSON |
| `POST /debug/mode {"mode": "wrong_version"}` | `contract_version: "9.9"` |
| `POST /debug/mode {"mode": "wrong_shape"}` | Valid JSON that is not the contract |
| `... "times": 1` | Only for the next request, then back to `normal` |
| `GET /debug/state`, `POST /debug/reset` | Current mode and the number of `/plan` calls; back to normal |

If `PLANNER_MOCK_TOKEN` is set (compose passes our `PLANNER_TOKEN`), `/plan` needs the bearer token. The debug switches need no token, so compose publishes the mock on `127.0.0.1:8100` only.

## 6. Point the backend at your service

Settings, in the backend's `.env`:

```bash
PLANNER_MODE=http
PLANNER_URL=http://<your-host>:<port>    # we call {PLANNER_URL}/plan and /health
PLANNER_TIMEOUT_S=30                     # raise it if your solver needs longer (max 300)
PLANNER_TOKEN=<shared secret>            # optional; sent as "Authorization: Bearer ..."
```

The URL must be plain `http(s)://host[:port][/path]`, without credentials or a query string. Use `https` when your service is not on the same host or compose network, especially with a token. Proxy variables (`HTTP_PROXY`, …) are ignored: we connect directly. We ask for uncompressed answers and refuse answers over 5 MB. We store your answer with the run, but if it is over 256 KB only a summary is kept, and a `meta` over 16 KB is replaced by its size. In docker compose the backend containers use `DOCKER_PLANNER_URL` (default `http://planner-mock:8100`) instead of `PLANNER_URL`:

```bash
PLANNER_MODE=http DOCKER_PLANNER_URL=http://<your-host>:<port> docker compose up -d --build
```

After starting, check three things:
- the worker log says `Planner service at PLANNER_URL is healthy`;
- `GET /api/v1/admin/system` shows `planner_mode: "http"`;
- every planning run (`GET /api/v1/admin/planning/runs/{id}`) stores your request, your response, any refusals and the duration.

## 7. Test your service before it drives robots

All of this uses fake robots only.

1. **Contract.** Validate your answers against `docs/planner-contract.schema.json`. Then send `docs/planner-contract.example.json`'s request to your `/plan` and compare with our answer.
2. **Failure handling.** `backend/tests/adapters/planner/test_http_against_planner_mock.py` shows how our client reacts to a slow, failing or malformed planner. It uses `planner-mock`'s debug switches, so run it against the mock, not your service (from `backend/`):

   ```bash
   PLANNER_MOCK_URL=http://localhost:8100 uv run pytest -q tests/adapters/planner/test_http_against_planner_mock.py
   ```
3. **Dry runs.** With the stack running on your planner, `POST /api/v1/admin/planning/trigger {"dry_run": true}` plans and validates without creating anything. The run detail shows what would have been refused.
4. **End to end.** On a clean database:

   ```bash
   cd backend && uv run python scripts/e2e_scenario.py --planner http
   ```

   This runs a van with open and locked parcels, your plan, the fake robots delivering, one customer not showing up, re-planning, and a charging decision. It must pass. With `PLANNER_MODE=http` and `planner-mock` it passes today (16 steps, about two minutes).

Questions about the contract go to the backend developer; open points are tracked as blocker B2 in `docs/context/06-open-questions.md`.
