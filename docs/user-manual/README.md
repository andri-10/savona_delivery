# User manual (draft)

> **Draft, P6B.** The backend is done for every task described here; most web pages are still
> being built. Where a screen does not exist yet, the text says **TODO(frontend)** and gives the
> API call the page will make. Screenshots are placeholders.

This manual describes the Savona Campus Robot Delivery app: what each kind of user can do, and
what the system does in response.

| Part | For |
|---|---|
| [courier.md](courier.md) | Couriers who bring parcels to the campus depot |
| [customer.md](customer.md) | Students and staff who receive parcels |
| [admin.md](admin.md) | Campus staff who run the depot, the robots and the planner |
| This page | Everyone: accounts, sign-in, email settings, and the words used in the app |

Each task has two parts:
- **Plain steps** for the person using the app.
- An **API flow** box for the frontend and mobile developers: method, path, the important fields
  and the errors a user can meet. The full contract is in
  [../api-contract.md](../api-contract.md) and [../openapi.json](../openapi.json).

## How the system works, in short

1. A courier announces a van arrival and enters the parcels on board.
2. When the van is at the depot, the parcels are **at the depot**. The planner then decides
   which robot takes which parcels, and in which order.
3. A robot leaves the depot with up to three parcels. The customer gets a message ("on its way").
   For the TR4 robot's locked compartment, the customer can see a door code in the app.
4. The robot stops outside the customer's building and waits a few minutes. The customer takes
   the parcel (or types the door code on the TR4).
5. If nobody collects it, the parcel goes back to the depot and is tried again later. After two
   failed attempts (the default), the staff decide what happens to it.

Robots: **TR3** has open shelves (2 or 3, depending on the model). **TR4** has one locked
compartment, opened with a code. The robots drive by themselves; the app only sends them a list
of stops.

## Accounts

| Role | How to get an account |
|---|---|
| Customer | Sign up in the app, choose your building, confirm your email. |
| Courier | Sign up in the app with your company name, confirm your email. |
| Admin | Created by the system operator on the server: `python -m app.cli create-admin --email <address> [--password-stdin]`. There is no admin sign-up page. |

On a demo installation with fake robots, `python -m app.seed` also creates one verified demo
account per role (never in production).

### Sign up

1. Open the sign-up page and choose **customer** or **courier**.
2. Enter your email, a password (at least 10 characters) and your name.
   - Customers also choose their **building**: the robot delivers outside it.
   - Couriers also enter their **company name** (for example "Riviera Express").
3. You receive an email with a **6-digit code**. Enter it on the next screen.

You cannot sign in before you confirm the email.

> TODO(frontend): screenshot — sign-up form with the role choice and the building list.

**In the web app:** TODO(frontend) — sign-up and verification pages.

> **API flow**
> - `GET /api/v1/buildings` (public) → list of buildings for the form.
> - `POST /api/v1/auth/register` `{email, password, role: "customer"|"courier", display_name,
>   building_id (customers), company_name (couriers), phone?}` → 201. Sends the code by email.
>   - 409 `email_taken`: this email already has an account.
>   - 422 `unknown_building`, or a validation error (password shorter than 10, missing field).
> - `POST /api/v1/auth/verify-email` `{email, code}` → 204.
>   - 400 `invalid_code`: wrong or expired code. The code is valid for 24 hours and burns after
>     5 wrong tries. A second submit after success is also 204.

**Lost or expired code?** Use "Forgot password" (below). Setting a new password with the emailed
reset code also confirms your email.

**Parcels entered before you signed up:** a courier may enter a parcel for your email before
you have an account. It waits at the depot, unlinked. When you confirm your email, those parcels
appear in your list and can be delivered.

### Sign in and stay signed in

Enter your email and password. The app keeps you signed in for up to 7 days of activity.

- After **5 wrong passwords** for one email, sign-in for that email is blocked for 15 minutes
  (also for the real owner). Many wrong tries from one network are blocked the same way.
- Signing out ends the session on that device.

> **API flow**
> - `POST /api/v1/auth/login` `{email, password}` → 200 `{access_token, expires_in, role}`, plus
>   the refresh token as an httpOnly cookie (path `/api/v1/auth`).
>   - 401 `invalid_credentials` (same answer for an unknown email).
>   - 403 `email_not_verified`.
>   - 429 `too_many_attempts` with `Retry-After`.
> - Send `Authorization: Bearer <access_token>` on every call. The token lasts 15 minutes.
> - `POST /api/v1/auth/refresh` (cookie only) → new access token, new cookie.
>   401 `invalid_refresh_token`; 401 `refresh_token_reused` if an old cookie comes back after the
>   10-second grace window: every session of that login is then ended (possible theft).
> - `POST /api/v1/auth/logout` (cookie only) → 204. Works with an expired access token.
> - Keep the access token in memory; never store it in localStorage.

### Forgot password

1. Choose "Forgot password" and enter your email.
2. If the email has an account, you get a 6-digit reset code (valid 30 minutes).
3. Enter the code and a new password.

Afterwards every device is signed out, and open live-update connections close.

> **API flow**
> - `POST /api/v1/auth/password-reset` `{email}` → always 202, so nobody can test which emails
>   have accounts. At most 3 reset emails per email per 15 minutes (429 `too_many_attempts`).
> - `POST /api/v1/auth/password-reset/confirm` `{email, code, new_password}` → 204.
>   400 `invalid_code`.

### Profile and email notifications

Your profile shows your email, role and name. You can change:
- your display name and phone (customers and couriers);
- your **building** (customers): future deliveries go there;
- your **company name** (couriers);
- **Email notifications** (everyone): off by default.

With email notifications **on**:
- Customers get a copy by email of every message in their app inbox (parcel at the depot, on
  its way, robot at your building, delivered, delivery failed, delivery paused, parcel closed,
  parcel removed by the courier).
- Admins get an email when an admin alert is raised, or raised again after being acknowledged.
- The **TR4 door code is never sent by email**. It is shown only in the app, to the parcel's
  owner (see [customer.md](customer.md#4-door-code-tr4)).

Each email ends with a line that says how to turn emails off.

> TODO(frontend): screenshot — profile page with the email notifications switch.

**In the web app:** TODO(frontend) — profile page.

> **API flow**
> - `GET /api/v1/me` → `{id, email, role, email_verified, notify_email, customer?, courier?,
>   created_at}`.
> - `PATCH /api/v1/me` with only the fields to change: `display_name`, `phone`, `building_id`
>   (customers), `company_name` (couriers), `notify_email`.
>   - 422 `field_not_allowed`: a field of another role (e.g. a courier sending `building_id`).
>   - 422 `unknown_building`.

## Live updates

Pages that show parcels, robots or alerts update by themselves while they are open. The app
keeps one live connection (Server-Sent Events) per signed-in tab.

> **API flow**
> - `POST /api/v1/auth/stream-token` → `{token, expires_in}` (60 s to open the stream).
> - `GET /api/v1/customer/stream?token=…` or `GET /api/v1/admin/stream?token=…`.
>   The SSE `event:` name equals the payload's `type`.
> - The server sends `: heartbeat` every 15 s and closes the stream after at most 15 minutes,
>   or at once after a password reset. Reconnect with a fresh stream token and
>   `Last-Event-ID` (or `?last_event_id=`) to receive what you missed (up to 60 minutes back).
> - If the stream cannot be opened, poll the list endpoints instead.

## Errors in general

Every error answer has the same shape: `{"code", "message", "details"}`. The `message` is a
short English sentence that can be shown to the user; the `code` is stable for programs.

| Status | Meaning for the user |
|---|---|
| 401 | Not signed in, or the session expired: sign in again. |
| 403 | Your role cannot do this (or your email is not confirmed). |
| 404 | Not found. Also used for things that belong to someone else. |
| 409 | Not possible in the current state (the `code` says why; each part of the manual lists them). |
| 422 | Something in the form is wrong (`details` lists the fields). |
| 429 | Too many tries: wait and try again. |
| 502 | A robot or the Tactile cloud did not answer. |

## Glossary

### Parcel states

| State | Meaning |
|---|---|
| `ANNOUNCED` | Entered by the courier; the van has not arrived yet. |
| `AT_DEPOT` | At the campus depot, waiting for a robot. |
| `ASSIGNED` | The planner put it on a robot's next trip; not left yet. |
| `OUT_FOR_DELIVERY` | On a robot, driving to the building or waiting there. |
| `DELIVERED` | Collected by the customer from the robot. Final. |
| `FAILED` | A delivery attempt failed (not collected, or the trip was stopped). It goes back to the depot with its robot, then becomes `AT_DEPOT` again. |
| `CLOSED` | Finished without a robot delivery; an admin chose the reason. Final. |

- **On hold**: a parcel `AT_DEPOT` that failed as many times as the retry limit allows
  (`PARCEL_RETRY_LIMIT`, default 2). The planner skips it until an admin releases it for one
  more attempt or closes it.
- **Close reasons**: `returned_to_sender`, `collected_at_depot`, `lost`.
- **Delivery method**: `open` (open shelf, TR3) or `locked` (locked compartment with a door
  code, TR4). The courier marks parcels that need the locked compartment.
- **Attempts**: how many delivery trips the parcel has been on.

### Robot states

| State | Meaning |
|---|---|
| `IDLE` | Online, no mission, ready. |
| `DELIVERING` | On a delivery trip. |
| `RETURNING` | Driving back to its return point (the depot). |
| `GOING_TO_CHARGE` | Driving to its charging base. |
| `CHARGING` | At its charging base, charging. |
| `ERROR` | The robot reports a health problem. |
| `OFFLINE` | No answer from the robot for 15 s (`TELEMETRY_OFFLINE_AFTER_SECONDS`). |

**On hold** (robots): taken out of planning until an admin releases it. The system holds a
robot by itself after a trip that ended badly (stopped, error, offline, lost or refused send).

### Mission states

`PLANNED` → `DISPATCHING` (being sent) → `DISPATCHED` (the robot accepted it) →
`IN_PROGRESS` (driving) → `COMPLETED`, or `ABORTED` at any point with a reason
(`stopped_by_admin`, `stopped_on_robot`, `dispatch_failed`, `validation_failed`, `robot_error`,
`robot_offline`, `resolved_by_admin`, `unknown`).

Mission types: `delivery` (stops at buildings, then back to the depot) and `parking` (one trip to
the charger or back to the depot).

**Stop outcome**: `CONFIRMED` (collected), `TIMED_OUT` (not collected in time) or `PENDING`.
Until blocker B8 is answered the app tells the two apart with a rule based on the robot's wait
countdown; when in doubt it says `TIMED_OUT`, never "delivered".

### Customer notifications (inbox)

| Type | When |
|---|---|
| `parcel_at_depot` | Your parcel arrived at the depot (or was linked to you after sign-up). |
| `parcel_on_its_way` | A robot left the depot with it. For TR4: "see the door code in the app". |
| `robot_at_stop` | The robot is waiting outside your building. Go now: it waits only a few minutes. |
| `parcel_delivered` | You collected it. |
| `parcel_failed` | A delivery attempt failed; it goes back to the depot. |
| `parcel_held` | Delivery paused after the retry limit; the staff will contact you or try again. |
| `parcel_closed` | Closed without a robot delivery (returned to sender, collected at the depot, lost). |
| `parcel_removed` | The courier took the parcel off the delivery. |

### Admin alerts

`robot_offline`, `robot_error`, `battery_low`, `dispatch_failed`, `plan_rejected`,
`unmatched_recipient`, `retry_limit_reached`, `event_handler_failed`, `planner_failed`,
`mission_aborted`, `mission_stuck`. States: `open`, `acknowledged`, `resolved`. See
[admin.md](admin.md#7-alerts).

### Open questions that change behaviour (blockers)

Some robot details are still unknown. Until they are answered, the app plays safe:

| Blocker | What is unknown | Effect today |
|---|---|---|
| B1 | How a door code is sent to the TR4 | Locked (TR4) deliveries run on the fake robots only; on real robots locked parcels wait at the depot. |
| B3 | Whether a "parking" trip docks the robot on its charger | Charge and send-home work on fake robots; on real robots they answer 409 `not_supported`. |
| B8 | How to tell "collected" from "timed out" at a stop | A cautious rule; doubtful cases count as not collected. |
| B10 | Who loads the robot and confirms it | With real robots each delivery waits for an admin's "loaded" confirmation; planning only creates missions on real robots when switched on. |

Full list: [../context/06-open-questions.md](../context/06-open-questions.md).
