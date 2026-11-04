---
name: robot-integration
description: Everything that talks to the Tactile TR3/TR4 robots — RobotGateway adapters (fake, LAN REST, cloud proxy, rosbridge), the fake-robot server, the telemetry worker, mission building and validation, charging, TR4 access codes. Use before touching backend/app/adapters/robots, app/workers/telemetry.py, fleet missions, or fake-robot/.
---

# Robot integration

Ground truth: `docs/context/03-robots.md` (API, JSON, topics, safety). Blockers: `docs/context/06-open-questions.md` (B1, B3–B8).

## Safety first (non-negotiable)
- Side effects only via `execute_mission`, `stop_mission`, `say`. **Never publish on rosbridge.** `loop_mission` is always `false`.
- Every mission goes through `validate_mission()` right before `execute_mission`, even if the planner already validated it.
- Tests and dev scripts use `ROBOT_MODE=fake`. A real robot is contacted only when a human asked for it in this session.
- After editing robot code, run the `robot-safety-reviewer` subagent.

## Sub-guides (read the one you need)
| Topic | File |
|---|---|
| `RobotGateway` protocol, REST/cloud/fake adapters, error handling | [reference/gateway.md](reference/gateway.md) |
| Building a Tactile mission from planned stops + validation rules | [reference/missions.md](reference/missions.md) |
| Telemetry worker, status → events, collected vs timeout (B8) | [reference/telemetry.md](reference/telemetry.md) |
| Fake robot server spec | [reference/fake-robot.md](reference/fake-robot.md) |

## Config (env)
```
ROBOT_MODE=fake|lan|cloud
ROBOTS_CONFIG=config/robots.yaml       # id, name, model, namespace, base_url, open_shelves, locked_compartments, charging_destination
TACTILE_CLOUD_URL=https://cloud.tactilerobots.com
TACTILE_TOKEN_<ROBOT_ID>=...           # cloud tokens, one per robot (secret)
TACTILE_ACCESS_CODE_FIELD=             # B1: unknown until the TR4 dev manual arrives
TELEMETRY_POLL_SECONDS=2
TELEMETRY_OFFLINE_AFTER_SECONDS=15
ROSBRIDGE_ENABLED=true                 # only meaningful with ROBOT_MODE=lan
```
`config/robots.yaml` seeds the `robots` table on startup if it is empty. Afterwards, admins edit robots in the DB.
