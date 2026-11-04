# Meeting questions and answers

Asked to the professor (Silvia Siri) and the planner team. The answers were written down **live** (raw notes: `docs/source/meeting-answers-raw.txt`); the manuals arrived later and **override** them.
"Resolution" is what the code must assume.

## Robots
| # | Question | Answer (meeting) | Resolution |
|---|---|---|---|
| 1 | Robot model/vendor and software stack? | Prototype robots, two types; manuals + API provided. | Tactile Robots TR3 (open shelves) and TR4 (locked compartment), ROS 2. See `03-robots.md`. |
| 2 | How does the backend talk to the robots? | APIs; the manual has everything (Python). | REST :18080 (commands + status), cloud proxy (REST via internet), rosbridge :9090 (live topics). |
| 3 | Do robots navigate autonomously? | Yes, already implemented (some bugs/tests pending). We don't program the robots. | We only send missions. |
| 4 | How is a mission sent? | We give the sequence of buildings; the robot follows it. | `execute_mission` with a list of destinations `{x,y,yaw,name}`; last = return point; max 3 delivery stops. |
| 5 | What real-time data, how often? | Position, state of charge via API; we choose the frequency. | `GET /status` polling (2–5 s) + rosbridge topics. |
| 6 | Does the robot report events (arrived, collected, back)? | Visible from the state. | Derived by the telemetry worker from status changes (index, wait time, occupied). Telling "collected" from "timed out" is open (B8). |
| 7 | Locked compartment: who sets the code? Per mission? Opening reported? | Via API; two robots have a SIM card; to check. | TR4 manual: code assigned to the mission only via API, keypad on arrival. The exact API field is unknown (B1). |
| 8 | How does charging work? | Robot docks by itself; charging state probably readable; probably undocks by itself. | Auto-docking on a charging base (AprilTag). The API trigger for charging is unknown (B3). |
| 9 | Robot or simulator access during development? | No simulator; simulate based on the API. | We build a **fake robot server** with the same API. |

## Planner
| # | Question | Answer | Resolution |
|---|---|---|---|
| 10 | Existing implementation? | Yes, Python, done by a PhD student; not our task. We only get the info. | Call it through a `PlannerClient` adapter; a local reference planner until it is available. |
| 11 | Inside our backend or separate? | Separate. | HTTP service; contract proposed in the outline §6.3 (B2). |
| 12 | Clustering method / TSP solver? | Not our concern. | — |
| 13 | Distances, coordinates? | Not our concern; coordinates are probably constants (x,y). Robot location via API, "not via WebSocket". To be clarified. | Coordinates come from the robot's map (`Destination` items in the Tactile cloud). **rosbridge is allowed** (manual wins). |
| 14 | Customer not there: wait, then? | A fixed wait time; if the customer presses OK the robot moves on, otherwise it waits the fixed period. | Matches the manual (timeout set in the portal). After the timeout the parcel stays on the robot → it returns to the depot → parcel FAILED → back AT_DEPOT and re-planned. |
| 15 | Include the baseline algorithm? | Not needed. | — |
| 16 | Which KPIs? | Later. | Start with the paper's KPIs (`02-planning-algorithm.md`). |

## Energy
| # | Question | Answer | Resolution |
|---|---|---|---|
| 17 | Real EMS with an API? | No, it does not exist. Fixed data / constants for now. | `StaticEnergyProvider` + `EnergySetting` table seeded with Table I. |
| 18 | Simulate L(t) like Table I? | Skip. | Fixed values that an admin can edit; no simulation engine. |
| 19 | Monitor only, no control? | Skipped. | Monitor only. We never control chargers or an EMS. |
| 20 | Which equipment data to show? | Later: static technical characteristics, maybe real-time data later. | `Equipment` table with JSON specs (PV, charging bases, batteries). |

## Users
| # | Question | Answer | Resolution |
|---|---|---|---|
| 21 | Students/staff? SSO? | Email + password. Later maybe a UniGe email to send confirmation codes (not UniGe SSO). | Email/password + email verification code. SMTP adapter; Mailpit in dev. |
| 22 | How do we know a customer's building? | It's in the database, not our concern. | `Customer.building_id`, chosen at registration / set by admin. |
| 23 | Couriers: drivers or companies? Manual entry or API? | Not real for now: the courier enters data manually. | Manual entry form + CSV paste. |
| 24 | Admin roles? | One ADMIN role, multiple admins allowed. | Role enum `customer` / `courier` / `admin`. |
| 25 | Notification channels? | In the web app (inbox), maybe email. | In-app inbox + live SSE; email optional (week 7). |

## Project
| # | Question | Answer | Resolution |
|---|---|---|---|
| 26 | Real robots or simulated fleet at the end? | Working demo with **real robots**, as a baseline for the future. | Fake robots for development, real robots in weeks 5–8. |
| 27 | Deliverables / evaluation? | Code, website, and a **user manual**. | `docs/user-manual/`. |
| 28 | Prototype or permanent? | Answered by 26. | Prototype that is easy to extend. |
| 29 | Server / data constraints? | Start locally, then free servers, maybe real servers later. | Docker Compose; deployable to a free host. |
