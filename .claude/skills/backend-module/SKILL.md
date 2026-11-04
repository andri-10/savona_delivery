---
name: backend-module
description: How to add or change a backend module in the Savona delivery FastAPI app (models, schemas, repository, service with state machine, router, migration, tests). Use for any new endpoint, entity or business rule in backend/app/modules.
---

# Backend module recipe

## Files per module (`backend/app/modules/<name>/`)
```
__init__.py
models.py       SQLAlchemy 2 typed models (Mapped[...]); table names plural snake_case
schemas.py      Pydantic v2: <Thing>Create, <Thing>Update, <Thing>Out (model_config = from_attributes)
repository.py   async query functions taking AsyncSession; no business rules
service.py      business rules, state transitions, outbox events; the only writer
router.py       APIRouter(prefix="/<role-or-area>", tags=[...]); thin: parse → call service → return
events.py       frozen dataclasses for events this module emits
```
Register the router in `app/main.py` under `/api/v1`. Import models in `app/core/models_registry.py` so Alembic autogenerate sees them.

## Steps (vertical slice)
1. **Model** + relationships, with `created_at` / `updated_at` (server defaults, UTC) on every table. Use `uuid` primary keys (`uuid7` if available, else `uuid4`).
2. **Migration**: `uv run alembic revision --autogenerate -m "<module>: <change>"`. Read the generated file and fix enums/indexes by hand. Then `uv run alembic upgrade head`.
3. **Schemas**: separate in/out models; never return ORM objects with secrets (password_hash, cloud_token, code_hash).
4. **Service** functions take `(session, *, actor, ...)` and do the work in one transaction:
   ```python
   async def confirm_arrival(session: AsyncSession, *, courier: Courier, arrival_id: UUID) -> VanArrival:
       arrival = await repo.get_for_courier(session, arrival_id, courier.id)  # raises NotFound
       transition(arrival, VanArrivalState.ARRIVED)                           # raises InvalidTransition
       arrival.arrived_at = clock.now()
       for p in arrival.parcels:
           parcel_service.mark_at_depot(p)
       outbox.add(session, ParcelsArrived(van_arrival_id=arrival.id, parcel_ids=[p.id for p in arrival.parcels]))
       return arrival
   ```
   The router dependency `get_session` commits at the end of the request (or rolls back on error).
5. **State machines** live in `app/core/state_machine.py` style: a dict `{from_state: {allowed_to_states}}` per entity plus `transition(obj, new_state)`. Unit-test every allowed and a few forbidden transitions.
6. **Router**: role guard dependency, `response_model`, status codes (201 on create), pagination via `Page[T]`. Customer/courier endpoints filter by the current user — never trust IDs from the client alone.
7. **Tests** (`backend/tests/modules/<name>/`):
   - service unit tests for rules
   - API tests with `AsyncClient` for the happy path, the auth failure (401/403), the ownership failure (404 for another user's object) and validation (422)
8. Run `uv run pytest -q && uv run ruff check . && uv run mypy app`.
9. Regenerate the frontend client if the API changed (`cd frontend && pnpm gen:api`) and commit both.

## Module map (who owns what)
| Module | Owns |
|---|---|
| identity | User, EmailCode, RefreshToken; auth endpoints; `require_role` |
| customers | Customer, TimeWindow, Building |
| logistics | Courier, VanArrival, parcel intake |
| parcels | Parcel state machine, timeline, customer/admin parcel views, AccessCode read |
| fleet | Robot, RobotDestination, Mission, MissionStop, RobotSample, ChargingSession |
| energy | EnergySetting, Equipment, energy overview |
| planning | PlanningRun, orchestrator service, validation, KPIs |
| notifications | Notification inbox, SSE streams, Notifier fan-out |

## Rules worth repeating
- Time windows: max 2 per customer per day, each ≥ 2 h, no overlap, start < end, stored as local campus time (Europe/Rome) with the date or weekday; compare in UTC.
- Parcel `tracking_code` is unique per courier company; recipients are matched by email. If no customer has that email, the parcel is kept with `customer_id = null` and the state `ANNOUNCED`, and the admin is alerted.
- Courier POSTs accept an `Idempotency-Key` header; store key + response hash for 24 h.
