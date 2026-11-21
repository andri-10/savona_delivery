# KPIs: how each number is computed

`GET /api/v1/admin/planning/kpis?from=…&to=…` (admin only). The period defaults to today in campus time (Europe/Rome) until now, and is limited to 31 days. `from` and `to` need a UTC offset.

Every value comes from our own records, never from the planner:
- parcels and their timeline;
- missions and their stops;
- telemetry samples;
- charging sessions;
- planning runs.

Code: `backend/app/modules/planning/views.py` (`kpis`), using read functions of the fleet, parcels, customers and energy modules.

The paper (Tessore, Bozzi, Pasquale, Siri, ITSC 2026, §IV.A) names four performance indicators:
1. average parcel waiting time, overall and per parcel class;
2. total travel time for each robot and for the fleet;
3. percentage of undelivered parcels and number of failed deliveries;
4. distribution of charging time under each EMS energy convenience level.

The project brief adds delivery delays, resource utilization, mission completion rate, planner execution time and last update.

## Parcels

| Field | Definition | Source |
|---|---|---|
| `parcels_total` | Parcels that **arrived at the depot** in the period (`parcels.arrived_at`). | paper: parcels of the day |
| `parcels_delivered` | Of those, parcels now `DELIVERED`. | |
| `undelivered_pct` | `100 × (parcels_total − parcels_delivered) / parcels_total`; 0 when no parcel arrived. | paper: "percentage of parcels not delivered on the same day" |
| `parcels_failed` | Failed delivery attempts: `FAILED` entries in the parcel timelines during the period. A parcel that failed twice counts twice. | paper: "failed deliveries … when a robot reaches the destination building but cannot complete the operation" |

## Waiting time (`avg_waiting_time`)

> "average parcel waiting time, defined as the interval between parcel arrival at the depot and robot arrival at the destination building" (paper, §IV.B)

For every mission stop the robot **reached in the period** (`mission_stops.arrived_at`), each parcel on that stop contributes `stop.arrived_at − parcel.arrived_at`.
- `overall_s`: the mean over all of them.
- `open_s` / `locked_s`: the means per parcel class (open shelf / TR4 locked compartment).
- Each is null when there is no value.

A parcel that is re-planned after a failed attempt contributes once per stop reached, measured from its first depot arrival. This is the time the customer really waited.

## Travel time (`fleet_travel_time_s`, `robots[].travel_time_s`)

> "total travel time for each robot and for the entire fleet" (paper)

This is mission time: from the moment the robot accepted the mission (`started_at`, set at dispatch) to the moment it was back and the mission ended (`finished_at`).
- It includes driving and waiting at the stops, as in the paper's energy model (moving and waiting both use the robot).
- Missions that overlap the period are clipped to it, and missions still running count up to now.
- The fleet value is the sum over robots.
- Every robot is listed, idle ones with 0.

## Utilization (`robots[].utilization`)

Brief: "resource utilization". The paper has no definition. We use **mission time / online time** in the period, capped at 1.
- **Online time** comes from the telemetry samples (`robot_samples`). The worker stores about one sample every `TELEMETRY_SAMPLE_SECONDS` (10 s) per robot, also while the robot is unreachable, in which case the sample's state is `OFFLINE`.
- Online time is the sum of the gaps between consecutive samples whose earlier sample is not `OFFLINE`.
- Gaps longer than three sample periods (the worker was down) are not counted.
- Without samples the utilization is 0.

`robots[].missions` is the number of missions that overlap the period.

## Completion rate (`completion_rate`)

Brief: "mission completion rate". Missions **started** in the period that ended `COMPLETED`, divided by all missions started in the period:
- aborted missions, stopped missions and refused dispatches are not completed;
- missions refused by validation never started, so they are not counted;
- the rate is 0 when none started.

## Delivery delay (`avg_delivery_delay_s`)

Brief: "delivery delays". This uses parcels collected in the period: stops left `CONFIRMED`, with `arrived_at` in the period. For each such parcel whose customer has time windows on that day (campus time):
- **0** if the robot arrived inside a window, or before the day's first window;
- otherwise the time from the end of the last window that had already closed to the robot's arrival.

The value is the mean of these delays. It is null when no collected parcel's customer had windows; customers without windows are available all day and never late.

Approximation: the customer's **current** windows are used, because window changes are not kept as history.

## Charging time per EMS level (`charging_per_level`)

> "distribution of charging time under each EMS energy convenience level" (paper)

- **Charging sessions** (`charging_sessions`) are recorded from robot state changes. A session opens when the robot enters `CHARGING`, which telemetry detects at the charging base (see B3), and closes when the robot leaves that state.
- Each session, clipped to the period (open sessions up to now), is split over the **L(t) level in force at each moment**.
- The level comes from the EMS settings version valid at that moment. Settings are versioned, so a later change does not rewrite the past.
- All four levels are always listed, in seconds.

## Planning

| Field | Definition |
|---|---|
| `planning_runs` | Planning runs started in the period (any status, dry runs included). |
| `planner_avg_ms` | Brief: "planner execution time". The mean `duration_ms` (snapshot + planner + checks + apply) of runs that **called the planner**: `SUCCEEDED` and `REJECTED` runs with a planner answer (a run that only sent a robot home from its charger is left out), and `FAILED` when the planner itself failed (error text starting with "planner"; an internal error before the call does not count). `SKIPPED` runs (no idle robot) never call it and are left out. Null when there are none. |

The "last update" of the brief is `GET /admin/planning/status` (`last_update`, last run).

## Where the EMS level comes from

L(t) and its thresholds e_min(L) and e_max(L) come from the energy module:
- `GET /admin/energy`;
- `PUT /admin/energy/settings`;
- `StaticEnergyProvider`, since there is no real EMS.

The thresholds are Table I of the paper as % of the battery: 5/75, 10/85, 15/95 and 20/100 % (27/402 … 107/537 Wh of 537 Wh). The default daily schedule is an assumption:
- two-hour slots as in the paper (except the night block, 00:00–06:00, which is one longer slot);
- shaped like rooftop photovoltaics: level 1 at night, 2 early morning and evening, 3 mid-morning and late afternoon, 4 from 10:00 to 16:00.

Admins replace both.
