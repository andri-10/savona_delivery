# Progress

Agents update this file at the end of every slice. Humans may edit it too.
Legend: `[ ]` todo · `[~]` in progress · `[x]` done (tests green) · `[!]` blocked (see note).

## Phase 0 — Scaffold and tooling
- [ ] Monorepo layout, `.gitignore`, `.env.example`, `README.md`
- [ ] `docker-compose.yml`: db, mailpit, fake-robot-1..3, backend, worker, frontend
- [ ] Backend skeleton: config, async DB session, Alembic, error handler, health `/api/v1/health`, logging, Clock
- [ ] Frontend skeleton: Vite + TS + Tailwind + shadcn, router, query client, API client generation (`pnpm gen:api`)
- [ ] CI workflow: ruff, mypy, pytest, frontend lint/typecheck/test, OpenAPI client up-to-date check

## Phase 1 — Identity (D10)
- [ ] User, EmailCode, RefreshToken models + migration
- [ ] register / verify-email / login / refresh / logout / password reset / `GET /me`
- [ ] `require_role` dependency, login rate limit, Notifier email adapter (Mailpit)
- [ ] Admin bootstrap command (`python -m app.cli create-admin`)
- [ ] Frontend: login, register (customer/courier), verify, reset, role-based layouts and guards

## Phase 2 — Customers, logistics, parcels, events
- [ ] Building, Customer (building), TimeWindow (≤ 2/day, ≥ 2 h) + endpoints
- [ ] Courier, VanArrival (expected → arrived), bulk parcel entry (idempotent) + endpoints
- [ ] Parcel state machine + timeline
- [ ] Outbox + dispatcher + handler registry; LISTEN/NOTIFY fan-out; SSE endpoints
- [ ] Notifications inbox
- [ ] Frontend: courier pages; customer parcels, time windows, inbox; admin parcels and customers

## Phase 3 — Fleet and fake robots
- [ ] `fake-robot/` service (same API as the manual, time scale, debug endpoints)
- [ ] RobotGateway protocol + `fake`/`lan` REST adapter (`tactile_rest.py`) + cloud proxy variant
- [ ] Robot, RobotSample, Mission, MissionStop models; robot state machine
- [ ] Telemetry worker (polling) → RobotArrivedAtStop / RobotLeftStop / MissionFinished / MissionAborted / BatteryLow / ChargingCompleted / RobotOffline / RobotError
- [ ] Admin fleet endpoints (list, detail, telemetry, stop, say)
- [ ] Frontend: fleet list, robot detail with battery chart

## Phase 4 — Planning end to end (fake robots)
- [ ] Planner contract models + JSON Schema export (`docs/planner-contract.schema.json`)
- [ ] Reference planner (paper steps) + unit tests
- [ ] Orchestrator (serialized, coalescing) + PlanningRun storage
- [ ] Mission validation + dispatch + AccessCode for TR4 stops
- [ ] Notifications: on its way (+ code), robot is here, delivered, failed
- [ ] Customer access-code endpoint; admin missions, planning runs, manual trigger
- [ ] Scenario test: van arrives → parcels delivered → robots return → charging decided
- [ ] Frontend: live parcel status, access code view, missions, planning runs

## Phase 5 — Real robots, energy, KPIs
- [ ] rosbridge telemetry adapter (roslibpy, read-only) with polling fallback
- [ ] Destination sync from Tactile cloud (read-only) + building ↔ destination mapping
- [ ] Charging flow (`go_charge`, B3) and charging sessions
- [ ] Energy module: EnergySetting (Table I seed), Equipment, StaticEnergyProvider, admin endpoints
- [ ] KPIs endpoint (waiting time, travel time, undelivered/failed, charging per level, utilization, completion rate)
- [ ] HTTP PlannerClient + `planner-mock/` service
- [ ] Frontend: live map (CRS.Simple), energy page, KPIs page, buildings ↔ destinations

## Phase 6 — Hardening and delivery
- [ ] Failure handling: abort, offline, timeouts, retry limit (D18), admin alerts
- [ ] Optional email notifications
- [ ] Deploy config (free host), production compose / Dockerfiles
- [ ] User manual draft (`docs/user-manual/`), demo script, field-test checklist

## Blocker TODOs in code
| Blocker | File:line | Note |
|---|---|---|

## Problems / notes
