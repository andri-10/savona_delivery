# Admin guide (draft)

> **Draft, P6B.** Admin pages are being built: each task gives the API call the page will make.
> Account, sign-in and email settings: [README.md](README.md#accounts). Admin accounts are
> created on the server (`python -m app.cli create-admin`).

Admins are the campus staff who run the depot. You watch parcels, customers, robots, energy and
the planner, and you step in when something goes wrong. There is one admin role: every admin
can do everything below.

**Safety first.** Some actions move a robot: **Charge**, **Send home**, a **manual planning
run** (unless it is a dry run) and **Loaded** (it lets a planned trip leave). Use them only when
the robot's surroundings are clear. With the real robots, someone must stand near the robot and
be able to press its emergency stop. **Stop** is always allowed. Nothing is ever retried
automatically: if a command fails, look at the robot before you try again.

## 1. Overview and live updates

The admin pages update live: parcels, robots, missions, planning runs and alerts.

> TODO(frontend): screenshot — admin dashboard (fleet cards, open alerts, last planning run).

> **API flow**
> - `GET /api/v1/admin/stream?token=…` (see [Live updates](README.md#live-updates)) sends
>   `admin.parcel.updated`, `robot.updated`, `robot.position` (at most one per robot per
>   second), `mission.updated`, `planning.run`, `alert` and `alert.updated`.
> - `GET /api/v1/admin/system` → `{version, environment, database, robot_mode, planner_mode,
>   notify_email, energy_provider, time}`: shows whether this installation drives fake or
>   real robots.

## 2. Parcels (AD-1)

The parcel list shows, for every parcel: tracking code, customer, building, state (location),
delivery method (open shelf or locked), robot and mission, attempts, and whether it is **on
hold**. Filter by state, customer, robot, locked/open, on hold, or search by text.

The detail page adds the recipient email, the courier company, the van arrival, the shelf and
stop number, and the full timeline.

> TODO(frontend): screenshot — parcel list with filters; parcel detail with timeline.

> **API flow**
> - `GET /api/v1/admin/parcels?state=&customer_id=&robot_id=&requires_locked=&on_hold=&q=&page=&size=`
>   → page of `AdminParcelOut` (`attempts`, `on_hold`, `closed_reason`, `customer_id` null when
>   no customer matched the email).
> - `GET /api/v1/admin/parcels/{parcel_id}` → `AdminParcelDetailOut` with `timeline`.
> - The TR4 door code is never shown to admins.

### Parcels on hold (retry limit)

A parcel that failed `PARCEL_RETRY_LIMIT` times (default 2) stays at the depot **on hold**. You
get a `retry_limit_reached` alert and the customer gets a "Delivery paused" message. Decide:

- **Release** — one more delivery attempt. The planner takes it again at once. If that attempt
  fails too, it is held again (and a new alert opens).
- **Close** — finish it without a robot delivery, with a reason:
  - `returned_to_sender` — it goes back to the courier;
  - `collected_at_depot` — the customer picked it up at the depot;
  - `lost`.

Both add a timeline entry and resolve the parcel's open alerts. Closing tells the customer the
reason. You can also close a parcel that is at the depot without being on hold, or one that is
**failed** (for example it never came back with its robot), and parcels nobody can receive
(entered for an unknown email).

> **API flow**
> - `POST /api/v1/admin/parcels/{parcel_id}/release` → 200 parcel detail.
>   409 `parcel_not_on_hold`.
> - `POST /api/v1/admin/parcels/{parcel_id}/close` `{reason: "returned_to_sender" |
>   "collected_at_depot" | "lost"}` → 200 parcel detail with `state: "CLOSED"`.
>   409 `parcel_not_closable` (`details.state`): announced, planned, on a robot, or already
>   finished.

## 3. Customers and buildings (AD-2)

**Customers**: name, email, phone, building, number of parcels (all and not yet delivered) and
time windows. Open a customer to see their parcels and preferred time windows.

**Buildings**: each customer belongs to a building, and each building must be **mapped to a
robot destination** (the stop outside its entrance) before parcels for it can be delivered. A
building also says which robot models may go there (`allowed_models`, for routes a TR3 or TR4
must not take: blocker B5).

> TODO(frontend): screenshot — customer detail; building list with destination mapping.

> **API flow**
> - `GET /api/v1/admin/customers?building_id=&q=&page=&size=`;
>   `GET /api/v1/admin/customers/{customer_id}` (building, parcels, time windows).
> - `GET /api/v1/admin/buildings`; `GET /api/v1/admin/buildings/{building_id}`.
> - `POST /api/v1/admin/buildings` `{name, campus_x, campus_y, destination_id?, allowed_models?}`
>   → 201. 409 `building_name_taken`.
> - `PATCH /api/v1/admin/buildings/{building_id}` (any of those fields). 422
>   `unknown_destination`, `destination_stale` (no longer on the robots' map).
> - `DELETE /api/v1/admin/buildings/{building_id}` → 204. 409 `building_in_use` while
>   customers have it.

## 4. Robot destinations (map sync)

The robots know named destinations (stops) from the Tactile cloud map. **Sync** copies that list
into the app. It only reads the cloud; it never changes the robots' map.

- New names are added, moved ones updated.
- A destination gone from the cloud is deleted if nothing uses it; otherwise it is kept and
  marked **stale**. Planning and buildings refuse stale destinations: map the building to
  another one.
- If one robot's listing could not be read, nothing is marked or deleted.

> **API flow**
> - `GET /api/v1/admin/destinations?kind=delivery|parking|charging`.
> - `POST /api/v1/admin/destinations/sync` → 200 `{status, created, updated, unchanged, stale,
>   deleted, invalid, conflicts, sources_ok, sources_failed, error}`.
>   409 `no_cloud_source` (no robot has a cloud token, B7); 502 `cloud_unavailable`.
> - `GET /api/v1/admin/destinations/sync` → last sync; 404 `no_sync_yet`.

## 5. Fleet (AD-4)

For each robot: state (idle, delivering, returning, going to charge, charging, error,
offline), battery, speed, position, current mission and route, and whether it is **on hold**.
The detail page adds health flags, the countdown while it waits at a stop, and a battery and
speed history.

> TODO(frontend): screenshot — fleet list; robot detail with the live map and battery chart.

> **API flow**
> - `GET /api/v1/admin/robots`; `GET /api/v1/admin/robots/{robot_id}` (`health`, `route`,
>   `wait_remaining_s`, `current_mission`, return and charging destination names).
> - `GET /api/v1/admin/robots/{robot_id}/telemetry?from=&to=` (default: last hour; at most 7
>   days; times with a UTC offset, else 422 `invalid_datetime`).

### Return point and charger

Each robot has a **return point** (the depot spot where every trip ends) and, usually, a
**charging base**. The seed sets them from the fleet file; with the real robots, set them to the
real map's destinations after the map sync. Only these two settings can be changed here, only
while the robot has no open trip and is neither driving nor charging, and only to destinations
that exist, are not stale and are not the same one for both. The change counts from the next trip and the next status reading; it is recorded
(who, before, after).

> **API flow:** `PATCH /api/v1/admin/robots/{robot_id}` `{return_destination_id?,
> charging_destination_id?}` (`charging_destination_id: null` removes the charger; the return
> point cannot be removed) → 200 robot detail. 409 `robot_busy`; 422 `unknown_destination`,
> `destination_stale`, `same_destination`, or any other field.

### Robot actions

| Action | What happens | Moves the robot |
|---|---|---|
| **Stop** | Sends `stop_mission` to the robot right away, whatever the app's records say. The trip ends as "stopped by admin"; its parcels go back to the depot later; the robot is put **on hold**. | Stops it |
| **Say** | The robot speaks a short text (up to 200 characters). | No |
| **Charge** | Plans a trip to the robot's charging base; the worker checks it and sends it once. When charged, the planner sends the robot back home. | Yes |
| **Send home** | Plans a trip back to the robot's return point (the depot), e.g. after a stop left it on campus. Works for a robot **on hold**; it stays on hold at the depot until you release it. | Yes |
| **Hold** | Takes the robot out of planning (with a reason). No command to the robot. | No |
| **Release** | Puts a held robot back into planning, after you checked it. A planning run follows. | Not itself, but the planner may give it a trip |

Charge and Send home are refused (409) when the robot is busy (`robot_busy`), offline
(`robot_offline`), reports a problem (`robot_unhealthy`), or has no charging / return
destination. Charge also refuses a robot on hold (`robot_on_hold`: release it first); Send home
does not, except a robot held as "loaded, not sent" (`robot_loaded`): unload it and release it
first. Send home also says
`robot_at_home`. A double click is refused too (one open mission per robot).

> **Note (B3):** on real robots Charge and Send home answer 409 `not_supported` until Tactile
> confirms that a parking trip docks the robot (`TACTILE_CHARGE_VIA_PARKING`).

> **API flow**
> - `POST /api/v1/admin/robots/{robot_id}/stop` → 200 `{robot_id, acknowledged_at,
>   had_active_mission}` after the robot answered; 502 `robot_unreachable` if it did not.
> - `POST /api/v1/admin/robots/{robot_id}/say` `{message}` → 202; 502 `robot_unreachable`.
> - `POST /api/v1/admin/robots/{robot_id}/charge` → 202 `{robot_id, action: "charge",
>   accepted_at}`; `POST /api/v1/admin/robots/{robot_id}/home` → 202 (`action: "home"`).
>   409 codes above.
> - `POST /api/v1/admin/robots/{robot_id}/hold` `{reason?}` → 200 robot;
>   `POST /api/v1/admin/robots/{robot_id}/release` → 200 robot.

## 6. Missions

A mission is one robot trip. Delivery missions stop at up to three buildings and end at the
depot; parking missions go to the charger or back to the depot. The list shows the robot,
state, stops, parcels and the times it was created, loaded, started and finished. The detail
shows every stop with its shelves, parcels, arrival/leave times and outcome.

> TODO(frontend): screenshot — mission detail with stops and outcomes.

> **API flow**
> - `GET /api/v1/admin/missions?robot_id=&state=&page=&size=`;
>   `GET /api/v1/admin/missions/{mission_id}`.

### Loaded confirmation (real robots, B10)

With the real robots, a planned delivery **waits** until the depot staff confirm the parcels
are on the right shelves. Then the worker checks the mission once more and sends it. On the fake
robots this step is skipped.

Confirm within an hour of planning (`DISPATCH_LOADING_TIMEOUT_SECONDS`, default 3600): a trip
still waiting after that is ended as never sent and its parcels go back to the planner. If that
happens (the confirmation answers 409 `mission_not_planned`), take the parcels off the robot
again. After the confirmation, the trip must leave within 10 minutes
(`TELEMETRY_PLANNED_TIMEOUT_SECONDS`), otherwise it is ended the same way. Then the robot is also put
**on hold** ("loaded, not sent: unload"): its shelves still hold parcels the app now counts as
at the depot. Unload it, then release the robot.

> **API flow:** `POST /api/v1/admin/missions/{mission_id}/loaded` → 200 mission.
> 409 `mission_not_planned` once it has left or ended.

### When a trip goes wrong

The app handles most problems by itself:
- A robot that is offline or in error for 2 minutes during a trip
  (`TELEMETRY_MISSION_GIVE_UP_SECONDS`) has its trip ended. Its parcels become **failed** and
  wait until that robot is seen back at the depot; then they are planned again.
- A planned trip that could not be sent within 10 minutes (with real robots: 10 minutes after
  the loading confirmation, or an hour without one) releases its parcels (never sent).
- A trip with **no progress for 15 minutes** (`TELEMETRY_MISSION_STUCK_SECONDS`) raises a
  `mission_stuck` alert. The app never commands the robot by itself.

Two recovery actions only change the app's records; they **never send anything to a robot** and
never resend a trip:

- **Resolve mission** — for a trip stuck in sending / sent / in progress that the robot gives
  no answer about. You say where the parcels are:
  - *at the depot* (the robot never left, or it was unloaded): they are planned again;
  - *with the robot*: they stay failed until they are back (see the next action).

  The mission ends as "resolved by admin" and the robot is put on hold. Refused while the send
  may still be in progress (`dispatch_in_progress`, wait about 30 s) or while the robot may
  still be driving (`robot_reports_mission`: stop it first, or let the app end the trip).
- **Parcels are back** — for an ended trip whose robot never reported back at the depot: you
  confirm its failed parcels are at the depot. They are planned again (or held at the retry
  limit). Parcels already on a later trip are left alone.

> **API flow**
> - `POST /api/v1/admin/missions/{mission_id}/resolve` `{parcels_at_depot: true|false}` → 200
>   mission. 409 `mission_not_running`, `dispatch_in_progress`, `robot_reports_mission`.
> - `POST /api/v1/admin/missions/{mission_id}/parcels-back` → 200 `{mission_id, parcel_ids}`
>   (the parcels moved). 409 `mission_not_aborted`, `robot_reports_mission`,
>   `parcels_not_settled` (the trip just ended: retry in a moment).

## 7. Alerts

Alerts tell you something needs a person. There is **one alert per problem**: per kind and per
parcel (or per robot). If the same problem happens again while the alert is not resolved, its
**count** and "last seen" time go up instead of a new alert appearing.

| Alert | Severity | Usually means |
|---|---|---|
| `robot_offline` | critical | A robot stopped answering. |
| `robot_error` | critical | A robot reports an error. |
| `battery_low` | warning | A robot's battery is low. |
| `dispatch_failed` | critical | A trip could not be sent to a robot. |
| `plan_rejected` | warning | A planned trip failed the safety checks and was not sent. |
| `unmatched_recipient` | warning | A parcel's email has no confirmed customer: it cannot be delivered until they sign up. |
| `retry_limit_reached` | warning | A parcel is on hold: release or close it. |
| `mission_aborted` | warning | A trip was stopped or given up: check where the robot and its load are. |
| `mission_stuck` | critical | A trip made no progress for a long time. |
| `planner_failed` | critical | The planner failed or timed out; the next trigger tries again. |
| `event_handler_failed` | critical | A background step failed repeatedly; see the worker log. |

What you do:
- **Acknowledge**: "I have seen it." It stays as one alert. If the problem happens again (or
  concerns another trip), it reopens and is shown again.
- **Resolve**: "It is dealt with." The next occurrence opens a new alert.

Some alerts resolve themselves: the retry-limit alert when you release or close the parcel, a
parcel's alerts when it is closed, a robot's `mission_stuck` alert when you resolve its
mission. A robot's `robot_offline` and `robot_error` alerts resolve themselves once it has been
online and healthy for a minute without a break (`TELEMETRY_ALERT_CLEAR_SECONDS`, counted from
its readings only: a missed answer or a gap starts over). A robot that drops out again within
the minute keeps its alert (its count goes up); one that drops out after it was resolved gets a
new alert. Each alert shows who resolved it: `admin` or `system`.

With **email notifications** on in your profile, you also get an email when an alert is
raised or reopened (not for repeats of an alert that is still open). The email names the robot
or the parcel; it is best effort, so the alert list stays the reference.

> TODO(frontend): screenshot — alert list with acknowledge/resolve buttons.

> **API flow**
> - `GET /api/v1/admin/alerts?state=&code=&robot_id=&parcel_id=&page=&size=` → page of
>   `{id, severity, code, message, robot_id, parcel_id, mission_id, state, count, at, last_at,
>   acknowledged_at, resolved_at}` (default: not resolved).
> - `POST /api/v1/admin/alerts/{alert_id}/acknowledge` → 200; 409 `alert_resolved`.
> - `POST /api/v1/admin/alerts/{alert_id}/resolve` → 200 (repeating it is fine).

## 8. Planning (AD-5)

The planner runs by itself when something changes: parcels arrive, a trip ends or a robot
leaves a stop, a robot becomes idle or is released, a battery is low or charged, a customer
changes time windows, a parcel is released, the energy settings change. Triggers that arrive
close together are merged into one run (about 2 s). It also re-checks every 10 minutes while
parcels wait (`PLANNING_RESCAN_MINUTES`). A robot is offered to the planner only after it has
been idle and healthy for 20 s.

Every run is stored: its triggers, status (`RUNNING`, `SUCCEEDED`, `SKIPPED`, `REJECTED`,
`FAILED`), duration, the missions it created, the parcels it assigned, charging decisions, and
the full planner request and answer. Every planned trip is checked again by the app before it is
sent (capacity, locked parcels only on the TR4, battery, destinations); a trip that fails the
checks is not sent and raises `plan_rejected`.

**Manual run**: start a run yourself. Choose **dry run** to plan and check without sending
anything; otherwise robots may move.

> TODO(frontend): screenshot — planning status and run list; run detail with the request and
> response.

> **API flow**
> - `GET /api/v1/admin/planning/status` → `{state, planner_mode, current_run_id,
>   pending_triggers, last_run, last_update}`.
> - `GET /api/v1/admin/planning/runs?status=&page=&size=`;
>   `GET /api/v1/admin/planning/runs/{run_id}` (request/response JSON, validation errors,
>   missions).
> - `POST /api/v1/admin/planning/trigger` `{reason?, dry_run: false}` → 202 `{accepted_at,
>   coalesced}`. A merged run is a dry run only if every merged trigger asked for one.

> **Note (B10):** with real robots the planner only creates missions when
> `PLANNING_ENABLED=true`; otherwise every run is a dry run.

### KPIs

For a period (default: today; at most 31 days): parcels total, delivered and failed,
undelivered %, mission completion rate, average waiting time (depot arrival → robot at the
building: overall, open shelf, locked), delay after the customer's time window, travel time per robot
and for the fleet, utilization, charging time per energy level, and planner time. Definitions:
[../kpis.md](../kpis.md).

> **API flow:** `GET /api/v1/admin/planning/kpis?from=&to=` → `KpisOut`. 422 `invalid_range`.

## 9. Energy (AD-3)

There is no real energy management system yet. The app uses fixed values: four energy levels
L1–L4, each with a minimum and maximum battery charge (`e_min`, `e_max`), and a daily schedule
saying which level applies when. The page also lists the equipment (charging bases, batteries,
depot PV) and every robot's battery.

You can change the thresholds and the schedule. The schedule must cover the whole day without
gaps or overlaps (campus local time). A change makes the planner run again, since charging
decisions depend on the level in force.

> TODO(frontend): screenshot — energy page (current level, schedule, robot batteries).

> **API flow**
> - `GET /api/v1/admin/energy` → `{provider: "static", current_level, current_threshold,
>   settings, equipment, robots}`.
> - `PUT /api/v1/admin/energy/settings` `{thresholds: [{level, e_min_pct, e_max_pct}],
>   schedule: [{start, end, level}]}` → 200. 422 `invalid_energy_settings` with
>   `details.problems`.

> **Note (B3):** automatic charging trips are off (`PLANNING_AUTO_CHARGE`) and, on real
> robots, need B3. Charging is detected from the robot's battery data.

## 10. Real robots: what is different

| Topic | Fake robots (demo) | Real robots (until the blocker is answered) |
|---|---|---|
| TR4 door codes (B1) | Locked deliveries work. | Locked parcels wait at the depot. |
| Charge / Send home (B3) | Work. | 409 `not_supported`. |
| Collected vs timed out (B8) | Cautious rule plus the fake keypad. | Cautious rule; doubtful = not collected. |
| Loading (B10) | Trips leave by themselves. | Each trip waits for **Loaded**; planning creates trips only with `PLANNING_ENABLED=true`. |

The installation always shows its mode in `GET /api/v1/admin/system` (`robot_mode`).
