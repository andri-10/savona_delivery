# Demo script: 10 minutes on the fake robots

For whoever presents the project (to the supervisor, at an exam, to the planner's author). It
runs the whole delivery flow on the local docker stack with the three **fake** robots
(2 × TR3, 1 × TR4), through the public API, as the web pages are still being built. Every
command below was run as written on 2026-11-21 (fresh database, `FAKE_ROBOT_TIME_SCALE=4`):
from the van's arrival to Marta's third, successful attempt took about 3 minutes. Needs `curl`
and `jq`.

What the audience should see, in order: a courier announces a van and its parcels (EV-1,
CO-1, CO-2); the planner assigns them to robots (AD-5); customers are told their parcel is on its
way, and the TR4 customer gets a door code (EV-2, CU-1–CU-4); a customer misses the robot and
the parcel comes back (D18); the admin's view of parcels, fleet, alerts, energy and KPIs (AD-1–AD-5).

Never point this at real robots: `docker compose` (without `-f docker-compose.real.yml`) pins
`ROBOT_MODE=fake`, and the `/debug` calls below exist only on the fake robots.

## Before the audience arrives (10 minutes)

```bash
# 4x real time: fast enough for 10 minutes, slow enough to follow (a stop waits 15 s instead of
# 60). Keep the variable exported for every compose command of the session: the backend and
# the worker must use the same speed as the fake robots.
export FAKE_ROBOT_TIME_SCALE=4
docker compose up -d --build                    # web :8080, API :8000, Mailpit :8025, fakes :18081-18083
docker compose exec backend python -m app.seed  # campus, fleet, energy, one demo account per role
```

`app.seed` prints the demo accounts. Their password is `DEMO_PASSWORD` from `.env`; without it,
the seed prints a random password per new account, once.

Open three browser tabs:
- **Mailpit**: http://localhost:8025 (every email the app sends);
- **API docs**: http://localhost:8000/docs (to show the contract, optional);
- **a fake robot**: http://localhost:18081/status (the JSON a real Tactile robot returns).

In one terminal, paste the helpers (the password is the one the seed printed, or `.env`'s):

```bash
export DEMO_PASSWORD='<demo password>'
API=http://localhost:8080/api/v1
login() { curl -s -X POST "$API/auth/login" -H 'content-type: application/json' \
  -d "{\"email\":\"$1\",\"password\":\"$DEMO_PASSWORD\"}" | jq -r .access_token; }
# api <token> <METHOD> <path> [json]: Idempotency-Key on every call (couriers' POSTs need one)
api() { curl -s -X "$2" "$API$3" -H "authorization: Bearer $1" -H 'content-type: application/json' \
  -H "Idempotency-Key: $(cat /proc/sys/kernel/random/uuid)" ${4:+-d "$4"}; }
fake() { curl -s -X "$2" "http://localhost:$1$3" -H 'content-type: application/json' ${4:+-d "$4"}; }
ADMIN=$(login savona-demo-admin@example.org)
COURIER=$(login savona-demo-courier@example.org)
CUSTOMER=$(login savona-demo-customer@example.org)
# Simulated customers tap "collected" on the TR3 screens 25 s (robot time) after the robot
# arrives; the TR4 customer types the door code themselves (step 4).
for p in 18081 18082; do fake $p POST '/debug/auto_tap?probability=1&after_s=25'; done; echo
fake 18083 POST '/debug/auto_tap?probability=0'; echo
api $ADMIN GET /admin/robots | jq -r '.items[] | "\(.name) \(.model) \(.state) \(.battery_pct)%"'
```

All three robots must be `IDLE`. Access tokens last 15 minutes: run the three `login` lines
again if a call answers 401.

## 1. The setting (1 min, no commands)

One FastAPI backend and one worker (outbox events, telemetry, planner), Postgres, nginx with
the React build, and here three fake robots that speak the Tactile robots' REST API. Say what
the app may do to a robot: only `execute_mission` (always validated first), `stop_mission` and
`say`; rosbridge is subscribe-only.

## 2. A second customer signs up (1 min)

Shows sign-up with email verification. The customer lives in B3 and will miss the robot (step 5).

```bash
B3=$(curl -s $API/buildings | jq -r '.[] | select(.name|startswith("B3")) | .id')
curl -s -X POST $API/auth/register -H 'content-type: application/json' -d "{\"email\":\"marta.demo@example.org\",\"password\":\"$DEMO_PASSWORD\",\"role\":\"customer\",\"display_name\":\"Marta\",\"building_id\":\"$B3\"}" | jq .
```

Show the code in Mailpit, then (with that code):

```bash
curl -s -X POST $API/auth/verify-email -H 'content-type: application/json' \
  -d '{"email":"marta.demo@example.org","code":"<6 digits from Mailpit>"}' -o /dev/null -w '%{http_code}\n'
MARTA=$(login marta.demo@example.org)
```

## 3. The courier's van arrives (1.5 min): EV-1, CO-1, CO-2

```bash
VAN=$(api $COURIER POST /courier/van-arrivals "{\"expected_at\":\"$(date -u -d '+10 min' +%FT%TZ)\",\"vehicle_plate\":\"GE 123 SV\"}" | jq -r .id)
api $COURIER POST /courier/van-arrivals/$VAN/parcels '{"parcels":[
  {"tracking_code":"DEMO-OPEN-1","recipient_email":"savona-demo-customer@example.org","weight_kg":1.2},
  {"tracking_code":"DEMO-LOCK-1","recipient_email":"savona-demo-customer@example.org","weight_kg":0.8,"requires_locked":true},
  {"tracking_code":"DEMO-MISS-1","recipient_email":"marta.demo@example.org","weight_kg":2.0}]}' | jq '.created[] | {tracking_code, state}'
# Marta will not come down when a TR3 waits at B3 (step 5): armed before the robots leave
for p in 18081 18082; do fake $p POST '/debug/no_show?destination=B3_ENTRANCE'; done; echo
api $COURIER POST /courier/van-arrivals/$VAN/arrive | jq '{status, arrived_at}'
```

The parcels move from ANNOUNCED to AT_DEPOT and each customer gets "Your parcel is at the
campus depot" (Mailpit only shows it for users who turned email notifications on; the inbox
always has it). Arriving is an event: it triggers the planner.

## 4. Planning and departure (2.5 min): AD-5, EV-2, CU-1–CU-4

Run this right after the arrival. It waits for the planner (debounce, then the robots' idle
check: about 25 s):

```bash
until api $ADMIN GET /admin/missions | jq -e '.total > 0' >/dev/null; do sleep 2; done
api $ADMIN GET '/admin/planning/runs?size=3' | jq '.items[] | {status, planner, duration_ms, missions_planned, parcels_assigned, trigger_event}'
api $ADMIN GET /admin/missions | jq '.items[] | {robot_name, type, state, stop_count, parcel_count}'
api $CUSTOMER GET /customer/parcels | jq '.items[] | {tracking_code, state, delivery_method}'
```

The open parcels ride the TR3s; the locked one can only ride the TR4 (validation rejects
anything else). The customer's inbox says "on its way"; for the TR4 parcel it links to the door
code instead of containing it. The code exists only from the departure until the mission ends,
and only its owner gets it (anyone else: 404):

```bash
api $CUSTOMER GET /customer/notifications | jq '.items[] | {type, title, code_link: .payload.access_code_url}'
LOCK=$(api $CUSTOMER GET /customer/parcels | jq -r '.items[] | select(.tracking_code=="DEMO-LOCK-1") | .id')
api $CUSTOMER GET /customer/parcels/$LOCK | jq '{state, robot, access_code_available}'   # CU-2
CODE=$(api $CUSTOMER GET /customer/parcels/$LOCK/access-code | jq -r .code); echo "door code: $CODE"
api $MARTA GET /customer/parcels/$LOCK/access-code | jq .code                             # not hers
```

Show http://localhost:18083/status: the TR4 drives to B1. When it waits there, the customer types
the code on its keypad (this waits for the robot, then types a wrong code and the right one):

```bash
until fake 18083 GET /status | jq -e '.wait_remaining_time > 0' >/dev/null; do sleep 1; done
fake 18083 POST /debug/tap '{"code":"000000"}'; echo      # wrong code: the door stays shut
fake 18083 POST /debug/tap "{\"code\":\"$CODE\"}"; echo   # opens; the robot heads home
```

## 5. A missed delivery (start now, results in 3 min): D18

Marta did not come down: the TR3 waits at B3 until its timeout, finishes its route and brings
the parcel back. The parcel goes OUT_FOR_DELIVERY → FAILED → AT_DEPOT, Marta is told, and the
planner sends it again. After `PARCEL_RETRY_LIMIT` (2) misses it stays at the depot **on hold**,
the admin gets a `retry_limit_reached` alert and Marta a "delivery paused" message. Show step 6
while it happens, then:

```bash
until api $ADMIN GET '/admin/parcels?on_hold=true' | jq -e '.total > 0' >/dev/null; do sleep 5; done; sleep 3
api $MARTA GET /customer/notifications | jq '.items[] | .title'
api $ADMIN GET '/admin/parcels?on_hold=true' | jq '.items[] | {tracking_code, state, attempts, on_hold}'
api $ADMIN GET /admin/alerts | jq '.items[] | {code, severity, state, count, message}'
```

The admin decides: one more attempt (`release`), or `close` it (e.g. returned to the sender).
Marta will be there this time:

```bash
MISS=$(api $ADMIN GET '/admin/parcels?on_hold=true' | jq -r '.items[0].id')
fake 18081 DELETE /debug/no_show; fake 18082 DELETE /debug/no_show; echo
api $ADMIN POST /admin/parcels/$MISS/release | jq '{state, on_hold, attempts}'
```

About a minute later `api $MARTA GET /customer/parcels | jq '.items[] | {tracking_code, state}'`
shows it DELIVERED, and the alert is resolved.

## 6. The admin's view (2 min): AD-1–AD-5

```bash
api $ADMIN GET '/admin/parcels?size=10' | jq '.items[] | {tracking_code, state, customer_name, building_name, delivery_method, robot_name, attempts}'
api $ADMIN GET /admin/customers | jq '.items[] | {display_name, building_name, parcel_count, active_parcel_count, time_window_count}'
api $ADMIN GET /admin/robots | jq '.items[] | {name, state, battery_pct, speed_mps, x, y}'
api $ADMIN GET /admin/energy | jq '{current_level, current_threshold, robots}'
api $ADMIN GET /admin/planning/kpis | jq '{parcels_total, parcels_delivered, completion_rate, avg_waiting_time, fleet_travel_time_s, planner_avg_ms}'
```

Then the safety story: everything a robot does comes from a validated mission, plus two direct
commands, each sent once and never retried: stop, and say.

```bash
ROBOT=$(api $ADMIN GET /admin/robots | jq -r '.items[] | select(.name=="tr4-1") | .id')
api $ADMIN POST /admin/robots/$ROBOT/say '{"message":"Hello Savona"}' | jq .
```

## Plan B: the automated scenario (2.5 min)

If anything above stalls, run the end-to-end scenario on a clean database; it prints one line
per step (17 steps: sign-ups, van, planning, codes, keypad, deliveries, two misses, hold,
release, emails, KPIs, charging decision):

```bash
export FAKE_ROBOT_TIME_SCALE=10   # the scenario's timings assume the default speed
docker compose up -d
docker compose stop backend worker frontend
docker compose exec -T db sh -c 'psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE \"$POSTGRES_DB\"" -c "CREATE DATABASE \"$POSTGRES_DB\" OWNER \"$POSTGRES_USER\""'
docker compose up -d backend worker frontend && sleep 20
docker compose exec backend python -m app.seed --no-demo-users
cd backend && uv run python scripts/e2e_scenario.py
```

This deletes the demo data. Run it beforehand once, to know it works on that machine.

## After the demo

`docker compose down` keeps the data; `docker compose down -v` deletes it.
