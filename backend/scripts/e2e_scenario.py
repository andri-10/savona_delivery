"""End-to-end delivery scenario against the running docker stack (fake robots only).

    docker compose up -d --build          # API :8000, worker, Mailpit :8025, fake robots :1808x
    cd backend && uv run python scripts/e2e_scenario.py

What it does, all through the public API, Mailpit and the fake robots' /debug endpoints:
 1. preflight: the API and worker containers run ROBOT_MODE=fake (checked before anything is
    written), the robots in the DB are exactly the fake robots answering /debug/state, no other
    parcels wait and no mission is open (use a clean database: see docs/PROGRESS.md);
    seeds campus + robots (`app.seed --no-demo-users`) and creates a throwaway admin with the
    CLI (random password, kept in memory)
 2. a courier and four customers register and verify their email (codes from Mailpit)
 3. the courier announces a van, enters three open-shelf parcels (B1, B2, B3) and one locked
    parcel (B4), and confirms the arrival
 4. planning runs by itself, missions are dispatched to the fake robots; nobody comes at B3
    the first two times (one-shot no-shows), everyone else taps
 5. customers get "on its way"; the locked parcel's owner fetches the TR4 code and types it on
    the fake keypad (a wrong code first: the door stays shut)
 6. parcels end DELIVERED; the B3 parcel FAILED, went back AT_DEPOT and was re-planned; after
    its second failure it is held at the depot at the retry limit (D18: admin alert, customer
    told, not planned), an admin releases it and it is delivered on the third attempt
 7. robots return (and no fake robot ever received a rosbridge op other than a subscription);
    a low battery on an idle robot makes planning record a charging decision

The robots move only through the backend (`execute_mission` after validation). This script never
calls a robot's mission API; it refuses to run unless the API reports ROBOT_MODE=fake and every
robot URL is a fake robot (it has /debug endpoints, which real robots do not). The TR4 code is
never printed.
"""

import argparse
import asyncio
import json
import os
import re
import secrets
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx

REPO_DIR = Path(__file__).resolve().parents[2]
CAMPUS_MAP = REPO_DIR / "backend" / "app" / "seed_data" / "campus_map.json"
FAKE_HOSTS = {"localhost", "127.0.0.1", "fake-robot-1", "fake-robot-2", "fake-robot-3"}
OPEN_MISSION_STATES = {"PLANNED", "DISPATCHING", "DISPATCHED", "IN_PROGRESS"}
# Simulated customers come down 25 s (robot time) after the robot arrived: late enough for the
# telemetry poll (2 s x time scale 10) to see the robot waiting (B8 heuristic), early enough
# to leave well before the 60 s timeout.
TAP_AFTER_S = 25
T = TypeVar("T")


class ScenarioFailed(AssertionError):
    pass


@dataclass
class Config:
    api: str = "http://localhost:8000"
    mailpit: str = "http://localhost:8025"
    fake_robots: tuple[str, ...] = (
        "http://localhost:18081",
        "http://localhost:18082",
        "http://localhost:18083",
    )
    compose: tuple[str, ...] = ("docker", "compose")
    timeout_s: float = 600
    planner: str | None = None  # expected PLANNER_MODE (reference | http); None: whatever runs
    log: Callable[[str], None] = print


@dataclass
class Account:
    email: str
    password: str = field(repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)


@dataclass
class Order:
    building: str
    destination: str
    locked: bool
    customer: Account | None = None
    parcel_id: str = ""
    tracking_code: str = ""


class Scenario:
    def __init__(self, cfg: Config, http: httpx.AsyncClient) -> None:
        self.cfg, self.http = cfg, http
        self.started = time.monotonic()
        self.started_at = datetime.now(UTC)  # only this scenario's planning runs count
        self.fakes: dict[str, str] = {}  # robot name → fake robot URL
        self.passed: list[str] = []
        self.run_tag = uuid.uuid4().hex[:6]
        self.planner_mode = "?"
        self.rearm: asyncio.Task[None] | None = None  # D18 step: re-arms a no-show

    # ---------- plumbing ----------

    def log(self, message: str) -> None:
        self.cfg.log(f"[{time.monotonic() - self.started:6.1f}s] {message}")

    def ok(self, step: str) -> None:
        self.passed.append(step)
        self.log(f"OK  {step}")

    async def api(
        self,
        method: str,
        path: str,
        who: Account | None = None,
        *,
        expect: int | tuple[int, ...] = (200, 201, 202, 204),
        **kw: Any,
    ) -> httpx.Response:
        headers = dict(kw.pop("headers", {}))
        if who is not None:
            headers |= who.headers
        res = await self.http.request(method, f"{self.cfg.api}/api/v1{path}", headers=headers, **kw)
        wanted = (expect,) if isinstance(expect, int) else expect
        if res.status_code not in wanted:
            # Never echo an access-code answer: it would carry the TR4 code.
            body = "(body withheld)" if path.endswith("/access-code") else res.text[:300]
            raise ScenarioFailed(f"{method} {path}: {res.status_code} {body}")
        return res

    async def until(
        self, what: str, probe: Callable[[], Awaitable[T | None]], within_s: float = 240
    ) -> T:
        deadline = time.monotonic() + min(within_s, self.cfg.timeout_s)
        last: T | None = None
        while time.monotonic() < deadline:
            last = await probe()
            if last:
                return last
            await asyncio.sleep(0.5)
        raise ScenarioFailed(f"timed out waiting for {what} (last: {last!r})")

    async def fake(self, name: str, method: str, path: str, **kw: Any) -> Any:
        res = await self.http.request(method, f"{self.fakes[name]}{path}", **kw)
        res.raise_for_status()
        return res.json()

    async def compose(self, *args: str, stdin: str | None = None) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self.cfg.compose,
            *args,
            cwd=REPO_DIR,
            stdin=asyncio.subprocess.PIPE if stdin is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate(stdin.encode() if stdin is not None else None)
        if proc.returncode != 0:
            raise ScenarioFailed(f"{' '.join(args[:4])} failed: {err.decode()[-300:]}")
        return out.decode()

    # ---------- 1. preflight ----------

    async def preflight(self) -> Account:
        await self.api("GET", "/health")
        for url in self.cfg.fake_robots:
            host = (urlsplit(url).hostname or "").lower()
            if host not in FAKE_HOSTS:
                raise ScenarioFailed(f"{url} is not a fake robot address")
            res = await self.http.get(f"{url}/debug/state")
            if res.status_code != 200 or "robot_id" not in res.json():
                raise ScenarioFailed(f"{url} has no /debug/state: not a fake robot")
            self.fakes[res.json()["robot_id"]] = url
        await self.http.get(f"{self.cfg.mailpit}/api/v1/messages", params={"limit": 1})
        # Before writing anything: both processes that could reach a robot run in fake mode
        # (the worker dispatches; the API only reads). A worker outside compose is not seen
        # here: do not run one next to the stack.
        for service in ("backend", "worker"):
            mode = (
                await self.compose(
                    "exec", "-T", service, "python", "-c",
                    "from app.core.config import get_settings; print(get_settings().robot_mode)",
                )
            ).strip()  # fmt: skip
            if mode != "fake":
                raise ScenarioFailed(f"the {service} container runs ROBOT_MODE={mode}: fake only")
        self.ok(f"preflight: API up, backend + worker in fake mode, fakes {sorted(self.fakes)}")

        await self.compose("exec", "-T", "backend", "python", "-m", "app.seed", "--no-demo-users")
        admin = Account(f"e2e-admin-{self.run_tag}@example.org", secrets.token_urlsafe(16))
        await self.compose(
            "exec", "-T", "backend", "python", "-m", "app.cli", "create-admin",
            "--email", admin.email, "--password-stdin",
            stdin=admin.password + "\n",
        )  # fmt: skip
        await self.login(admin)
        system = (await self.api("GET", "/admin/system", admin)).json()
        if system["robot_mode"] != "fake":
            raise ScenarioFailed(f"the API runs ROBOT_MODE={system['robot_mode']}: fake only")
        self.planner_mode = system["planner_mode"]
        if self.cfg.planner and self.planner_mode != self.cfg.planner:
            raise ScenarioFailed(f"PLANNER_MODE is {self.planner_mode}, not {self.cfg.planner}")
        robots = (await self.api("GET", "/admin/robots", admin)).json()["items"]
        names = {r["name"] for r in robots}
        if names != set(self.fakes):  # planning could otherwise pick a robot we do not watch
            raise ScenarioFailed(f"robots {sorted(names)} are not exactly {sorted(self.fakes)}")
        held = [r["name"] for r in robots if r["on_hold"]]
        if held:
            raise ScenarioFailed(f"robots on hold {held}: use a clean database")
        missions = (await self.api("GET", "/admin/missions", admin, params={"size": 100})).json()
        open_ = [m["id"] for m in missions["items"] if m["state"] in OPEN_MISSION_STATES]
        waiting = (
            await self.api("GET", "/admin/parcels", admin, params={"state": "AT_DEPOT"})
        ).json()["total"]
        if open_ or waiting:
            raise ScenarioFailed(
                f"{len(open_)} open missions, {waiting} parcels waiting: use a clean database"
            )
        self.ok("seeded campus + robots, admin created with the CLI, ROBOT_MODE=fake, clean DB")
        return admin

    async def reset_robots(self, admin: Account) -> None:
        for name in self.fakes:
            await self.fake(name, "POST", "/debug/reset")
            model = (await self.fake(name, "GET", "/debug/state"))["model"]
            # TR3: simulated customers tap; TR4: the scenario types the code on the keypad.
            probability = 1.0 if model == "TR3" else 0.0
            await self.fake(
                name,
                "POST",
                "/debug/auto_tap",
                params={"probability": probability, "after_s": TAP_AFTER_S},
            )

        async def all_idle() -> list[str] | None:
            robots = (await self.api("GET", "/admin/robots", admin)).json()["items"]
            mine = [r for r in robots if r["name"] in self.fakes]
            idle = [r["name"] for r in mine if r["state"] == "IDLE" and not r["on_hold"]]
            return idle if len(idle) == len(self.fakes) else None

        await self.until("all robots IDLE", all_idle, 90)
        self.ok("fake robots reset at the depot, IDLE in the backend")

    # ---------- 2. accounts ----------

    async def login(self, who: Account) -> None:
        creds = {"email": who.email, "password": who.password}
        res = await self.api("POST", "/auth/login", json=creds)
        who.headers = {"Authorization": f"Bearer {res.json()['access_token']}"}

    async def mail_to(self, email: str, subject: str | None = None) -> list[dict[str, Any]]:
        res = await self.http.get(
            f"{self.cfg.mailpit}/api/v1/search", params={"query": f'to:"{email}"'}
        )
        res.raise_for_status()
        messages = res.json().get("messages") or []
        out = []
        for m in messages:
            if subject is None or m.get("Subject") == subject:
                body = await self.http.get(f"{self.cfg.mailpit}/api/v1/message/{m['ID']}")
                out.append({"subject": m.get("Subject"), "text": body.json().get("Text", "")})
        return out

    async def register(self, role: str, building_id: str | None = None) -> Account:
        who = Account(f"e2e-{role}-{uuid.uuid4().hex[:8]}@example.org", secrets.token_urlsafe(16))
        body: dict[str, Any] = {
            "email": who.email,
            "password": who.password,
            "role": role,
            "display_name": f"E2E {role}",
        }
        if role == "customer":
            body["building_id"] = building_id
        else:
            body["company_name"] = "Riviera Express"
        await self.api("POST", "/auth/register", json=body)

        async def code() -> str | None:
            for m in await self.mail_to(who.email):
                found = re.search(r"\b(\d{6})\b", m["text"])
                if found:
                    return found.group(1)
            return None

        await self.api(
            "POST",
            "/auth/verify-email",
            json={"email": who.email, "code": await self.until("verification email", code, 30)},
        )
        await self.login(who)
        if role == "customer":
            await self.api("PATCH", "/me", who, json={"notify_email": True})
        return who

    # ---------- 3. the van ----------

    async def deliver_van(self, courier: Account, orders: list[Order]) -> None:
        def key() -> dict[str, str]:
            return {"Idempotency-Key": str(uuid.uuid4())}

        arrival = (
            await self.api(
                "POST",
                "/courier/van-arrivals",
                courier,
                headers=key(),
                json={"expected_at": "2030-01-01T09:00:00Z"},
            )
        ).json()["id"]
        rows = []
        for i, o in enumerate(orders, 1):
            assert o.customer is not None
            o.tracking_code = f"E2E-{self.run_tag}-{i}"
            rows.append(
                {
                    "tracking_code": o.tracking_code,
                    "recipient_email": o.customer.email,
                    "weight_kg": 1.5,
                    "requires_locked": o.locked,
                }
            )
        created = (
            await self.api(
                "POST",
                f"/courier/van-arrivals/{arrival}/parcels",
                courier,
                headers=key(),
                json={"parcels": rows},
            )
        ).json()["created"]
        by_code = {c["tracking_code"]: c["id"] for c in created}
        for o in orders:
            o.parcel_id = by_code[o.tracking_code]
        await self.api("POST", f"/courier/van-arrivals/{arrival}/arrive", courier, headers=key())
        self.ok("courier announced the van, entered 3 open + 1 locked parcels, confirmed arrival")

    # ---------- helpers on parcels ----------

    async def admin_parcel(self, admin: Account, o: Order) -> dict[str, Any]:
        res = await self.api("GET", f"/admin/parcels/{o.parcel_id}", admin)
        body: dict[str, Any] = res.json()
        return body

    async def mine(self, o: Order) -> dict[str, Any]:
        res = await self.api("GET", f"/customer/parcels/{o.parcel_id}", o.customer)
        body: dict[str, Any] = res.json()
        return body

    async def inbox(self, who: Account) -> list[dict[str, Any]]:
        res = await self.api("GET", "/customer/notifications", who, params={"size": 50})
        items: list[dict[str, Any]] = res.json()["items"]
        return items

    # ---------- the run ----------

    async def run(self) -> list[str]:
        admin = await self.preflight()
        await self.reset_robots(admin)

        buildings = {b["name"][:2]: b for b in (await self.api("GET", "/buildings")).json()}
        campus = json.loads(CAMPUS_MAP.read_text(encoding="utf-8"))
        dest = {b["name"][:2]: b["destination"] for b in campus["buildings"]}
        orders = [
            Order("B1", dest["B1"], locked=False),
            Order("B2", dest["B2"], locked=False),
            Order("B3", dest["B3"], locked=False),  # nobody comes the first two times
            Order("B4", dest["B4"], locked=True),
        ]
        courier = await self.register("courier")
        for o in orders:
            o.customer = await self.register("customer", buildings[o.building]["id"])
        self.ok("courier and 4 customers registered and verified by email (Mailpit)")

        await self.deliver_van(courier, orders)
        b3, locked = orders[2], orders[3]

        # Planning runs by itself (ParcelsArrived). As soon as the B3 parcel has a robot, nobody
        # will come at B3 on that robot's next visit.
        async def b3_robot() -> str | None:
            name = (await self.admin_parcel(admin, b3))["robot_name"]
            return str(name) if name else None

        robot_b3 = await self.until("the B3 parcel assigned to a robot", b3_robot, 120)
        # D18: nobody comes the second time either. B3 is on robot_b3 now, so the other fakes
        # are armed at once (they do not visit B3 meanwhile); robot_b3 is re-armed by a watcher
        # as soon as its first visit failed, before planning can offer it again.
        for name in self.fakes:
            await self.fake(name, "POST", "/debug/no_show", params={"destination": b3.destination})
        self.rearm = asyncio.create_task(self.rearm_no_show(admin, b3, robot_b3))
        self.log(f"B3 parcel on {robot_b3}: its customer will not come the first two times")

        async def all_out() -> bool:
            states = [(await self.admin_parcel(admin, o))["state"] for o in orders]
            return all(s != "AT_DEPOT" and s != "ASSIGNED" for s in states)

        await self.until("all parcels out for delivery", all_out, 120)
        tr4 = (await self.admin_parcel(admin, locked))["robot_name"]
        if not tr4 or (await self.fake(tr4, "GET", "/debug/state"))["model"] != "TR4":
            raise ScenarioFailed(f"the locked parcel is on {tr4}, not a TR4")
        runs = (await self.api("GET", "/admin/planning/runs", admin)).json()["items"]
        since = self.started_at - timedelta(seconds=5)  # small margin for clock skew
        planned = [
            r
            for r in runs
            if r["missions_planned"] and datetime.fromisoformat(r["started_at"]) >= since
        ]
        if not planned:
            raise ScenarioFailed("no planning run planned a mission")
        if {r["planner"] for r in planned} != {self.planner_mode}:
            raise ScenarioFailed(f"runs used {[r['planner'] for r in planned]}")
        self.ok(
            f"planning ran ({self.planner_mode} planner), missions dispatched to the fake robots "
            f"(locked parcel on {tr4})"
        )

        # 5. "on its way" + the TR4 code
        await self.check_on_its_way(orders)
        code = await self.fetch_code(locked, orders[0])
        await self.type_code_on_keypad(admin, locked, tr4, code)

        # 6. outcomes
        async def delivered(o: Order) -> dict[str, Any] | None:
            p = await self.admin_parcel(admin, o)
            return p if p["state"] == "DELIVERED" else None

        for o in [orders[0], orders[1], locked]:
            p = await self.until(f"{o.building} parcel DELIVERED", _bind(delivered, o), 180)
            if p["attempts"] != 1:  # delivery attempts started
                raise ScenarioFailed(f"{o.building}: {p['attempts']} attempts, expected 1")
        self.ok("B1, B2 (open shelves) and B4 (TR4 locked) DELIVERED on the first attempt")

        await self.rearm
        await self.retry_limit(admin, b3)
        p = await self.until("B3 parcel delivered on the third attempt", _bind(delivered, b3), 300)
        timeline = [t["state"] for t in (await self.mine(b3))["timeline"]]
        if p["attempts"] != 3 or timeline.count("FAILED") != 2 or timeline[-1] != "DELIVERED":
            raise ScenarioFailed(f"B3: attempts {p['attempts']}, timeline {timeline}")
        if timeline.count("OUT_FOR_DELIVERY") != 3:
            raise ScenarioFailed(f"B3 was not re-planned: {timeline}")
        alerts = await self.retry_alerts(admin, b3, "resolved")
        if len(alerts) != 1:
            raise ScenarioFailed(f"B3 retry-limit alert after release: {alerts}")
        self.ok(f"B3 released by the admin and delivered: {' → '.join(timeline)}")

        await self.check_notifications(orders, b3, code)
        await self.api(
            "GET", f"/customer/parcels/{locked.parcel_id}/access-code", locked.customer, expect=404
        )
        self.ok("the TR4 code is gone once delivered (404)")

        # 7. robots back, charging decision
        await self.robots_back(admin)
        await self.kpis(admin)
        await self.charging_decision(admin)
        return self.passed

    async def retry_alerts(self, admin: Account, o: Order, state: str) -> list[dict[str, Any]]:
        params = {"parcel_id": o.parcel_id, "code": "retry_limit_reached", "state": state}
        res = await self.api("GET", "/admin/alerts", admin, params=params)
        items: list[dict[str, Any]] = res.json()["items"]
        return items

    async def rearm_no_show(self, admin: Account, b3: Order, robot: str) -> None:
        """The first B3 attempt ends (FAILED) when its robot is back at the depot; the robot is
        offered to planning only after PLANNING_IDLE_SETTLE_SECONDS, so this comes first."""

        async def failed_once() -> bool:
            p = await self.admin_parcel(admin, b3)
            return bool(p["attempts"] == 1 and p["state"] in ("FAILED", "AT_DEPOT"))

        await self.until("the first B3 attempt failed", failed_once, 400)
        await self.fake(robot, "POST", "/debug/no_show", params={"destination": b3.destination})

    async def retry_limit(self, admin: Account, b3: Order) -> None:
        """D18: B3's customer missed the second visit too: the parcel is held for an admin. The
        no-shows are cleared, then the admin releases it for one more attempt."""

        async def held() -> dict[str, Any] | None:
            p = await self.admin_parcel(admin, b3)
            return p if p["on_hold"] else None

        p = await self.until("B3 held at the retry limit", held, 300)
        for name in self.fakes:
            await self.fake(name, "DELETE", "/debug/no_show")
        if (p["state"], p["attempts"]) != ("AT_DEPOT", 2):
            raise ScenarioFailed(f"B3 held as {p['state']} after {p['attempts']} attempts")
        alerts = await self.until(
            "the retry-limit alert", lambda: self.retry_alerts(admin, b3, "open"), 30
        )
        assert b3.customer is not None
        customer = b3.customer

        async def told() -> dict[str, Any] | None:
            return next(
                (
                    n
                    for n in await self.inbox(customer)
                    if n["type"] == "parcel_held" and n["payload"]["parcel_id"] == b3.parcel_id
                ),
                None,
            )

        await self.until("B3's customer told about the hold", told, 30)
        await asyncio.sleep(3)  # planning keeps running: the held parcel stays put
        p = await self.admin_parcel(admin, b3)
        if (p["state"], p["on_hold"]) != ("AT_DEPOT", True):
            raise ScenarioFailed(f"a held parcel moved: {p['state']}, on_hold {p['on_hold']}")
        self.ok(
            f"B3 failed twice: held at the depot at the retry limit (alert {alerts[0]['code']}, "
            "customer told, not re-planned)"
        )
        released = (await self.api("POST", f"/admin/parcels/{b3.parcel_id}/release", admin)).json()
        if released["on_hold"] or released["timeline"][-1]["note"] is None:
            raise ScenarioFailed(f"release: {released['on_hold']}, {released['timeline'][-1]}")

    async def check_on_its_way(self, orders: list[Order]) -> None:
        for o in orders:
            assert o.customer is not None

            async def on_its_way(o: Order = o) -> dict[str, Any] | None:
                assert o.customer is not None
                for n in await self.inbox(o.customer):
                    mine = n["payload"]["parcel_id"] == o.parcel_id
                    if mine and n["type"] == "parcel_on_its_way":
                        return n
                return None

            note = await self.until(f"{o.building}: on its way", on_its_way, 60)
            hint = note["payload"]["access_code_url"]
            if o.locked != bool(hint):
                raise ScenarioFailed(f"{o.building}: access_code_url {hint!r}")
        self.ok("every customer got 'on its way' (TR4: link to the code endpoint only)")

    async def fetch_code(self, locked: Order, other: Order) -> str:
        path = f"/customer/parcels/{locked.parcel_id}/access-code"
        detail = await self.mine(locked)
        if not detail["access_code_available"] or detail["robot"]["shelf"] != "locked":
            raise ScenarioFailed(f"locked parcel detail: {detail['robot']}")
        res = await self.api("GET", path, locked.customer)
        if res.headers.get("cache-control") != "no-store":
            raise ScenarioFailed("the access code response may be cached")
        code = str(res.json()["code"])
        if not re.fullmatch(r"\d{6}", code):
            raise ScenarioFailed("the access code is not 6 digits")
        await self.api("GET", path, other.customer, expect=404)
        self.ok("owner fetched the TR4 code (no-store); another customer gets 404")
        return code

    async def type_code_on_keypad(self, admin: Account, locked: Order, tr4: str, code: str) -> None:
        mission_id = (await self.admin_parcel(admin, locked))["mission_id"]

        async def arrived() -> bool:
            stops = (await self.api("GET", f"/admin/missions/{mission_id}", admin)).json()["stops"]
            return any(s["arrived_at"] and not s["is_return"] for s in stops)

        await self.until("the TR4 at the locked stop", arrived, 120)
        wrong = f"{(int(code) + 1) % 10**6:06d}"
        refused = await self.fake(tr4, "POST", "/debug/tap", json={"code": wrong})
        accepted = await self.fake(tr4, "POST", "/debug/tap", json={"code": code})
        if refused["tapped"] or not accepted["tapped"]:
            raise ScenarioFailed(f"keypad: wrong code {refused}, right code {accepted}")

        async def opened() -> dict[str, Any] | None:
            state: dict[str, Any] = await self.fake(tr4, "GET", "/debug/state")
            return state if state["door_opened"] else None  # on the robot's next tick

        state = await self.until("the TR4 door opened", opened, 10)
        if state["wrong_codes"] != 1:
            raise ScenarioFailed(f"TR4 door: {state['door_opened']}, wrong {state['wrong_codes']}")
        self.ok("customer typed the code on the TR4 keypad: wrong code refused, right one opened")

    async def check_notifications(self, orders: list[Order], b3: Order, code: str) -> None:
        for o in orders:
            assert o.customer is not None
            inbox = await self.inbox(o.customer)
            notes = [n for n in inbox if n["payload"]["parcel_id"] == o.parcel_id]
            types = {n["type"] for n in notes}
            wanted = {"parcel_at_depot", "parcel_on_its_way", "robot_at_stop", "parcel_delivered"}
            if o is b3:
                wanted |= {"parcel_failed", "parcel_held"}
            if not wanted <= types:
                raise ScenarioFailed(f"{o.building}: notifications {sorted(types)}")
            text = " ".join(f"{n['title']} {n['body']} {n['payload']}" for n in notes)
            if code in text:
                raise ScenarioFailed("the TR4 code is in a notification")
        locked = orders[3]
        assert locked.customer is not None
        mails = await self.mail_to(locked.customer.email, "Your parcel is on its way")
        if not mails:
            raise ScenarioFailed("no 'on its way' email for the TR4 customer")
        if any(code in m["text"] for m in await self.mail_to(locked.customer.email)):
            raise ScenarioFailed("the TR4 code is in an email")
        self.ok(
            "inbox + email: at depot, on its way, at stop, delivered (B3: failed, held); no code"
        )

    async def robots_back(self, admin: Account) -> None:
        async def back() -> bool:
            robots = (await self.api("GET", "/admin/robots", admin)).json()["items"]
            mine = [r for r in robots if r["name"] in self.fakes]
            page = {"size": 100}
            missions = (await self.api("GET", "/admin/missions", admin, params=page)).json()
            busy = [m for m in missions["items"] if m["state"] in OPEN_MISSION_STATES]
            return not busy and all(r["state"] == "IDLE" for r in mine)

        await self.until("robots back at the depot, IDLE, no open mission", back, 180)
        # rosbridge is subscribe-only: the fake robots record any other op they receive.
        subscribed = 0
        for name in self.fakes:
            ros = (await self.fake(name, "GET", "/debug/state")).get("rosbridge") or {}
            if ros.get("forbidden_total", 0):
                raise ScenarioFailed(f"{name}: something was sent on rosbridge: {ros['forbidden']}")
            subscribed += bool(ros.get("subscriptions"))
        self.ok(
            "robots returned to the depot (IDLE, every mission closed); rosbridge: "
            f"{subscribed}/{len(self.fakes)} robots subscribed, nothing ever sent but subscriptions"
        )

    async def kpis(self, admin: Account) -> None:
        k = (await self.api("GET", "/admin/planning/kpis", admin)).json()
        waiting = k["avg_waiting_time"]["overall_s"]
        if k["parcels_delivered"] < 4 or not waiting or not k["fleet_travel_time_s"]:
            raise ScenarioFailed(f"KPIs: {k}")
        self.ok(
            f"KPIs: {k['parcels_delivered']} delivered, waiting {waiting:.0f} s, "
            f"fleet travel {k['fleet_travel_time_s']:.0f} s"
        )

    async def charging_decision(self, admin: Account) -> None:
        since = (await self.api("GET", "/admin/planning/runs", admin)).json()["total"]
        robot = sorted(n for n in self.fakes if n.startswith("tr3"))[0]
        # Below e_min of the level in force now (L(t) follows the EMS schedule) and below the
        # battery-low line, so the BatteryLow event triggers a run that decides to charge.
        energy = (await self.api("GET", "/admin/energy", admin)).json()
        level, e_min = energy["current_level"], energy["current_threshold"]["e_min_pct"]
        pct = max(1.0, min(15.0, e_min - 1))
        await self.fake(robot, "POST", "/debug/battery", params={"pct": pct})

        async def decided() -> dict[str, Any] | None:
            page = (await self.api("GET", "/admin/planning/runs", admin)).json()
            if page["total"] <= since:
                return None
            return next((r for r in page["items"] if r["charging_decisions"] > 0), None)

        try:
            run = await self.until("a planning run with a charging decision", decided, 120)
        finally:
            await self.fake(robot, "POST", "/debug/battery", params={"pct": 100})
        self.ok(
            f"{robot} at {pct:g} % (L(t)={level}, e_min {e_min:g} %): planning run "
            f"{run['status']} recorded "
            f"{run['charging_decisions']} charging decision(s) (sending stays gated by B3)"
        )


def _bind[T](
    probe: Callable[[Order], Awaitable[T | None]], order: Order
) -> Callable[[], Awaitable[T | None]]:
    return lambda: probe(order)


async def run(cfg: Config) -> list[str]:
    async with httpx.AsyncClient(timeout=10) as http:
        scenario = Scenario(cfg, http)
        try:
            return await scenario.run()
        finally:
            if scenario.rearm is not None:
                scenario.rearm.cancel()  # the scenario failed before awaiting it
            for name in scenario.fakes:  # leave the fakes as compose started them
                await scenario.fake(name, "DELETE", "/debug/no_show")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--api", default=os.environ.get("E2E_API_URL", Config.api))
    parser.add_argument("--mailpit", default=os.environ.get("E2E_MAILPIT_URL", Config.mailpit))
    parser.add_argument(
        "--fake-robots",
        default=os.environ.get("E2E_FAKE_ROBOT_URLS", ",".join(Config.fake_robots)),
        help="comma-separated fake robot URLs, all of the fleet (never a real robot)",
    )
    parser.add_argument(
        "--planner",
        choices=("reference", "http"),
        default=os.environ.get("E2E_PLANNER") or None,
        help="fail unless the stack runs this PLANNER_MODE",
    )
    args = parser.parse_args(argv)
    cfg = Config(
        api=args.api.rstrip("/"),
        mailpit=args.mailpit.rstrip("/"),
        fake_robots=tuple(u.strip().rstrip("/") for u in args.fake_robots.split(",") if u.strip()),
        planner=args.planner,
    )
    try:
        passed = asyncio.run(run(cfg))
    except ScenarioFailed as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"PASSED: {len(passed)} steps")
    return 0


if __name__ == "__main__":
    sys.exit(main())
