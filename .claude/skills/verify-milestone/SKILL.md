---
name: verify-milestone
description: End-of-phase verification for the Savona delivery project — run all checks, the end-to-end scenario on fake robots, and update docs/PROGRESS.md. Use when a phase in docs/PROGRESS.md is believed complete or before telling the humans something works.
---

# Verify a milestone

Do not report a phase as done until every applicable check below has been **run** and is green. Paste the summary lines (not full logs) into `docs/PROGRESS.md`.

## 1. Static checks
```bash
cd backend && uv run ruff check . && uv run ruff format --check . && uv run mypy app
cd frontend && pnpm lint && pnpm typecheck
```

## 2. Tests
```bash
docker compose up -d db mailpit fake-robot-1 fake-robot-2 fake-robot-3
cd backend && uv run alembic upgrade head && uv run pytest -q
cd fake-robot && uv run pytest -q
cd frontend && pnpm test --run
```

## 3. API contract
- `cd backend && uv run python -m app.export_openapi --check`: `docs/openapi.json` and `docs/api-contract.md` match the code.
- `cd frontend && pnpm gen:api:file && git diff --exit-code src/api/schema.d.ts`: the client is up to date (the MSW mocks are type-checked against it by `pnpm typecheck`, and `pnpm test` checks every operation has a mock).
- `cd backend && uv run python -m app.adapters.planner.export_schema && git diff --exit-code ../docs/planner-contract.schema.json` (from phase 4).

## 4. End-to-end scenario (from phase 4), fake robots, `TIME_SCALE` ≥ 10
Script: `backend/scripts/e2e_scenario.py` (create it in phase 4; keep it working afterwards). It talks only to the public API:
1. Admin logs in. 3 robots are online. Buildings are mapped to destinations.
2. Two customers (one needs a locked delivery) register, verify (code read from Mailpit API `http://localhost:8025/api/v1/messages`) and set time windows covering now.
3. A courier announces a van, adds 5 parcels (1 locked), and confirms arrival.
4. Within 10 s, a PlanningRun is SUCCEEDED, missions are DISPATCHED, the TR4 mission has 1 stop, and the customers have "on its way" notifications. The locked customer can read the access code; the other customer gets 404 for it.
5. Fake robots tap (`/debug/tap`) at most stops; one stop times out.
6. Eventually: tapped parcels DELIVERED, the timed-out parcel FAILED → AT_DEPOT → re-planned, robots back to IDLE, and a low-battery robot is sent to charge.
7. KPIs endpoint returns non-zero waiting/travel times.

Exit code 0 only if every assertion passes. Run it with `uv run python scripts/e2e_scenario.py`.

## 5. Manual smoke in the browser (frontend phases)
Start the stack, then run through the courier → customer → admin flows. Check that each page in the phase loads, shows empty states, and updates live without refreshing.

## 6. Report
Update `docs/PROGRESS.md`:
- checkboxes
- the TODO(B<n>) table (`grep -rn "TODO(B" backend frontend fake-robot`)
- problems

Then write a short summary for the humans: what works, what is stubbed, what they must test on the real robots.
