# Savona Campus Robot Delivery

Web application (with a mobile-ready REST API) for robot-based last-mile parcel delivery on the
University of Genoa's Savona Campus. Couriers announce van arrivals and enter parcels, an
event-triggered planner assigns them to Tactile Robots TR3/TR4, customers follow their parcels
(and get the TR4 door code), and admins monitor parcels, customers, fleet, energy and planning.

- **Rules, commands, conventions:** [AGENTS.md](AGENTS.md) (Claude Code reads it via [CLAUDE.md](CLAUDE.md))
- **Context:** [docs/context/00-index.md](docs/context/00-index.md) → [docs/IMPLEMENTATION_OUTLINE.md](docs/IMPLEMENTATION_OUTLINE.md)
- **Status:** [docs/PROGRESS.md](docs/PROGRESS.md)
- **Agent prompts:** [AGENT_PROMPT.md](AGENT_PROMPT.md)

## Quick start

```bash
./scripts/setup_zorin.sh            # once per machine: tools, deps, .env with generated secrets
docker compose up --build           # everything: http://localhost:8080
```

Day-to-day development (hot reload):

```bash
docker compose up -d db mailpit fake-robot-1 fake-robot-2 fake-robot-3
cd backend && uv run alembic upgrade head && uv run uvicorn app.main:app --reload --port 8000
cd backend && uv run python -m app.workers          # second terminal
cd frontend && pnpm dev                             # http://localhost:5173 (proxies /api → :8000)
```

| Service | URL |
|---|---|
| Web app (compose) | http://localhost:8080 |
| Web app (`pnpm dev`) | http://localhost:5173 |
| API + OpenAPI docs | http://localhost:8000/docs · health: `/api/v1/health` |
| Mailpit (dev email) | http://localhost:8025 |
| Fake robots (TR3, TR3, TR4) | http://localhost:18081 · 18082 · 18083 (`GET /status`) |

Production or the hosted demo: `docker-compose.prod.yml` with `.env.production` (db, backend,
worker, nginx; fake robots only with `--profile demo`). See [docs/deploy.md](docs/deploy.md).

`docker compose` always runs the backend and the worker with `ROBOT_MODE=fake`, whatever `.env`
says: it can only drive the fake robots. Real robots (`lan` / `cloud`) need the override file on
purpose (see [Real robots](#real-robots)), only when a human decides so, with someone next to the
robot (AGENTS.md, hard rules).

## Layout

```
backend/      FastAPI app: app/core, app/modules/*, app/adapters/*, app/workers; migrations/ (Alembic); tests/
frontend/     React + TS + Vite: src/app (router, layouts), src/features/<role>/*, src/api (generated client)
fake-robot/   FastAPI imitation of the Tactile robot REST API + read-only rosbridge simulation (one container per robot)
docs/         context/, IMPLEMENTATION_OUTLINE.md, PROGRESS.md, source/ (PDFs, git-ignored)
scripts/      setup_zorin.sh
.github/      CI: lint, types, tests, migrations check, OpenAPI client drift
```

## Setup script options

```
./scripts/setup_zorin.sh            # everything except Claude Code
  --with-claude                     # also install Claude Code CLI
  --no-docker | --no-node | --no-python
  --deps-only                       # tools already installed: just uv sync / pnpm install / docker pulls
  -y                                # no confirmation prompt
```

## Real robots

Only when a human asked for it, with someone at the robot who can press the emergency stop. The
default `docker-compose.yml` is pinned to the fake robots; only this command can use real ones:

```bash
docker compose -f docker-compose.yml -f docker-compose.real.yml up -d --build db mailpit backend worker frontend
```

Before that:

1. **`.env`:**
   - `ROBOT_MODE=lan` (the robots' REST API on the LAN, plus rosbridge subscriptions on port
     9090) or `cloud` (the Tactile cloud proxy, REST only). The override refuses to start without
     `ROBOT_MODE`.
   - Real `JWT_SECRET` and `FERNET_KEY`; the backend refuses placeholders with real robots.
   - `TACTILE_TOKEN_<NAME>` for each robot (cloud mode and the destination sync, B7).
2. **`backend/config/robots.yaml`** (git-ignored; copy `robots.example.yaml`) with each robot's
   address and namespace from its screen (admin → info, B7). The override mounts it read-only.
3. **A database without the fake fleet.** Robots are seeded once and never overwritten, so use
   a `POSTGRES_DB` of its own, then `docker compose ... exec backend python -m app.seed
   --no-demo-users`.
4. **Destinations:** `POST /api/v1/admin/destinations/sync` reads the robots' map from the
   Tactile cloud (`GET` only, never written back), then map buildings to destinations
   (`PATCH /api/v1/admin/buildings/{id}`).
5. **What stays off until the blockers are answered**
   ([docs/context/06-open-questions.md](docs/context/06-open-questions.md)):
   - TR4 access codes (B1);
   - charging by a parking mission (`TACTILE_CHARGE_VIA_PARKING`, B3);
   - planning creating missions (`PLANNING_ENABLED`), and the "loaded" confirmation before each
     delivery (`DISPATCH_REQUIRE_LOADED`, B10).

What the app does to a robot: `execute_mission` (only after `validate_mission()`, `loop_mission`
always false), `stop_mission` and `say`. rosbridge is subscribe-only (`battery_state`, `odom`,
`input_at_waypoint/input`); nothing is ever published. Never commit `.env`,
`backend/config/robots.yaml` or `docs/source/*.pdf`.
