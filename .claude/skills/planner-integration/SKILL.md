---
name: planner-integration
description: Planning orchestrator, PlannerClient adapters (reference planner from the ITSC2026 paper and HTTP client for the PhD student's service), planner JSON contract, PlanningRun storage, applying plans, charging decisions and planning KPIs. Use before touching backend/app/modules/planning or backend/app/adapters/planner.
---

# Planner integration

Background: `docs/context/02-planning-algorithm.md` (paper), contract draft in `docs/IMPLEMENTATION_OUTLINE.md` §6.3, blocker B2.

| Topic | File |
|---|---|
| Contract models, JSON Schema export, HTTP client | [reference/contract.md](reference/contract.md) |
| Reference planner algorithm (what `reference.py` must do) | [reference/reference-planner.md](reference/reference-planner.md) |

## Orchestrator (`app/workers/orchestrator.py` + `app/modules/planning/service.py`)
```
triggers (events: ParcelsArrived, MissionFinished, MissionAborted, RobotLeftStop, BatteryLow,
          ChargingCompleted, TimeWindowUpdated, RobotOffline, manual) ──► asyncio.Queue
loop:
  first = await queue.get(); await asyncio.sleep(DEBOUNCE_S=2); drain queue → triggers[]
  run = PlanningRun(status=RUNNING, triggers=[...], started_at=clock.now())
  snapshot = build_snapshot(session)            # idle robots, parcels AT_DEPOT, customers' windows, buildings, energy level
  request = PlanRequest.from_snapshot(snapshot)
  response = await planner.plan(request)        # timeout PLANNER_TIMEOUT_S=30
  errors = validate_plan(snapshot, response)    # per mission: robot-integration/reference/missions.md
  apply_plan(valid parts)                       # Missions PLANNED, parcels ASSIGNED, charging decisions → outbox PlanApplied
  run.status = SUCCEEDED|PARTIAL|FAILED; store request, response, errors, duration_ms, kpis_snapshot
```
- Exactly one run at a time (one worker + advisory lock). The run is skipped if no robot is idle and no charging decision is needed (still stored as `SKIPPED`, so admins see the planner reacted).
- The snapshot is built in one read transaction. Applying happens in a new transaction that **re-checks** that the robots are still idle and the parcels still `AT_DEPOT` (optimistic check). Stale parts are dropped and logged.
- Planner exceptions or timeouts → run `FAILED`, admin alert, no state change. The next trigger retries.
- `PlanApplied` handler (fleet) dispatches missions (see `robot-integration`). Charging `start` → `gateway.go_charge()` (B3).

## Admin endpoints (planning module)
`GET /admin/planning/status` (running?, last run, queue length), `GET /admin/planning/runs` (paginated), `GET /admin/planning/runs/{id}` (request/response JSON, errors, missions created), `POST /admin/planning/trigger`, `GET /admin/planning/kpis?from&to`.

## KPIs (computed from our DB, not from the planner)
| KPI | Definition |
|---|---|
| avg waiting time (all / open / locked) | parcel `arrived_at` (depot) → robot arrival at its stop (`MissionStop.arrived_at`) |
| travel time per robot / fleet | sum of mission durations (`finished_at − started_at`) |
| undelivered % | parcels not DELIVERED at end of day / parcels arrived that day |
| failed deliveries | count of FAILED transitions |
| charging time per EMS level | sum of `ChargingSession` durations split by the level active at the time |
| utilization | mission time / online time per robot |
| completion rate | missions COMPLETED / missions dispatched |
| planner execution time | avg/p95 `PlanningRun.duration_ms`, last run time |

## Tests
- The orchestrator coalesces 5 quick triggers into 1 run.
- A planner timeout → FAILED run with no state change.
- An invalid plan (locked parcel on TR3) is rejected and stored with errors.
- A stale apply is dropped.
- KPI functions on fixed fixtures.
