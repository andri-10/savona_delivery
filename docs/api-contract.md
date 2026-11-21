# API contract

> **Generated** by `cd backend && uv run python -m app.export_openapi` from the FastAPI app.
> Do not edit by hand: change the routes/schemas and re-export. CI fails when this file or
> `docs/openapi.json` is stale. Frontend types: `cd frontend && pnpm gen:api:file`.

Phase 0.5: every route exists with its final shape but answers **501 `not_implemented`** (the
`details.phase` says when it is built). Mock data for the frontend: `frontend/src/test/mocks/`
(`pnpm dev:mock`).

## Conventions (D15)
- Base path `/api/v1`, JSON in snake_case, timestamps ISO-8601 UTC (`2026-11-20T10:15:00Z`).
  Time-window times are local campus time (Europe/Rome).
- Errors: always `{"code", "message", "details"}`. `401 unauthorized`, `403 forbidden`,
  `404 not_found` (also for objects owned by someone else), `409` state conflicts,
  `422 validation_error` (`details` = list of `{loc, msg, type}`), `429` rate limit.
- Lists: `?page=1&size=20` (size ≤ 100) → `{"items", "total", "page", "size"}`. Exception:
  `GET /buildings` returns a plain array (small public list for the sign-up form).
- `GET /health` answers 503 with the same `HealthOut` body (not `ErrorOut`) when the database
  is down, so monitors see which part failed.
- Auth: `Authorization: Bearer <access token>` (15 min). The refresh token is an httpOnly
  cookie (path `/api/v1/auth`), rotated by `POST /auth/refresh`.
- SSE (`/customer/stream`, `/admin/stream`): `?token=` from `POST /auth/stream-token`. The SSE
  `event:` equals the payload's `type`; `data:` is the JSON event object.
- Courier POSTs require an `Idempotency-Key` header; a retry with the same key returns the
  first response.
- Responses with secrets (tokens, TR4 access code) carry `Cache-Control: no-store`. The access
  code is returned only by `GET /customer/parcels/{id}/access-code`.
- Robots never receive anything from these endpoints directly: admin robot actions go through
  the fleet service (`stop_mission`, `say`, a validated parking mission to charge). Nothing is
  retried automatically; nothing writes to the Tactile cloud.

## Auth and account (all roles)

| Method | Path | Summary | Auth | Success | Errors | Requirements |
|---|---|---|---|---|---|---|
| POST | `/auth/register` | Sign up as customer or courier; emails a verification code | public | 201 | 409, 422 | - |
| POST | `/auth/verify-email` | Confirm the email with the 6-digit code | public | 204 | 400, 422 | - |
| POST | `/auth/login` | Access token in the body, refresh token as httpOnly cookie | public | 200 | 401, 403, 422, 429 | - |
| POST | `/auth/refresh` | Rotate the refresh cookie and return a new access token | public | 200 | 401, 422 | - |
| POST | `/auth/logout` | Revoke the refresh token and clear the cookie | public | 204 | 422 | - |
| POST | `/auth/password-reset` | Email a reset code (always 202, so emails cannot be probed) | public | 202 | 422, 429 | - |
| POST | `/auth/password-reset/confirm` | Set a new password with the emailed code; revokes all refresh tokens | public | 204 | 400, 422 | - |
| GET | `/me` | Profile and role of the current user | bearer | 200 | 401, 403, 422 | - |
| PATCH | `/me` | Update own profile, building (customers) and email preference | bearer | 200 | 401, 403, 422 | - |
| POST | `/auth/stream-token` | Short-lived token for the SSE endpoints | bearer | 200 | 401, 403, 422 | - |

## Public

| Method | Path | Summary | Auth | Success | Errors | Requirements |
|---|---|---|---|---|---|---|
| GET | `/buildings` | Delivery buildings (for registration and profile) | public | 200 | 422 | - |

## Shared configuration (any signed-in role)

| Method | Path | Summary | Auth | Success | Errors | Requirements |
|---|---|---|---|---|---|---|
| GET | `/config/map` | Map image and calibration for the live map | bearer | 200 | 401, 403, 422 | AD-4, CU-2 |

## Courier

| Method | Path | Summary | Auth | Success | Errors | Requirements |
|---|---|---|---|---|---|---|
| POST | `/courier/van-arrivals` | Announce an expected van arrival | bearer | 201 | 401, 403, 409, 422 | EV-1, CO-1 |
| GET | `/courier/van-arrivals` | Own arrivals, newest first | bearer | 200 | 401, 403, 422 | CO-1 |
| GET | `/courier/van-arrivals/{arrival_id}` | Own arrival with its parcels | bearer | 200 | 401, 403, 404, 422 | CO-1, CO-2 |
| DELETE | `/courier/van-arrivals/{arrival_id}` | Cancel an expected arrival and remove its parcels (409 once the van has arrived) | bearer | 204 | 401, 403, 404, 409, 422 | CO-1 |
| POST | `/courier/van-arrivals/{arrival_id}/arrive` | Confirm the van is at the depot → parcels AT_DEPOT, planning triggered | bearer | 200 | 401, 403, 404, 409, 422 | EV-1, CO-1 |
| POST | `/courier/van-arrivals/{arrival_id}/parcels` | Bulk add parcels (rows or parsed CSV); duplicates are reported, not re-added | bearer | 201 | 401, 403, 404, 409, 422 | EV-1, CO-2 |
| DELETE | `/courier/van-arrivals/{arrival_id}/parcels/{parcel_id}` | Remove a parcel entered by mistake (only while the arrival is expected, else 409) | bearer | 204 | 401, 403, 404, 409, 422 | CO-2 |

## Customer

| Method | Path | Summary | Auth | Success | Errors | Requirements |
|---|---|---|---|---|---|---|
| GET | `/customer/time-windows` | Own preferred delivery time windows | bearer | 200 | 401, 403, 422 | CU-5 |
| PUT | `/customer/time-windows` | Replace own time windows (≤ 2/day, ≥ 2 h, no overlap) | bearer | 200 | 401, 403, 422 | CU-5 |
| GET | `/customer/parcels` | Own parcels with current status | bearer | 200 | 401, 403, 422 | CU-1 |
| GET | `/customer/parcels/{parcel_id}` | Own parcel: timeline, assigned robot, ETA | bearer | 200 | 401, 403, 404, 422 | CU-1, CU-2 |
| GET | `/customer/parcels/{parcel_id}/access-code` | TR4 door code: owner only, only after the robot departed | bearer | 200 | 401, 403, 404, 422 | CU-4, EV-2 |
| GET | `/customer/notifications` | Own inbox, newest first ('on its way' with the TR4 code hint, delivered, …) | bearer | 200 | 401, 403, 422 | EV-2, CU-3, CU-4 |
| POST | `/customer/notifications/{notification_id}/read` | Mark one notification as read | bearer | 204 | 401, 403, 404, 422 | CU-3 |
| GET | `/customer/stream` | SSE: own parcel updates, assigned robot positions, new notifications | stream token | 200 | 401, 403, 422 | EV-2, CU-1, CU-2, CU-3 |

## Admin

| Method | Path | Summary | Auth | Success | Errors | Requirements |
|---|---|---|---|---|---|---|
| GET | `/admin/system` | Deployment info: environment, robot/planner/email modes, database | bearer | 200 | 401, 403, 422 | AD-4, AD-5 |
| GET | `/admin/customers` | Customers with building and parcel counts | bearer | 200 | 401, 403, 422 | AD-2 |
| GET | `/admin/customers/{customer_id}` | Customer with building, parcels and time windows | bearer | 200 | 401, 403, 404, 422 | AD-2 |
| GET | `/admin/buildings` | Buildings with their robot destination mapping | bearer | 200 | 401, 403, 422 | AD-2, AD-4 |
| POST | `/admin/buildings` | Create a building | bearer | 201 | 401, 403, 409, 422 | AD-2 |
| GET | `/admin/buildings/{building_id}` | One building | bearer | 200 | 401, 403, 404, 422 | AD-2 |
| PATCH | `/admin/buildings/{building_id}` | Rename, move, or map a building to a robot destination | bearer | 200 | 401, 403, 404, 409, 422 | AD-2, AD-4 |
| DELETE | `/admin/buildings/{building_id}` | Delete a building (409 while customers or parcels use it) | bearer | 204 | 401, 403, 404, 409, 422 | AD-2 |
| GET | `/admin/parcels` | All parcels with location, method and robot | bearer | 200 | 401, 403, 422 | AD-1 |
| GET | `/admin/parcels/{parcel_id}` | Parcel detail with timeline and delivery info | bearer | 200 | 401, 403, 404, 422 | AD-1 |
| POST | `/admin/parcels/{parcel_id}/release` | Release a parcel held at the retry limit for one more delivery attempt | bearer | 200 | 401, 403, 404, 409, 422 | AD-1 |
| POST | `/admin/parcels/{parcel_id}/close` | Close a parcel without a robot delivery (returned to sender, collected, lost) | bearer | 200 | 401, 403, 404, 409, 422 | AD-1 |
| GET | `/admin/robots` | Fleet: status, battery, speed, position, mission | bearer | 200 | 401, 403, 422 | AD-4 |
| GET | `/admin/robots/{robot_id}` | Robot detail: health flags, current mission and route | bearer | 200 | 401, 403, 404, 422 | AD-3, AD-4 |
| PATCH | `/admin/robots/{robot_id}` | Set the robot's return point and/or charger (no robot command) | bearer | 200 | 401, 403, 404, 409, 422 | AD-4 |
| GET | `/admin/robots/{robot_id}/telemetry` | Telemetry history for charts (default: last hour) | bearer | 200 | 401, 403, 404, 422 | AD-3, AD-4 |
| POST | `/admin/robots/{robot_id}/stop` | Stop the robot now (robot `stop_mission`), synchronously | bearer | 200 | 401, 403, 404, 422, 502 | AD-4 |
| POST | `/admin/robots/{robot_id}/charge` | Send an idle robot to its charging base (moves the robot) | bearer | 202 | 401, 403, 404, 409, 422, 502 | AD-3, AD-4 |
| POST | `/admin/robots/{robot_id}/home` | Send an idle robot back to its return point (moves the robot) | bearer | 202 | 401, 403, 404, 409, 422 | AD-3, AD-4 |
| POST | `/admin/robots/{robot_id}/say` | Make the robot speak (robot `say`); never retried automatically | bearer | 202 | 401, 403, 404, 422, 502 | AD-4 |
| POST | `/admin/robots/{robot_id}/hold` | Take a robot out of planning until released (no robot command) | bearer | 200 | 401, 403, 404, 422 | AD-4 |
| POST | `/admin/robots/{robot_id}/release` | Release a held robot back to planning (after checking it) | bearer | 200 | 401, 403, 404, 422 | AD-4 |
| GET | `/admin/missions` | Missions, newest first | bearer | 200 | 401, 403, 422 | AD-4, AD-5 |
| GET | `/admin/missions/{mission_id}` | Mission with stops, shelves, parcels and timestamps | bearer | 200 | 401, 403, 404, 422 | AD-1, AD-4, AD-5 |
| POST | `/admin/missions/{mission_id}/loaded` | Depot staff confirm the robot is loaded: the mission may leave (B10) | bearer | 200 | 401, 403, 404, 409, 422 | AD-4 |
| POST | `/admin/missions/{mission_id}/resolve` | Close a mission the robot gives no answer about (records only) | bearer | 200 | 401, 403, 404, 409, 422 | AD-4 |
| POST | `/admin/missions/{mission_id}/parcels-back` | Confirm the FAILED parcels of an aborted mission are back at the depot | bearer | 200 | 401, 403, 404, 409, 422 | AD-1, AD-4 |
| GET | `/admin/destinations` | Robot destinations (mirror of the Tactile cloud) | bearer | 200 | 401, 403, 422 | AD-4 |
| GET | `/admin/destinations/sync` | Result of the last destination sync | bearer | 200 | 401, 403, 404, 422 | AD-4 |
| POST | `/admin/destinations/sync` | Pull destinations from the Tactile cloud (read-only on the cloud) | bearer | 200 | 401, 403, 409, 422, 502 | AD-4 |
| GET | `/admin/energy` | Current EMS level, thresholds, equipment and robot batteries | bearer | 200 | 401, 403, 422 | AD-3 |
| PUT | `/admin/energy/settings` | Replace the fixed L(t) thresholds and daily schedule | bearer | 200 | 401, 403, 422 | AD-3 |
| GET | `/admin/planning/status` | Is the planner running, pending triggers, last run | bearer | 200 | 401, 403, 422 | AD-5 |
| GET | `/admin/planning/runs` | Planning runs, newest first | bearer | 200 | 401, 403, 422 | AD-5 |
| GET | `/admin/planning/runs/{run_id}` | Run with planner request/response, validation errors and missions | bearer | 200 | 401, 403, 404, 422 | AD-5 |
| POST | `/admin/planning/trigger` | Queue a manual planning run (may move robots unless dry_run) | bearer | 202 | 401, 403, 422 | AD-5 |
| GET | `/admin/planning/kpis` | KPIs over a period (default: today, at most 31 days) | bearer | 200 | 401, 403, 422 | AD-5 |
| GET | `/admin/alerts` | Admin alerts, most recent first (default: not resolved) | bearer | 200 | 401, 403, 422 | AD-1, AD-4 |
| POST | `/admin/alerts/{alert_id}/acknowledge` | Mark an alert as seen (it stays deduplicated until resolved) | bearer | 200 | 401, 403, 404, 409, 422 | AD-1 |
| POST | `/admin/alerts/{alert_id}/resolve` | Close an alert: the next occurrence opens a new one | bearer | 200 | 401, 403, 404, 422 | AD-1 |
| GET | `/admin/stream` | SSE: parcels, robots, missions, planning runs and alerts | stream token | 200 | 401, 403, 422 | AD-1, AD-4, AD-5 |

## System

| Method | Path | Summary | Auth | Success | Errors | Requirements |
|---|---|---|---|---|---|---|
| GET | `/health` | Liveness and database check | public | 200 | 422, 503 | - |

## Requirement coverage

| ID | Requirement | Endpoints |
|---|---|---|
| EV-1 | Delivery van arrival: courier announces expected/actual arrival and parcels | `POST /courier/van-arrivals`<br>`POST /courier/van-arrivals/{arrival_id}/arrive`<br>`POST /courier/van-arrivals/{arrival_id}/parcels` |
| EV-2 | Robot departure: customer notified, plus the code for a closed compartment | `GET /customer/parcels/{parcel_id}/access-code`<br>`GET /customer/notifications`<br>`GET /customer/stream` |
| CO-1 | Courier notifies they are about to arrive / have arrived at the depot | `POST /courier/van-arrivals`<br>`GET /courier/van-arrivals`<br>`GET /courier/van-arrivals/{arrival_id}`<br>`DELETE /courier/van-arrivals/{arrival_id}`<br>`POST /courier/van-arrivals/{arrival_id}/arrive` |
| CO-2 | Courier enters the parcels they carry | `GET /courier/van-arrivals/{arrival_id}`<br>`POST /courier/van-arrivals/{arrival_id}/parcels`<br>`DELETE /courier/van-arrivals/{arrival_id}/parcels/{parcel_id}` |
| CU-1 | Customer views own parcels and delivery status | `GET /customer/parcels`<br>`GET /customer/parcels/{parcel_id}`<br>`GET /customer/stream` |
| CU-2 | Customer views robot delivery info once a robot is assigned | `GET /customer/parcels/{parcel_id}`<br>`GET /config/map`<br>`GET /customer/stream` |
| CU-3 | Customer is notified when the robot is about to depart | `GET /customer/notifications`<br>`POST /customer/notifications/{notification_id}/read`<br>`GET /customer/stream` |
| CU-4 | Customer receives the access code for a closed compartment | `GET /customer/parcels/{parcel_id}/access-code`<br>`GET /customer/notifications` |
| CU-5 | Customer enters/updates preferred delivery time windows | `GET /customer/time-windows`<br>`PUT /customer/time-windows` |
| AD-1 | Parcel monitoring | `GET /admin/parcels`<br>`GET /admin/parcels/{parcel_id}`<br>`POST /admin/parcels/{parcel_id}/release`<br>`POST /admin/parcels/{parcel_id}/close`<br>`GET /admin/missions/{mission_id}`<br>`POST /admin/missions/{mission_id}/parcels-back`<br>`GET /admin/alerts`<br>`POST /admin/alerts/{alert_id}/acknowledge`<br>`POST /admin/alerts/{alert_id}/resolve`<br>`GET /admin/stream` |
| AD-2 | Customer monitoring | `GET /admin/customers`<br>`GET /admin/customers/{customer_id}`<br>`GET /admin/buildings`<br>`POST /admin/buildings`<br>`GET /admin/buildings/{building_id}`<br>`PATCH /admin/buildings/{building_id}`<br>`DELETE /admin/buildings/{building_id}` |
| AD-3 | Energy (EMS) monitoring | `GET /admin/robots/{robot_id}`<br>`GET /admin/robots/{robot_id}/telemetry`<br>`POST /admin/robots/{robot_id}/charge`<br>`POST /admin/robots/{robot_id}/home`<br>`GET /admin/energy`<br>`PUT /admin/energy/settings` |
| AD-4 | Fleet monitoring | `GET /admin/system`<br>`GET /admin/buildings`<br>`PATCH /admin/buildings/{building_id}`<br>`GET /admin/robots`<br>`GET /admin/robots/{robot_id}`<br>`PATCH /admin/robots/{robot_id}`<br>`GET /admin/robots/{robot_id}/telemetry`<br>`POST /admin/robots/{robot_id}/stop`<br>`POST /admin/robots/{robot_id}/charge`<br>`POST /admin/robots/{robot_id}/home`<br>`POST /admin/robots/{robot_id}/say`<br>`POST /admin/robots/{robot_id}/hold`<br>`POST /admin/robots/{robot_id}/release`<br>`GET /admin/missions`<br>`GET /admin/missions/{mission_id}`<br>`POST /admin/missions/{mission_id}/loaded`<br>`POST /admin/missions/{mission_id}/resolve`<br>`POST /admin/missions/{mission_id}/parcels-back`<br>`GET /admin/destinations`<br>`GET /admin/destinations/sync`<br>`POST /admin/destinations/sync`<br>`GET /config/map`<br>`GET /admin/alerts`<br>`GET /admin/stream` |
| AD-5 | Planning monitoring | `GET /admin/system`<br>`GET /admin/missions`<br>`GET /admin/missions/{mission_id}`<br>`GET /admin/planning/status`<br>`GET /admin/planning/runs`<br>`GET /admin/planning/runs/{run_id}`<br>`POST /admin/planning/trigger`<br>`GET /admin/planning/kpis`<br>`GET /admin/stream` |

## Additions beyond the outline §4 table

| Method | Path | Why |
|---|---|---|
| GET | `/admin/system` | Moved out of the public /health (P1) |
| PATCH | `/me` | Building selection and the per-user email notification switch |
| POST | `/auth/stream-token` | EventSource cannot send an Authorization header (frontend skill) |
| GET | `/buildings` | Customers pick their building at sign-up (Q22) |
| GET | `/courier/van-arrivals/{arrival_id}` | Arrival detail page with parcel entry |
| DELETE | `/courier/van-arrivals/{arrival_id}` | Courier can cancel an arrival announced by mistake |
| DELETE | `/courier/van-arrivals/{arrival_id}/parcels/{parcel_id}` | Courier can correct a wrong parcel row before arrival |
| POST | `/admin/parcels/{parcel_id}/release` | Retry limit actions (D18, P6) |
| POST | `/admin/parcels/{parcel_id}/close` | Retry limit actions (D18, P6) |
| PATCH | `/admin/robots/{robot_id}` | Real robots: return point and charger from the real map |
| POST | `/admin/robots/{robot_id}/home` | Admin send-home action (P6) |
| POST | `/admin/robots/{robot_id}/say` | Admin say action from the feature list |
| POST | `/admin/robots/{robot_id}/hold` | Out-of-service flag before planning re-sends robots |
| POST | `/admin/robots/{robot_id}/release` | Out-of-service flag before planning re-sends robots |
| POST | `/admin/missions/{mission_id}/loaded` | Loading confirmation before departure (blocker B10) |
| POST | `/admin/missions/{mission_id}/resolve` | Admin mission recovery (P6): records only, never a robot command |
| POST | `/admin/missions/{mission_id}/parcels-back` | Admin mission recovery (P6): records only, never a robot command |
| GET | `/admin/destinations` | Needed to map buildings to destinations |
| GET | `/config/map` | Map calibration (AGENTS.md frontend conventions) |
| GET | `/admin/planning/status` | AD-5 asks for the current planning status |
| GET | `/admin/alerts` | Alert dedupe and acknowledge/resolve (P6) |
| POST | `/admin/alerts/{alert_id}/acknowledge` | Alert dedupe and acknowledge/resolve (P6) |
| POST | `/admin/alerts/{alert_id}/resolve` | Alert dedupe and acknowledge/resolve (P6) |
