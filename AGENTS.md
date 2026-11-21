# AGENTS.md — Savona Campus Robot Delivery

Instructions for any AI coding agent working in this repository (Claude Code reads it via `CLAUDE.md`).

## What this is
A web app (mobile-ready API) for robot-based last-mile parcel delivery on the University of Genoa's Savona Campus.
- Couriers announce van arrivals and enter parcels.
- An event-triggered planner assigns parcels to Tactile Robots TR3 (open shelves) and TR4 (locked compartment).
- Customers follow their parcels and get the TR4 door code.
- Admins monitor parcels, customers, fleet, energy and planning.

**Read first:** `docs/context/00-index.md` → the files it lists → `docs/IMPLEMENTATION_OUTLINE.md` → `docs/PROGRESS.md`.

## Layout
```
backend/      FastAPI app (Python 3.12, uv)          → app/core, app/modules/*, app/adapters/*, app/workers/*
frontend/     React + TS + Vite (pnpm)                → src/features/<role>/*, src/api (generated client)
fake-robot/   FastAPI imitation of the Tactile robot REST API + read-only rosbridge simulation (WebSocket on the same port; one process per robot, port 18080+)
planner-mock/ FastAPI stand-in for the PhD student's planner (reference planner over HTTP, port 8100)
docs/         context/, IMPLEMENTATION_OUTLINE.md, PROGRESS.md, kpis.md, planner-integration-guide.md, deploy.md, traceability.md, demo-script.md, field-test-checklist.md, user-manual/, source/ (PDFs, git-ignored)
scripts/      setup_zorin.sh (machine setup), dev helpers
docker-compose.yml       dev stack (Mailpit, fake robots, planner-mock profile)
docker-compose.prod.yml  production / hosted demo (fake robots only in the "demo" profile)
docker-compose.real.yml  override for real robots (campus LAN, on purpose only)
```

## Commands
| Task | Command |
|---|---|
| Install everything | `./scripts/setup_zorin.sh` (once per machine) |
| Start infra | `docker compose up -d db mailpit fake-robot-1 fake-robot-2 fake-robot-3` |
| Backend deps | `cd backend && uv sync` |
| Migrate | `cd backend && uv run alembic upgrade head` (`uv run alembic check` = models match migrations) |
| New migration | `cd backend && uv run alembic revision --autogenerate -m "<msg>"` |
| Run API | `cd backend && uv run uvicorn app.main:app --reload --port 8000` |
| Run worker | `cd backend && uv run python -m app.workers` |
| Seed demo data | `cd backend && uv run python -m app.seed` (idempotent: robot destinations + buildings from `app/seed_data/campus_map.json`, the fleet from `ROBOTS_CONFIG`, one verified demo account per role — password `DEMO_PASSWORD` from `.env` or printed once; `--no-demo-users` skips them; never in prod) |
| Backend tests | `cd backend && uv run pytest -q` (uses the `<db>_test` database, created automatically) |
| Fake-robot tests | `cd fake-robot && uv run pytest -q` |
| Planner-mock tests | `cd planner-mock && uv run pytest -q` (uses the backend's planner code via `../backend`) |
| HTTP planner on docker | `PLANNER_MODE=http docker compose --profile planner-mock up -d --build` (backend → `planner-mock:8100`; `DOCKER_PLANNER_URL` for another service); client tests: `cd backend && PLANNER_MOCK_URL=http://localhost:8100 uv run pytest -q tests/adapters/planner` |
| Scenarios on the docker fake robots | `cd backend && FAKE_ROBOT_URLS=http://localhost:18081,http://localhost:18083 uv run pytest -q tests/scenarios tests/adapters` (fake robots must be up; never a real robot) |
| End-to-end scenario | `docker compose up -d --build`, then `cd backend && uv run python scripts/e2e_scenario.py [--planner reference|http]` (or `E2E_API_URL=http://localhost:8000 uv run pytest -q tests/scenarios/test_e2e_scenario.py`). Needs a clean database (no open mission, no parcel waiting); drives the API, Mailpit and the fake robots' `/debug` endpoints only (`E2E_FAKE_ROBOT_URLS` = the whole fake fleet, default :18081–18083) |
| Lint/format | `cd backend && uv run ruff check --fix . && uv run ruff format .` |
| Types | `cd backend && uv run mypy app` |
| Frontend dev | `cd frontend && pnpm dev` (http://localhost:5173, proxies `/api` → :8000) |
| Export API contract | `cd backend && uv run python -m app.export_openapi` → `docs/openapi.json` + `docs/api-contract.md` (`--check` in CI) |
| Export planner contract | `cd backend && uv run python -m app.adapters.planner.export_schema` → `docs/planner-contract.schema.json` + `docs/planner-contract.example.json` (`--check` in CI; send both to the planner's author, B2) |
| Regenerate API client | `cd frontend && pnpm gen:api:file` (from `docs/openapi.json`) or `pnpm gen:api` (from the running API on :8000) |
| Frontend on mock data | `cd frontend && pnpm dev:mock` (MSW serves every endpoint from `src/test/mocks/`, no backend needed) |
| Frontend checks | `cd frontend && pnpm lint && pnpm typecheck && pnpm test --run` |
| Whole stack | `docker compose up --build` (web http://localhost:8080, API :8000, Mailpit :8025, fake robots :18081–18083) |
| Production / hosted demo | `cp .env.production.example .env.production` (fill it in), then `docker compose --env-file .env.production -f docker-compose.prod.yml [--profile demo] up -d --build` (db, backend, worker, nginx only; `demo` adds the fake robots; nginx on `127.0.0.1:${HTTP_PORT:-8080}`); seed with `... exec backend python -m app.seed`, first admin with `... exec backend python -m app.cli create-admin --email <e>` (prompts for the password). See `docs/deploy.md` |
| Real robots (only when a human asked for this exact action) | `docker compose -f docker-compose.yml -f docker-compose.real.yml up -d --build db mailpit backend worker frontend` (needs `ROBOT_MODE` lan or cloud in `.env` and `backend/config/robots.yaml`; README "Real robots"). Plain `docker compose` is pinned to `ROBOT_MODE=fake`. |

Keep this table true. If you add or change a command, update it here.

## Hard rules
1. **Robot safety.** Robots move only via `POST /execute_mission`.
   - Allowed side effects: `execute_mission`, `stop_mission`, `say`.
   - **Never publish on rosbridge** (no `cmd_vel`, `input/*`, `goal_pose`, `initialpose`, `input_at_waypoint/*`), never install ROS packages, never send `loop_mission: true`.
   - Never call a real robot (`ROBOT_MODE=lan|cloud`) from tests or scripts unless a human asked for that exact action in this session.
2. **Tactile cloud is read-only.** `GET /items/Destination` is fine. `POST`/`PATCH`/`DELETE` on the cloud changes the whole fleet permanently, so it needs an explicit human request.
3. **Validate before dispatch.** Every mission passes `planning/validation.py` (see the `robot-integration` skill) before it reaches a robot.
4. **Secrets.**
   - Robot IPs, tokens, PINs, JWT secret, Fernet key and SMTP passwords live in `.env` / admin-only DB fields.
   - They never go in git, logs, API responses or the frontend.
   - Commit only `.env.example`.
5. **Do not invent blockers' answers.** Follow `docs/context/06-open-questions.md`: put a stub behind the adapter, add `TODO(B<n>)`, and note it in PROGRESS.
6. **Manuals beat meeting answers.** See the order of authority in `docs/context/00-index.md`.
7. **Do not re-open decisions** in `docs/context/05-decisions.md` (stack, no Redis, SSE, etc.). If one truly blocks you, stop and ask.
8. **Never commit** `docs/source/*.pdf` (proprietary manuals) or real customer data.

9. **Contract changes keep CI green.** A backend change that alters the API contract re-exports it (`app.export_openapi`) on the same branch and fixes the mechanical fallout in `frontend/` (regenerated `src/api/schema.d.ts`, MSW mocks, tests broken by the change) so CI stays green. Real UI work stays with the frontend developer; list contract changes for them in PROGRESS.

## Backend conventions
- **Module layout** (`app/modules/<name>/`): `models.py` (SQLAlchemy), `schemas.py` (Pydantic in/out), `repository.py` (queries only), `service.py` (business rules, state transitions, events), `router.py` (HTTP only, thin), `events.py` (event dataclasses the module emits).
- Modules call each other's **services** or react to **events**. Never import another module's `models` to query its tables directly; go through its repository/service.
- **State changes only in services**, through the transition helpers of the state machines. Emit domain events with `outbox.add(session, Event(...))` **in the same transaction** (skill `domain-events`).
- Async everywhere (`AsyncSession`, `httpx.AsyncClient`). No blocking I/O in request handlers. roslibpy runs in its own thread, bridged with `asyncio.run_coroutine_threadsafe`.
- Time comes from `core/clock.py` (`Clock.now()` returns aware UTC), never `datetime.now()` in domain code.
- Every endpoint has `response_model`, a role dependency (`require_role("admin")`, etc.), and tags per role. Customers only see rows where `customer_id == current_user.customer.id`.
- Errors: raise `AppError(code, message, status, details)`; a global handler renders `{code, message, details}`.
- Config via `pydantic-settings` in `core/config.py`; every new variable also goes into `.env.example` with a comment.
- Tests: pytest + pytest-asyncio + httpx `AsyncClient`, real Postgres (docker) with a transaction rolled back per test. Factories in `tests/factories.py`. Name tests after behaviour: `test_locked_parcel_is_never_assigned_to_tr3`.
- Style: ruff (line length 100), type hints everywhere, mypy clean on `app/`. Docstrings only where the *why* is not obvious.

## Frontend conventions
- Feature folders: `src/features/{auth,courier,customer,admin}/<page>/`. Shared UI in `src/components/ui` (shadcn), hooks in `src/hooks`.
- **Only the generated client** (`src/api/schema.d.ts` + `src/api/client.ts`) talks to the backend. Never hand-write request types.
- Server state = TanStack Query; `useEventStream(url)` applies SSE events to the query cache. No Redux.
- Forms: react-hook-form + zod. Every page handles loading, empty and error states.
- Route guards per role; the access token is kept in memory, the refresh token in an httpOnly cookie (see the `frontend-feature` skill).
- Map: Leaflet `CRS.Simple`; robot coordinates are meters in the robot map frame; calibration (scale/offset/rotation) comes from `/api/v1/config/map`.

## Workflow for agents
1. Read `docs/PROGRESS.md` and pick the next unchecked item of the current phase.
2. Load the matching skill (`.claude/skills/*`) before starting that kind of work.
3. Small vertical slices: model → migration → service → router → tests → (frontend page) → docs.
4. Run backend tests + ruff + mypy (and frontend typecheck/lint/tests if touched) before you say a step is done. Do not mark anything done that you have not run.
5. Commit after each green slice: `feat(<module>): <what>`, `fix(...)`, `test(...)`, `docs(...)`. Never push or force-push unless asked.
6. Update `docs/PROGRESS.md` (checkbox + one-line note, plus any new `TODO(B<n>)`).
7. If two attempts at the same failure do not work, stop, write down what you tried in PROGRESS under "Problems", and ask.
