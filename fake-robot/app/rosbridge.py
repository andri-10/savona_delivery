"""rosbridge v2 simulation (docs/context/03-robots.md §6), read-only like the real robot is for us.

Served as a WebSocket on the fake robot's API port (path `/`): clients may `subscribe` and
`unsubscribe`; the simulation publishes
- `/<ns>/battery_state` (sensor_msgs/BatteryState: percentage 0..1, power_supply_status),
- `/<ns>/odom` (nav_msgs/Odometry: pose and twist.twist.linear),
- `/<ns>/input_at_waypoint/input` (std_msgs/Empty) each time a customer tapped "go" at a stop.

Any other op (publish, advertise, call_service, actions, ...) is never executed: it is recorded
in `forbidden` (see `/debug/state`) so tests can prove the backend never sends one. The record
survives `/debug/reset`.

Debug modes (`/debug/rosbridge?mode=`): `up`; `silent` (connections stay open, nothing is
published: a stale topic); `down` (every connection closed, new ones refused). With
`replay_tap=true` every new subscription to the input topic first gets one old tap, like a
latched (transient_local) publisher would replay (B8: the backend must ignore it).
"""

import asyncio
import contextlib
import json
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import WebSocket, WebSocketDisconnect

from app.config import Settings
from app.sim import FakeRobot

logger = logging.getLogger("fake_robot.rosbridge")

Mode = Literal["up", "silent", "down"]
ALLOWED_OPS = frozenset({"subscribe", "unsubscribe"})
POWER_SUPPLY_STATUS_CHARGING = 1
POWER_SUPPLY_STATUS_DISCHARGING = 2
POWER_SUPPLY_STATUS_FULL = 4
TICK_S = 0.05


@dataclass(eq=False)
class _Client:
    ws: WebSocket
    topics: set[str] = field(default_factory=set)
    pending_replay: bool = False


@dataclass
class RosbridgeSim:
    robot: FakeRobot
    settings: Settings
    mode: Mode = "up"
    replay_tap: bool = False
    clients: set[_Client] = field(default_factory=set)
    forbidden: list[dict[str, Any]] = field(default_factory=list)
    forbidden_total: int = 0
    subscribe_total: int = 0
    published: dict[str, int] = field(default_factory=dict)
    offline: Any = None  # the app's OfflineWindow: a robot offline is offline on rosbridge too
    _taps_seen: int = 0
    _last_battery: float = 0.0
    _last_odom: float = 0.0

    @property
    def namespace(self) -> str:
        return self.settings.ros_namespace or self.settings.robot_id.replace("-", "_")

    def topic(self, relative: str) -> str:
        return f"/{self.namespace}/{relative}"

    @property
    def unreachable(self) -> bool:
        return self.mode == "down" or bool(self.offline is not None and self.offline.active)

    # ---------- connections ----------

    async def serve(self, ws: WebSocket) -> None:
        if self.unreachable:
            await ws.close(code=1013)
            return
        await ws.accept()
        client = _Client(ws)
        self.clients.add(client)
        try:
            while True:
                text = await ws.receive_text()
                self._handle(client, text)
        except WebSocketDisconnect:
            pass
        finally:
            self.clients.discard(client)

    def _handle(self, client: _Client, text: str) -> None:
        try:
            msg = json.loads(text)
        except ValueError:
            msg = None
        op = msg.get("op") if isinstance(msg, dict) else None
        topic = msg.get("topic") if isinstance(msg, dict) else None
        if op == "subscribe" and isinstance(topic, str):
            client.topics.add(topic)
            self.subscribe_total += 1
            if self.replay_tap and topic == self.topic("input_at_waypoint/input"):
                client.pending_replay = True
        elif op == "unsubscribe" and isinstance(topic, str):
            client.topics.discard(topic)
        else:
            # Never executed: recorded so tests can see it was attempted.
            self.forbidden_total += 1
            self.forbidden = [*self.forbidden, {"op": op, "topic": topic}][-50:]
            logger.warning("[%s] rosbridge: refused op %r on %r", self.settings.robot_id, op, topic)

    async def set_mode(self, mode: Mode) -> None:
        self.mode = mode
        if mode == "down":
            await self.disconnect_all()

    async def disconnect_all(self) -> None:
        for client in list(self.clients):
            with contextlib.suppress(Exception):
                await client.ws.close(code=1001)
            self.clients.discard(client)

    # ---------- publishing ----------

    async def run(self) -> None:
        while True:
            await asyncio.sleep(TICK_S)
            await self.publish_due(time.monotonic())

    async def publish_due(self, now: float) -> None:
        if self.unreachable:
            if self.clients:
                await self.disconnect_all()
            self._taps_seen = self.robot.taps_total  # taps while unreachable are lost
            return
        if self.mode == "silent":
            self._taps_seen = self.robot.taps_total
            return
        for client in list(self.clients):
            if client.pending_replay:
                client.pending_replay = False
                await self._send(client, "input_at_waypoint/input", {})
        while self._taps_seen < self.robot.taps_total:
            self._taps_seen += 1
            await self.publish("input_at_waypoint/input", {})
        if now - self._last_battery >= 1 / self.settings.rosbridge_battery_hz:
            self._last_battery = now
            await self.publish("battery_state", self.battery_msg())
        if now - self._last_odom >= 1 / self.settings.rosbridge_odom_hz:
            self._last_odom = now
            await self.publish("odom", self.odom_msg())

    async def publish(self, relative: str, msg: dict[str, Any]) -> None:
        topic = self.topic(relative)
        payload = json.dumps({"op": "publish", "topic": topic, "msg": msg})
        for client in list(self.clients):
            if topic in client.topics:
                await self._send(client, relative, msg, payload)

    async def _send(
        self, client: _Client, relative: str, msg: dict[str, Any], payload: str | None = None
    ) -> None:
        if payload is None:
            payload = json.dumps({"op": "publish", "topic": self.topic(relative), "msg": msg})
        try:
            await client.ws.send_text(payload)
            self.published[relative] = self.published.get(relative, 0) + 1
        except Exception:
            self.clients.discard(client)

    def battery_msg(self) -> dict[str, Any]:
        r = self.robot
        if r.charging:
            status = POWER_SUPPLY_STATUS_CHARGING
        elif r.docked and r.battery_percentage >= 100:
            status = POWER_SUPPLY_STATUS_FULL
        else:
            status = POWER_SUPPLY_STATUS_DISCHARGING
        return {
            "voltage": 25.6,
            "percentage": round(r.battery_percentage / 100, 4),
            "power_supply_status": status,
            "present": True,
        }

    def odom_msg(self) -> dict[str, Any]:
        r = self.robot
        speed = self.settings.speed_mps if r.moving else 0.0
        return {
            "child_frame_id": "base_link",
            "pose": {
                "pose": {
                    "position": {"x": r.x, "y": r.y, "z": 0.0},
                    "orientation": {
                        "x": 0.0,
                        "y": 0.0,
                        "z": math.sin(r.yaw / 2),
                        "w": math.cos(r.yaw / 2),
                    },
                }
            },
            "twist": {
                "twist": {
                    "linear": {
                        "x": round(speed * math.cos(r.yaw), 4),
                        "y": round(speed * math.sin(r.yaw), 4),
                        "z": 0.0,
                    },
                    "angular": {"x": 0.0, "y": 0.0, "z": 0.0},
                }
            },
        }

    def debug_state(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "replay_tap": self.replay_tap,
            "namespace": self.namespace,
            "clients": len(self.clients),
            "subscriptions": sorted({t for c in self.clients for t in c.topics}),
            "subscribe_total": self.subscribe_total,
            "published": dict(self.published),
            "forbidden_total": self.forbidden_total,
            "forbidden": list(self.forbidden),
        }
