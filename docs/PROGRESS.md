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

## Phase 0.5 — API contract skeleton (review before P1)
- [x] Schemas + routes for every outline §4 endpoint (53 operations incl. 8 additions, each with an `x-added` reason): role guards (`require_role`, stream guard), status codes, `Page[T]`, `{code,message,details}` errors, `Idempotency-Key` on courier POSTs, typed SSE event unions. Bodies answer 501 `not_implemented` with `details.phase`.
- [x] `uv run python -m app.export_openapi` → `docs/openapi.json` + generated `docs/api-contract.md` (per-role tables, requirement coverage, additions); `--check` in CI and in pytest. Frontend `pnpm gen:api:file` builds the client from the file.
- [x] Typed MSW mocks for all endpoints (`frontend/src/test/mocks/`: auth, courier, customer, admin + shared demo data); `pnpm dev:mock` / `VITE_USE_MOCKS=true`; tests check every operation has a mock; production builds refuse mocks and drop the worker file.
- [x] `docs/api-contract.md`: endpoint table per role with EV/CO/CU/AD IDs; every brief requirement covered (tested).

**P0.5 verification (2026-11-06):** e2e-verifier: all static checks, tests (backend 78 → 86 after review fixes, fake-robot 5, frontend 7), `export_openapi --check`, `gen:api:file` no diff, contract review a–g PASS. Robot-safety review: no critical; 2 high fixed (stop is synchronous and never refused because of our DB state; charge documented as validated, locked per robot, never retried, `not_supported` on real robots until B3), mediums fixed in the contract (no-store on secrets, typed notification payload without the code, enum abort/alert codes, token-free access logs in uvicorn + nginx, stricter secrets tests). **Not run in this session:** docker (`docker compose up --build`, frontend image build, nginx config) and the MSW worker in a real browser — the session ran in a sandbox without docker or a browser.

**Contract amendment (2026-11-06, after human review):** courier corrections — `DELETE /courier/van-arrivals/{arrival_id}` (cancel while `expected`, removes its parcels) and `DELETE /courier/van-arrivals/{arrival_id}/parcels/{parcel_id}` (only while the arrival is `expected`); both 204, 409 `already_arrived` after arrival, 501 stubs until P2, MSW mocks added. Decided for P2: parcels with an unknown `recipient_email` are linked automatically when a customer registers with that email (no admin endpoint needed). Checks: backend 88 passed, frontend 7 passed, lint/types clean, `export_openapi --check` and `gen:api:file` in sync.

**For P1/P2 implementers (from the reviews):** stream tokens are a separate token type with ~60 s TTL (add `STREAM_TOKEN_SECONDS`), streams close after ≤ 15 min and on logout; `PlanningRunOut.error` and robot `error_message` must be sanitized (no URLs/IPs); destinations sync marks vanished rows stale, never deletes rows used by active missions; customer SSE positions only for robots carrying the caller's parcels.

## Phase 1 — Identity (D10)
- [x] User, EmailCode, RefreshToken, AuthEvent models + migration; minimal Building/Customer (customers) and Courier (logistics) profiles owned by their modules.
- [x] register / verify-email / login / refresh / logout / password reset + confirm / `GET`·`PATCH /me` / stream-token: argon2, JWT access 15 min (time checked against `Clock`), rotating refresh cookie (httpOnly, SameSite=Lax, path `/api/v1/auth`) with family revocation on reuse (10 s grace for concurrent tabs), 6-digit codes HMAC-hashed, 5 tries, replaced by newer codes. `GET /buildings` implemented (needed by sign-up).
- [x] Real `require_role` / stream guards (user reloaded per request: role changes and deletions apply at once), login throttling per email (5/15 min) and IP (20/15 min) with `Retry-After`, reset throttling (3/15 min per email), Notifier: SMTP (Mailpit) + log adapter, emails sent after commit.
- [x] Admin bootstrap: `uv run python -m app.cli create-admin --email … [--password-stdin]` (also `docker compose exec backend python -m app.cli …`).
- [x] Public `/health` reduced to `status, database, version, time`; deployment details in admin-only `GET /admin/system`.
- [ ] Frontend: login, register (customer/courier), verify, reset, role-based layouts and guards

**P1 backend notes for the frontend developer (2026-11-06):**
- **Contract changes** (re-exported, `src/api/schema.d.ts` regenerated): `HealthOut` lost `environment`, `robot_mode`, `planner_mode`; new `GET /api/v1/admin/system` → `SystemInfoOut`. **Frontend follow-up done (2026-11-06, `fix(frontend): follow /health contract change`):** "Robots" row removed from `LandingPage.tsx` (and its "Simulated" assertion/fixture fields in `LandingPage.test.tsx`), the 3 fields dropped from the `/health` mock in `test/mocks/auth.ts`, MSW handler for `GET /api/v1/admin/system` added in `test/mocks/admin.ts`. `pnpm lint`/`typecheck` clean, 7 tests pass, `docker compose build frontend` OK. No auth request/response shape changed.
- Error codes: `email_taken` 409, `unknown_building` 422, `invalid_code` 400 (wrong/expired/replaced/5 tries), `invalid_credentials` 401, `email_not_verified` 403, `too_many_attempts` 429 + `Retry-After`, `invalid_refresh_token` / `refresh_token_reused` 401 (cookie cleared), `field_not_allowed` 422 (`details.fields`), `forbidden` 403, `unauthorized` 401.
- There is no "resend verification code" endpoint: a user without a code uses **Forgot password** — the reset confirmation also verifies the email (prevents pre-registration takeover).
- Verify-email is idempotent for an already verified account (204). Login emails are case-insensitive.
- Customer sign-up needs a building; a fresh database has none until the admin buildings CRUD (P2). Tests use factories.

**P1 backend verification (2026-11-06):** e2e-verifier: "P1 backend verified" — static checks, 142 tests, migrations, contract sync, docker stack, and a live auth run against :8000 + Mailpit (sign-up, verify, cookie flags, role guards 401/403, refresh rotation + reuse → family revoked, 429 + `Retry-After`, reset via Mailpit, stream-token separation, CLI admin, no secrets in logs). Its security notes were then fixed: access tokens issued before a password reset are rejected (`users.tokens_valid_after`), code hashes compared in constant time, `FORWARDED_ALLOW_IPS` narrowed from `*` to private ranges, SSE stubs answer 501 instead of 500 (the error moved out of the generator) → 144 tests; smoke re-run 19/19. Earlier own run: backend ruff/format/mypy clean, 142 pytest passed, `alembic upgrade/downgrade/upgrade` + `alembic check` clean, `export_openapi --check` OK. Docker: stack (minus frontend, see above) up and healthy; scripted smoke against :8000 + Mailpit passed 19/19 (register → code from Mailpit → verify → login → `/me` → refresh → role 403s → logout → reset via Mailpit → CLI admin → `/admin/system`); no tokens/codes in container logs.

## Phase 2 — Customers, logistics, parcels, events
- [x] Building, Customer (building), TimeWindow (≤ 2/day, ≥ 2 h) + endpoints: public `GET /buildings`, admin CRUD with destination mapping (409 `building_in_use` / `building_name_taken`, 422 `unknown_destination`), `GET /admin/destinations` (read-only list; cloud sync stays P5), time windows GET/PUT (weekday or date, Europe/Rome, whole minutes, dates not in the past; dated windows replace that weekday's windows on that date — for P4), admin customers list (filters `building_id`, `q` on name/email) + detail. `python -m app.seed` loads `app/seed_data/campus_map.json` (9 destinations, 5 mapped buildings; also mounted into the fake robots).
- [x] Courier, VanArrival (expected → arrived), bulk parcel entry (idempotent) + endpoints: duplicates per courier company reported, `Idempotency-Key` replays the first response for 24 h (409 `idempotency_conflict` for another body), parcels added after arrival go straight to AT_DEPOT, cancel/remove only while `expected` (409 `already_arrived`), recipients matched to *verified* customers only.
- [x] Parcel state machine + timeline: `parcels.service` transition helpers (`mark_at_depot`, `assign`, `unassign`, `start_delivery` (+attempt), `deliver`, `fail`, `return_to_depot`), 409 `invalid_transition` otherwise, timeline ordered by insertion; customer views (owner-only, 404 otherwise) and admin views with filters. Unmatched recipients: stored unlinked, linked when that customer verifies (code or password reset), `is_plannable()` false while unlinked.
- [~] Outbox + dispatcher + handler registry; LISTEN/NOTIFY fan-out; SSE endpoints — **part A done:** `core/outbox.py` rows in the same transaction (`ParcelsArrived`, `ParcelStateChanged`, `ParcelLinkedToCustomer`, `TimeWindowUpdated`, `VanArrivalAnnounced`, `VanArrivalCancelled`). Dispatcher, LISTEN/NOTIFY, SSE: part B.
- [ ] Notifications inbox (part B)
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
| B1 | backend/app/modules/parcels/schemas.py:77 | Access code format `^\d{6}$` (D13); confirm the TR4 keypad format before field tests. |
| B1 | backend/app/core/config.py:65 | `TACTILE_ACCESS_CODE_FIELD` unset → None; validator rejects core mission keys (`loop_mission`, `destinations`, `mission_type`). P4: locked TR4 missions on real robots must raise `NotSupported` while it is None. |

## Problems / notes
- **docker compose `.env` quirk (fixed 2026-11-06):** compose reads `KEY=   # comment` as the value `"# comment"`. `.env.example` now keeps comments for blank values on their own line, and Settings treats `#…` values as unset. Existing `.env` files still have the old `TACTILE_ACCESS_CODE_FIELD=   # blocker B1…` line: harmless now, but worth moving the comment.
- **Tests checked zero routes (fixed 2026-11-06):** in FastAPI 0.16x `app.routes` holds lazily included routers, so the P0 route-guard test iterated no `APIRoute`s and passed vacuously. Tests now flatten with `fastapi.routing.iter_route_contexts`, assert the route count equals the OpenAPI operation count, and have a negative test.
- **Login throttling behind nginx:** compose trusts `X-Forwarded-For` only from private ranges (nginx). **Fixed 2026-11-06:** `frontend/nginx.conf` now sends `X-Forwarded-For $remote_addr` (it used to append to the client's header, so the first entry was spoofable); checked: a request through :8080 with a forged `X-Forwarded-For` is logged by the backend with the real client address. Still open for P6: production must not publish :8000. In dev, direct calls to :8000 come from the docker gateway (trusted), so the per-IP limit is spoofable there; the per-email limit always applies.
- **Accepted auth trade-offs (P1 review):** 5 wrong passwords lock an email for 15 min (also for its owner); `POST /auth/register` answers 409 `email_taken`, so it reveals registered emails (reset does not); a rotated refresh token replayed within the 10 s grace window gets a new token instead of revoking the family; access tokens stay valid up to 15 min after logout or refresh-reuse revocation (only a password reset cuts them at once); the cookie `Secure` flag needs `APP_ENV=prod` or `COOKIE_SECURE=true` in any deployment.
- **P2A decisions / notes (2026-11-09):**
  - Unmatched-recipient linking is a direct service call from `identity.service` on verification (not an event handler) so it works before the dispatcher exists; it also emits `ParcelLinkedToCustomer`.
  - Fixed a P1 bug: `tokens_valid_after` (1 s resolution) rejected a login made in the same second as a password reset. Replaced by a `token_version` claim (`ver`) bumped on reset; migration `0ef0ff409873`.
  - Contract: shapes unchanged; one description added (parcel intake). `schema.d.ts` regenerated; frontend lint/typecheck/tests green.
  - Assigned robot, stop/shelf, ETA, access-code availability and the admin `robot_id` filter are `TODO(P4)` in `parcels/service.py` (null/false/empty until planning exists).
  - Retry limit (D18) is counted (`attempts`) but enforced by planning in P6.

**P2A verification (2026-11-09):** e2e-verifier "P2A verified": static checks, 220 tests, migrations, contract sync, docker (8 services, frontend image, seed idempotent 5 buildings / 9 destinations), live flow through nginx + Mailpit 94/94 (sign-ups, time-window rules, idempotent announce/intake, duplicates, matching, owner 404s, arrive/cancel/remove 409s, linking on verification, admin filters, building CRUD + 409, outbox rows undispatched). Its extra probes found two 500s, fixed afterwards: time-zone-aware times in time windows (now 422) and two concurrent intakes of one tracking code (`pg_advisory_xact_lock` per company; the loser now reports a duplicate). Also fixed: parallel requests with the same `Idempotency-Key` wait and replay instead of 409; problems sorted by index; `ParcelRemoved` emitted when a courier deletes parcels. 222 tests; race probe re-run on docker: 4×5 parallel same-key announces all 201 with 5 arrivals, 6/6 parallel same-code intakes = one created + one duplicate, no unhandled errors.

**Open review notes (not fixed, decide later):**
- Duplicate detection is scoped by the courier's self-chosen `company_name` (changeable via `PATCH /me`): a courier could probe another company's tracking codes or dodge its own duplicates by renaming. Consider an admin-managed company list.
- FK cascades couriers → van_arrivals → parcels: deleting a courier user would delete in-flight/delivered parcels and their history. There is no user deletion endpoint today; revisit before adding one (soft delete).
- An idempotent replay after the resource was cancelled returns the stored 201 (Stripe-style); documented, not changed.
- `delete_building` checks for customers without a lock; a concurrent sign-up into that building would end in a FK error (500) instead of 409. Rare admin action; left as is.
- Linking a parcel to a customer adds no timeline entry (only the `ParcelLinkedToCustomer` event); the intake field `customer_matched` says "admin alerted", but admin alerts arrive with the inbox (part B).
- **Session environment (2026-11-06, P0.5):** this session ran in a sandbox (VS Code Flatpak) without `docker`; pnpm resolved a different store than `node_modules` was installed with (`pnpm add ... --store-dir ~/.local/share/pnpm/store` worked). Re-run the docker checks on the host.
- **Open from the P0 safety review (decide later):**
  - (P3/P5) compose takes `ROBOT_MODE` from `.env`, so a `.env` left on `lan` after a field test would make `docker compose up` talk to real robots. Not pinned to `fake` because the definition of done requires switching modes with `.env` only. Proposal for P5: a separate `docker-compose.real.yml`, and robots config pointing at `fake-robot-N:18080` by default.
  - (P3/P4) the log redaction only knows env secrets; add `register_secret()` for DB-stored robot tokens; never log TR4 access codes.
  - ~~(P1) `/api/v1/health` is public and shows `environment`/`robot_mode`/`planner_mode`~~ done in P1: `GET /admin/system`.
  - (P3) backend status parser must accept an empty/unknown `last_mission_type` (the fake returns `""` when idle; the real idle value is unknown, B8).
