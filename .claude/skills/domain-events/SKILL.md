---
name: domain-events
description: Transactional outbox, in-process event handlers, worker process, Postgres LISTEN/NOTIFY and SSE fan-out for the Savona delivery backend. Use when emitting or handling a domain event, touching app/core/outbox.py, app/workers/*, or the /stream endpoints.
---

# Domain events, outbox, workers, SSE

## Flow
```
service (API or worker)            same DB transaction
  ├─ change state
  └─ outbox.add(session, Event)  ──► outbox_events row
                                          │
worker: outbox_dispatcher (loop)          ▼
  SELECT ... FOR UPDATE SKIP LOCKED WHERE dispatched_at IS NULL ORDER BY id LIMIT 50
  for each: run registered handlers (each in its own transaction)
            mark dispatched_at (or attempts += 1, last_error)
            pg_notify('app_events', json{type, ids, audience})
                                          │
API process: LISTEN app_events (one asyncpg connection, started in lifespan)
  → in-memory broker → per-connection asyncio.Queue → SSE /customer/stream, /admin/stream
```

## Rules
- **Events are facts in the past tense**: `ParcelsArrived`, `PlanApplied`, `MissionStarted`, `RobotArrivedAtStop`, `RobotLeftStop`, `MissionFinished`, `MissionAborted`, `BatteryLow`, `ChargingCompleted`, `TimeWindowUpdated`, `RobotOffline`, `RobotError`. The full table is in `docs/IMPLEMENTATION_OUTLINE.md` §5.
- Payloads hold **IDs and small values only** (no ORM objects); serializable with `dataclasses.asdict` + UUID/datetime encoders.
- Register handlers with a decorator: `@handles(ParcelsArrived)`. Handlers must be **idempotent**, since a handler may run twice after a crash. Check the state before changing it.
- A handler that changes state emits its own events via the outbox (chains are fine; no direct handler-to-handler calls).
- Never call a robot or the planner inside an API request transaction. The API emits an event; the worker does the I/O.
- Retries: up to 5 attempts with backoff; after that `failed_at` is set and an admin alert notification is created.

## Worker process (`python -m app.workers`)
One asyncio program with tasks:
- `outbox_dispatcher`: as above, polling every 0.5 s and also woken by `LISTEN outbox_new`
- `orchestrator`: consumes planning triggers (see the `planner-integration` skill)
- `telemetry`: one task per robot (see the `robot-integration` skill)
Graceful shutdown on SIGTERM; each task restarts itself with backoff if it crashes and logs the error.
Only **one** worker instance may run (planning is serialized). Guard it with a Postgres advisory lock (`pg_try_advisory_lock(4242)`) at startup.

## SSE
- `sse-starlette` `EventSourceResponse`. Event names: `parcel.updated`, `robot.updated`, `mission.updated`, `notification.created`, `planning.run`.
- Data = `{ "type": ..., "id": ..., "data": {...small snapshot...} }`. The frontend then invalidates or patches TanStack Query caches.
- Customer stream: only events whose `audience` includes that customer's user id. Admin stream: everything.
- Auth: SSE can't send headers from `EventSource`, so accept a short-lived **stream token** (`POST /auth/stream-token` → 60 s JWT with `scope=stream`) as the query param `?token=`.
- Send a heartbeat comment every 15 s.
- Robot position events are throttled to ≤ 1/s per robot.

## Tests
- Outbox: the event row exists after commit and is absent after rollback.
- Dispatcher: a handler failure increments attempts and does not block other events.
- Idempotency: running a handler twice leaves the same state.
- SSE: a customer does not receive another customer's events.
