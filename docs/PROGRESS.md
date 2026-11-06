# Progress

Agents update this file at the end of every slice. Humans may edit it too.
Legend: `[ ]` todo · `[~]` in progress · `[x]` done (tests green) · `[!]` blocked (see note).

## Phase 0 — Scaffold and tooling
- [x] Monorepo layout, `.gitignore`, `.env.example`, `README.md`: outline §2 packages created (empty modules/adapters with docstrings); `planner-mock/`, `docs/user-manual/` come later.
- [x] `docker-compose.yml`: db, mailpit, fake-robot-1..3 (host 18081–18083 → 18080), backend (runs migrations, :8000), worker, frontend (nginx, :8080, proxies `/api`). Fake robots are P0 placeholders: `/status` in manual shape, `execute_mission` → 501.
- [x] Backend skeleton: `core/config.py` (pydantic-settings, SecretStr), `core/db.py` (async engine, `SessionDep` commits before the response), Alembic (async env, ruff hook), `{code,message,details}` errors, `GET /api/v1/health` (503 when DB down), redacting logging, `core/clock.py`, worker placeholder.
- [x] Frontend skeleton: Vite + TS + Tailwind v4 + shadcn (button, card), React Router, TanStack Query, openapi-fetch client, `pnpm gen:api`, Vitest + MSW, landing page with live health.
- [x] CI workflow (`.github/workflows/ci.yml`): backend (ruff, format, mypy, `alembic upgrade` + `alembic check`, pytest on Postgres), fake-robot, frontend (lint, typecheck, test, build), OpenAPI client drift. Not yet run on GitHub (nothing pushed).

**P0 verification (2026-11-06, e2e-verifier + re-run after safety fixes):** backend ruff/format/mypy clean, 25 pytest passed, `alembic check` clean; fake-robot 5 passed; frontend lint/typecheck clean, 4 vitest passed, build ok; `gen:api` → no diff; `docker compose up --build` → 8 services up, health ok via :8000 and :8080. E2E scenario and planner schema: from phase 4.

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
| B1 | backend/app/core/config.py:52 | `TACTILE_ACCESS_CODE_FIELD` unset → None; validator rejects core mission keys (`loop_mission`, `destinations`, `mission_type`). P4: locked TR4 missions on real robots must raise `NotSupported` while it is None. |

## Problems / notes
- **docker compose `.env` quirk (fixed 2026-11-06):** compose reads `KEY=   # comment` as the value `"# comment"`. `.env.example` now keeps comments for blank values on their own line, and Settings treats `#…` values as unset. Existing `.env` files still have the old `TACTILE_ACCESS_CODE_FIELD=   # blocker B1…` line: harmless now, but worth moving the comment.
- **Open from the P0 safety review (decide later):**
  - (P3/P5) compose takes `ROBOT_MODE` from `.env`, so a `.env` left on `lan` after a field test would make `docker compose up` talk to real robots. Not pinned to `fake` because the definition of done requires switching modes with `.env` only. Proposal for P5: a separate `docker-compose.real.yml`, and robots config pointing at `fake-robot-N:18080` by default.
  - (P3/P4) the log redaction only knows env secrets; add `register_secret()` for DB-stored robot tokens; never log TR4 access codes.
  - (P1) `/api/v1/health` is public and shows `environment`/`robot_mode`/`planner_mode`; move those to an admin endpoint once auth exists.
  - (P3) backend status parser must accept an empty/unknown `last_mission_type` (the fake returns `""` when idle; the real idle value is unknown, B8).
