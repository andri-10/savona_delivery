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

The stack always starts with `ROBOT_MODE=fake`. Real robots (`lan` / `cloud`) are used only when
a human decides so, with someone next to the robot (see AGENTS.md, hard rules).

## Layout

```
backend/      FastAPI app: app/core, app/modules/*, app/adapters/*, app/workers; migrations/ (Alembic); tests/
frontend/     React + TS + Vite: src/app (router, layouts), src/features/<role>/*, src/api (generated client)
fake-robot/   FastAPI imitation of the Tactile robot REST API (one container per robot)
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

## Before the real robots (week 5)

Fill in `TACTILE_TOKEN_*` and the robot IPs/namespaces, and resolve blockers B1–B9
([docs/context/06-open-questions.md](docs/context/06-open-questions.md)). Never commit `.env` or
`docs/source/*.pdf`.
