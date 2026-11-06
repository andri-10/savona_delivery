---
name: frontend-feature
description: Build or change a page in the Savona delivery React frontend (Vite, TypeScript, React Router, TanStack Query, shadcn/ui, generated OpenAPI client, SSE, Leaflet map, ECharts). Use for any work under frontend/.
---

# Frontend feature recipe

## Stack (fixed, see D14)
React 19 · TypeScript (strict) · Vite · React Router · TanStack Query v5 · Tailwind v4 + shadcn/ui · react-hook-form + zod · Leaflet/react-leaflet · ECharts (echarts-for-react) · openapi-typescript + openapi-fetch · Vitest + Testing Library · pnpm.

## Layout
```
src/
  api/            schema.d.ts (generated, do not edit) · client.ts (openapi-fetch + auth middleware) · queries/ (query key factories + hooks per area)
  app/            router.tsx · providers.tsx · layouts/{PublicLayout,CourierLayout,CustomerLayout,AdminLayout}.tsx
  components/ui/  shadcn components (added via `pnpm dlx shadcn@latest add <name>`)
  components/     shared: DataTable, StatusBadge, EmptyState, ErrorState, PageHeader, BatteryBar, RobotMap
  features/
    auth/ courier/ customer/ admin/   one folder per page: Page.tsx, components, hooks, *.test.tsx
  hooks/          useAuth, useEventStream, useRole
  lib/            format (dates in Europe/Rome), zod schemas shared by forms
```

## Steps for a new page
1. Make sure the endpoint exists in `docs/openapi.json` (see `docs/api-contract.md`). Run `pnpm gen:api:file` to refresh `src/api/schema.d.ts`. Without a backend, develop against `pnpm dev:mock`; mock data lives in `src/test/mocks/` (one file per role, typed by the schema).
2. Add query/mutation hooks in `src/api/queries/<area>.ts` with a key factory (`parcelKeys.detail(id)`).
3. Build the page with shadcn components. Every page handles **loading** (skeleton), **empty** (EmptyState with a next action), and **error** (ErrorState with retry).
4. Forms: zod schema mirrors the backend rules (e.g. time windows: ≤ 2/day, ≥ 2 h). Show server `{code, message, details}` errors next to fields.
5. Add the route in `router.tsx` under the right role layout (route guard checks `me.role`).
6. Test: at least one Vitest + Testing Library test per page, using MSW to mock the API.
7. `pnpm lint && pnpm typecheck && pnpm test`.

## Auth
- `POST /auth/login` → access token (kept **in memory** in the auth context) + refresh token (**httpOnly cookie** set by the backend, `SameSite=Lax`, path `/api/v1/auth`).
- openapi-fetch middleware adds `Authorization: Bearer`. On 401 it calls `/auth/refresh` once, then retries; if that fails it goes to the login page.
- On app start, call `/auth/refresh` silently to restore the session.

## Live updates
`useEventStream(path)`:
1. gets a stream token (`POST /auth/stream-token`)
2. opens `EventSource(path + '?token=…')`
3. on `parcel.updated` / `robot.updated` / `mission.updated` / `notification.created` / `planning.run`, patches or invalidates the matching query keys
4. reconnects with backoff

Customer pages use `/api/v1/customer/stream`, admin pages `/api/v1/admin/stream`.

## Pages (from the outline §8)
| Role | Pages |
|---|---|
| Public | Login · Register (customer chooses building / courier gives company) · Verify email · Reset password |
| Courier | Announce arrival · Arrival detail + parcel entry (table rows + CSV paste: tracking_code, recipient_email, requires_locked, weight_kg) · History |
| Customer | My parcels (list + status timeline) · Parcel detail (robot, live position, ETA, **access code** for TR4 after departure) · Time windows editor (weekly grid, ≤ 2/day, ≥ 2 h) · Inbox |
| Admin | Overview (KPI cards, alerts) · Parcels (filters: state, method open/locked, robot) · Customers · Fleet (live map + table) · Robot detail (battery chart, status flags, current mission, stop/say buttons with confirmation) · Missions · Energy (level, thresholds, equipment, battery overview) · Planning (status, runs with JSON viewer, KPIs charts, manual trigger) · Buildings ↔ destinations |

## Map
- Leaflet `CRS.Simple`. Robot positions are meters in the robot map frame.
- Get the calibration and the background image from `GET /api/v1/config/map` (`{image_url, scale_px_per_m, origin_px:[x,y], rotation_deg}`); convert in one function `robotToLatLng(x, y)`.
- Robot markers are colored by state; the route polyline comes from `mission.stops`; building markers come from destinations.

## UX rules
- Parcel states shown as human text:
  - ANNOUNCED → "Expected"
  - AT_DEPOT → "At depot"
  - ASSIGNED → "Robot assigned"
  - OUT_FOR_DELIVERY → "On its way"
  - DELIVERED → "Delivered"
  - FAILED → "Not collected – will be re-delivered"
- The access code is shown big, with a copy button, only when the API returns it. Never cache it in localStorage.
- Destructive admin actions (stop robot, trigger planning) need a confirmation dialog.
- Responsive from the start (the mobile app comes later; the web must work on phones now).
