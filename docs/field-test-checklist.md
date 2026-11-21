# Field-test checklist: week 5, real robots on the campus LAN

For the backend developer running the session, the person standing at the robot, and the
supervisor. Goal: answer the open blockers ([06-open-questions.md](context/06-open-questions.md))
that only the real robots can answer, without the app ever moving a robot on its own.

Print it, tick the boxes, and write every observed value in the margins. Copy the answers into
`06-open-questions.md` and `PROGRESS.md` after the session.

## Rules for the whole session

- **One person at the robot** with the emergency stop in reach, for every step marked **[GO]**.
  The operator at the laptop does a [GO] step only after that person says "go" out loud, and
  stops at once when they say "stop" (physical emergency stop first, then
  `POST /admin/robots/{id}/stop`).
- **Every robot is on hold** from the moment it appears in the app. Planning never offers a
  held robot. Release exactly one robot, for the one step that needs it, then hold it again.
- The app may only send `execute_mission` (validated first, `loop_mission: false`),
  `stop_mission` and `say`. Nothing is ever published on rosbridge (subscribe-only by code);
  no ROS package is installed; the Tactile cloud is read only (`GET /items/Destination`).
- Planning stays a dry run (`PLANNING_ENABLED` empty) except in section E, which switches it
  on and off again. With planning on, the app also sends a released robot that sits charged at
  its charger back to its return point by itself: never run section G with planning on. Each delivery waits
  for the "loaded" confirmation (`DISPATCH_REQUIRE_LOADED`, on with real robots: B10).
- TR4 door codes (B1) and charging by the app (B3) stay **off**: their code paths refuse on real
  robots. This session only collects the facts needed to switch them on later.
- If something unexpected happens: stop, hold the robot, write it down. Do not retry a mission
  "to see": a mission is never resent by the app, and must not be by hand either.

## A. Before the session (office, the day before)

- [ ] `git pull`; on the laptop all checks are green: `cd backend && uv run pytest -q`, and the
      e2e scenario on the fake robots (AGENTS.md).
- [ ] From Tactile or the robot screens (admin → info, 4-digit PIN from the portal): every
      robot's **IP address and namespace**; from the cloud portal ("Robot" page): every robot's
      **access token** (B7). Note them in `.env` / `backend/config/robots.yaml` only.
- [ ] `backend/config/robots.yaml` (git-ignored, copy of `robots.example.yaml`): one entry per
      real robot: `name` (also the `TACTILE_TOKEN_<NAME>` suffix), `model`, `namespace`,
      `base_url: http://<ip>:18080`, `open_shelves`, `locked_compartments`. Keep
      `return_destination: DEPOT` and `charging_destination: CHARGER_<n>` for now: they are
      placeholders that section C replaces with the real map's destinations.
- [ ] `.env` on the laptop:
  - `ROBOT_MODE=lan`;
  - a `POSTGRES_DB` of its own, e.g. `savona_field`: never the fake fleet's database;
  - generated `JWT_SECRET` and `FERNET_KEY`: the backend refuses placeholders with real robots;
  - `TACTILE_TOKEN_<NAME>` for each robot;
  - `PLANNING_ENABLED`, `DISPATCH_REQUIRE_LOADED`, `TACTILE_ACCESS_CODE_FIELD` empty;
  - `TACTILE_CHARGE_VIA_PARKING=false`.
- [ ] `docker compose -f docker-compose.yml -f docker-compose.real.yml config | grep ROBOT_MODE`
      shows `lan` for backend and worker. Do not start anything yet.
- [ ] Ask Tactile, by email, for the answers that need no robot:
  - B1: the TR4 developer manual. Which field of `execute_mission` carries the door code, the
    code format (digits, length), and whether `/status` or a topic reports the door opening.
  - B3: whether a `parking` mission to the charging base docks the robot, and how it undocks.
  - B8: the portal's wait timeout at a stop, and whether `input_at_waypoint/input` is
    published only on a customer's tap.

## B. On site, nothing moves (about 45 min)

Roles: operator (laptop), robot person (emergency stop), note taker.

- [ ] **B6, network.** The laptop is on the robots' LAN. For each robot:
      `curl -s http://<ip>:18080/status | jq .` answers (a GET: nothing moves). Note which
      network and addresses were used. Port 9090 (rosbridge) reachable: `nc -zv <ip> 9090`.
- [ ] Create the field database (an existing `db-data` volume does not create a new
      `POSTGRES_DB` by itself):
      `docker compose up -d db && docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d postgres -c "CREATE DATABASE \"$POSTGRES_DB\" OWNER \"$POSTGRES_USER\""'`
      (it answers "already exists" on a second run: fine).
- [ ] Start the stack **without fake robots**:
      `docker compose -f docker-compose.yml -f docker-compose.real.yml up -d --build db mailpit backend worker frontend`.
      `curl -s localhost:8000/api/v1/health` shows `ok`. The worker log shows
      `rosbridge <name>: subscribed` per robot (`docker compose logs worker`).
- [ ] Seed the campus and the fleet, create the admin, log in:

      docker compose -f docker-compose.yml -f docker-compose.real.yml exec backend python -m app.seed --no-demo-users
      docker compose -f docker-compose.yml -f docker-compose.real.yml exec backend python -m app.cli create-admin --email <you>   # asks for the password
      T=$(curl -s -X POST localhost:8000/api/v1/auth/login -H 'content-type: application/json' \
        -d '{"email":"<you>","password":"<pw>"}' | jq -r .access_token)
      api() { curl -s -X "$1" "localhost:8000/api/v1$2" -H "authorization: Bearer $T" -H 'content-type: application/json' ${3:+-d "$3"}; }

- [ ] **Hold every robot now:**
      `for id in $(api GET /admin/robots | jq -r '.items[].id'); do api POST /admin/robots/$id/hold '{"reason":"field test"}'; done`.
      `api GET /admin/robots | jq '.items[] | {name, state, on_hold}'`: all `on_hold: true`.
- [ ] **B7, B9.** Each robot shows `IDLE` (or `CHARGING`) with the battery the screen shows.
      Count the robots, note each TR3's variant (3 + 1 or 2 + 1 shelves) and fix
      `open_shelves` in `robots.yaml` if needed.
- [ ] **B4, shelves.** For each robot, write down which physical shelf is "top/middle/bottom"
      (destinations 1/2/3 of a delivery) and, on the TR4, where the open shelf is and whether a
      delivery can use it.
- [ ] **B8, readings at rest.** From `/status` of an idle robot: `last_mission_type`,
      `occupied`, `wait_remaining_time`; from the portal: the wait timeout at a stop (seconds).
- [ ] **B3, battery at rest.** In the worker log or the robot detail
      (`api GET /admin/robots/<id> | jq '{battery_pct, charging, health}'`): is the battery
      percentage right (0–100 in `/status`, 0–1 on `battery_state`)? Ask the robot person to
      dock one robot **from its own screen** ("Ricaricare"): does `charging` turn true, and what
      does `/status` show while docked? Undock it from the screen too. The app sends nothing here.

## C. The real map (about 20 min, nothing moves)

- [ ] `api POST /admin/destinations/sync | jq '{status, created, updated, stale, conflicts}'`:
      reads each robot's destinations from the Tactile cloud (GET only, never written).
      `api GET /admin/destinations | jq '.items[] | {name, x, y, stale}'`: the real map's
      destinations are listed; the seed's demo destinations (DEPOT, CHARGER_n, B*_ENTRANCE) are
      `stale` (kept only while something uses them).
- [ ] **Each robot's return point and charger must be real destinations** before anything
      moves. Look up the ids of the real ones, then set them per robot (no robot command; refused
      while the robot has an open mission, drives or charges; only existing, non-stale, distinct
      destinations):

      api GET '/admin/destinations?size=100' | jq -r '.items[] | select(.stale|not) | "\(.id) \(.name)"'
      api PATCH /admin/robots/<robot id> '{"return_destination_id":"<real return point id>","charging_destination_id":"<real charger id>"}' \
        | jq '{name, return_destination_name, charging_destination_name}'

      (`"charging_destination_id": null` if the robot has no known charger yet.) Check with `api GET /admin/robots/<id> | jq '{return_destination_name, charging_destination_name}'`
      and on the robot's screen. A robot still pointing at `DEPOT` must stay on hold.
- [ ] **B5, reachable points.** Walk the delivery points with the robot person and the
      supervisor: which ones each model may reach (TR3: not outdoors; TR4: not in rain). Map each
      building to its real destination and allowed models:
      `api PATCH /admin/buildings/<id> '{"destination_id":"<dest id>","allowed_models":["TR4"]}'`.
- [ ] Planning dry run: create a test courier and a test customer (sign up through the web app;
      the codes arrive in Mailpit, http://localhost:8025), announce one parcel for a building
      close to the depot, mark the van arrived. `api GET '/admin/planning/runs?size=1' | jq .`
      shows a run that created no mission (`SKIPPED` or a dry run: every robot is held). Nothing
      moves.

## D. The robot speaks (5 min)

- [ ] **[GO]** `api POST /admin/robots/<id>/say '{"message":"Prova"}'` on one robot. It speaks;
      nothing else happens.

## E. First movement: one delivery, one stop (about 30 min)

One TR3, one open-shelf parcel, the nearest delivery point. The robot person walks next to the
robot all the way.

- [ ] Restart the backend and worker with planning on, for this section only:
      `PLANNING_ENABLED=true` in `.env`, then `docker compose ... up -d backend worker`.
- [ ] `api POST /admin/robots/<TR3 id>/release`. Only this robot is released.
- [ ] Wait for the run (`api GET '/admin/planning/runs?size=1'`). The mission is `PLANNED`:
      `api GET /admin/missions/<mission id> | jq '{state, stops: [.stops[] | {seq, destination_name, shelf, is_return}]}'`.
      Check the stops and the return point against the map with the robot person.
- [ ] Put the parcel on the named shelf.
- [ ] **[GO]** `api POST /admin/missions/<mission id>/loaded`. The worker validates the mission
      against the robot's live status and sends it once. Within an hour of planning, otherwise
      the trip is released unsent (`DISPATCH_LOADING_TIMEOUT_SECONDS`).
- [ ] While it drives, note: `/status` (`occupied`, `current_destination_index`), the robot
      detail in the app (state `DELIVERING`, speed, position on the map), the worker log.
- [ ] **B8, a tap.** At the stop, the customer (or the robot person) taps "go" on the screen
      after a few seconds. Note: the worker log line `rosbridge <name>: tap seen on
      input_at_waypoint/input`, and `wait_remaining_time` when tapped. After the return,
      `api GET /admin/missions/<id> | jq '.stops'` shows the stop's `outcome` (expected:
      `CONFIRMED`) and the parcel is `DELIVERED`.
- [ ] Back at the return point: mission `COMPLETED`, the robot `IDLE`. Hold it again.
- [ ] **B8, a timeout.** Announce a second parcel for the same building (courier: van, parcel,
      arrived) and release the same robot. Check the new `PLANNED` mission's stops as before,
      put the parcel on the named shelf, then **[GO]** `POST /admin/missions/<id>/loaded`. This
      time nobody taps: the robot leaves when the countdown ends. Expected: **no** `tap seen` log line, the stop
      `TIMED_OUT`, the parcel `FAILED`, and back `AT_DEPOT` when the robot is home (D18). Also
      try the screen's "extend" (pause) once and note what `/status` shows.
- [ ] **Stop.** A third trip, prepared the same way (parcel, release, check, shelf, **[GO]**
      loaded). **[GO]** While it drives, `api POST /admin/robots/<id>/stop`. The robot stops; the
      mission ends `ABORTED` (`stopped_by_admin`); the robot is put on hold; its parcels wait as
      `FAILED` until the robot is back at its return point. Bring it back from its screen and
      note what `/status` shows on the way (`last_mission_aborted`, `last_mission_type`).
- [ ] Emergency stop (optional, with the robot person's agreement): press it while the robot
      drives. Note what `/status` reports (`error_message`, `*_is_fine`), how the app shows it
      (`ERROR`, alert), and how the robot recovers.
- [ ] **Planning off again:** hold the robot, empty `PLANNING_ENABLED` in `.env`, restart backend
      and worker (`docker compose -f docker-compose.yml -f docker-compose.real.yml up -d backend worker`).
      `api GET /admin/planning/status` and the next run show a dry run.

## F. B10: loading at the depot (10 min, discussion at the robot)

- [ ] Who loads the shelves, in which order, how long it takes for 3 parcels; who confirms
      "loaded" in the app; whether anyone stands next to the robot when a mission starts.
- [ ] Is one hour (`DISPATCH_LOADING_TIMEOUT_SECONDS`) a sensible maximum between planning and
      loading? Note the value the staff want.

## G. Only if Tactile confirmed B3 before the session (15 min)

- [ ] Agree with the supervisor first. Check that `PLANNING_ENABLED` is **empty** (end of
      section E): with planning on, the app would send the robot home from the charger by
      itself, without a [GO].
- [ ] Set `TACTILE_CHARGE_VIA_PARKING=true`, restart backend and worker, release one robot,
      **[GO]** `api POST /admin/robots/<id>/charge`. Note: does it drive to the charger and
      dock; does `battery_state` report charging; when does the app show `CHARGING`. Hold the
      robot as soon as it is docked.
- [ ] Wait until the app shows the robot `IDLE` at the charger (charged to
      `TELEMETRY_CHARGE_DONE_PCT`, or undocked from its own screen). While it is `CHARGING`,
      send-home answers 409 `robot_busy`: that is expected. Never release the robot to get
      round it (planning would move it without a [GO]).
- [ ] **[GO]** `api POST /admin/robots/<id>/home` while it is still held (send-home accepts a
      held robot and leaves it held): does it undock and drive back? Set the flag back to
      `false` before you leave.

## H. Not tested on site

- **B1, TR4 door codes.** The app refuses locked deliveries on real robots until the field is
  confirmed (`access_code_unconfirmed`). If Tactile can show a locked mission from their own
  tools, note the keypad's code length, what `/status` shows while the door is open, and
  whether the robot reports the door opening.
- **Planning with several robots** and automatic charging: after B3 and B8 are answered.

## After the session

- [ ] Hold every robot, stop the stack (`docker compose ... down`, keep the volume for the
      notes), remove `PLANNING_ENABLED` and `TACTILE_CHARGE_VIA_PARKING=true` from `.env`.
- [ ] Write the answers for B1, B3, B4, B5, B6, B7, B8, B9, B10 into
      [06-open-questions.md](context/06-open-questions.md) and the "Blocker TODOs in code" table
      of [PROGRESS.md](PROGRESS.md); open one task per code change they need (for example:
      `TACTILE_ACCESS_CODE_FIELD`, `ROSBRIDGE_TAP_CONFIRMS_STOP`, `TR4_OPEN_SHELF_ENABLED`).
- [ ] Never commit `.env`, `backend/config/robots.yaml`, the notes with IPs or tokens.
