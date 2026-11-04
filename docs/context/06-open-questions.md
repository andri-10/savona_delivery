# Open questions (blockers)

Rule for agents: **never invent an answer to a blocker.** Implement the surrounding code behind the adapter, make the unknown part configurable or a clearly marked stub, add `# TODO(B<n>)` at the exact spot, and list it in `docs/PROGRESS.md`. Tests use the fake robot / reference planner.

| ID | Unknown | Needed by | How code behaves until resolved |
|---|---|---|---|
| B1 | **TR4 access code API**: name and format of the field that attaches a code to `execute_mission`, and whether the robot reports "door opened". | Week 6 | `RobotGateway.execute_mission(..., access_code: str \| None)`. The fake robot accepts `"access_code"`. The real adapter sends a field named by env `TACTILE_ACCESS_CODE_FIELD` (default unset → raise `NotSupported` for locked missions on real robots, and alert the admin). |
| B2 | **Planner contract** with the PhD student: transport (HTTP?), JSON shape, units (Wh vs %), who triggers. | Draft week 2, live week 6 | Implement the contract proposed in outline §6.3 as Pydantic models in `adapters/planner/schemas.py`; the HTTP client and the reference planner both use them. Keep a JSON Schema export in `docs/planner-contract.schema.json` to share. |
| B3 | **Sending a robot to charge** via API, and undocking. | Week 5 | `RobotGateway.go_charge(robot)` = `parking` mission to the robot's `charging` destination (from config/DB). Charging detected from battery % rising or `battery_state`. |
| B4 | **Shelf mapping** for TR4 (1 locked + 1 open) and the TR3 variant on campus (3 or 2 shelves). | Week 4 | Per-robot config `open_shelves`, `locked_compartments`; `max_delivery_stops = min(3, open_shelves)` for TR3. For TR4: a locked mission has exactly 1 delivery stop. |
| B5 | **Outdoor routes**: TR3 is not for outdoor use; TR4 not in rain. Which delivery points are reachable? | Week 5 | `RobotDestination.indoor_only` / per-building flag "allowed robots"; validation rejects routes not allowed for that robot. Admin-editable. |
| B6 | **Network**: rosbridge needs the robot's LAN; the cloud proxy is REST only. Where does the backend run during the demo? | Week 5 | Both modes supported (`ROBOT_MODE=lan` / `cloud`); telemetry falls back to polling. |
| B7 | **Credentials**: robot IPs, namespaces, cloud tokens. | Week 5 | `.env` / admin-only DB fields, never in git or in API responses. |
| B8 | **Collected vs timed out** at a stop. | Week 5 | Telemetry marks a stop `CONFIRMED` if `/input_at_waypoint/input` was seen (rosbridge) or `wait_remaining_time` was still > 1 s when the index advanced; otherwise `TIMED_OUT`. The heuristic is isolated in one function with tests. The fake robot can simulate both. |
| B9 | Number of robots and the exact TR3 variant on campus. | Week 3 | Seed 2 × TR3 + 1 × TR4 (as in the paper); editable by admin. |
