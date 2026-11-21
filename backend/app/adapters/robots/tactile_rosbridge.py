"""rosbridge telemetry add-on (docs/context/03-robots.md §6): **subscribe only**.

The robot's rosbridge (`ws://<ip>:9090`, protocol v2) is read with roslibpy, which runs in its
own thread (the Twisted reactor) and reconnects/re-subscribes by itself. We never advertise,
publish, call a service or an action: the manual warns that publishing (`cmd_vel`, `input/*`,
`goal_pose`, `initialpose`, `input_at_waypoint/*`) can move the robot without some safety
systems. Three layers keep it that way:

1. this module only ever creates subscriptions (`TOPICS`);
2. `ReadOnlyRos` refuses every roslibpy call that could write (publish/advertise, services,
   actions, params, log level);
3. every protocol instance gets a guard on its raw `send_message`: any rosbridge op other than
   `subscribe`/`unsubscribe` raises before a byte leaves (`ALLOWED_OPS`).

Used by the telemetry worker as extra evidence next to `GET /status` polling, which always
continues (`fleet/interpret.py`): the customer's tap (`input_at_waypoint/input`, B8), the
charging flag (`battery_state`, B3) and the speed (`odom`). A socket that is down or a topic
that is silent for ROSBRIDGE_STALE_SECONDS simply gives no evidence: polling decides alone.

Where: `ROSBRIDGE_ENABLED` and `ROBOT_MODE=lan` (port ROSBRIDGE_PORT on the robot's address), or
`fake` (the fake robot serves a simulation on its API port; only FAKE_ROBOT_HOSTS). Never in
cloud mode: the cloud proxy is REST only. Robot addresses are never logged.
"""

import json
import logging
import math
import re
import threading
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from app.adapters.robots.base import RobotRef
from app.core.config import Settings

logger = logging.getLogger("app.robots.rosbridge")

# Topic (relative to the robot's namespace) → message type. Subscriptions only.
TOPICS: dict[str, str] = {
    "battery_state": "sensor_msgs/msg/BatteryState",
    "odom": "nav_msgs/msg/Odometry",
    "input_at_waypoint/input": "std_msgs/msg/Empty",
}
ALLOWED_OPS = frozenset({"subscribe", "unsubscribe"})
_NAMESPACE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:/[A-Za-z][A-Za-z0-9_]*)*")
MAX_TAPS = 50
TAPS_KEPT = timedelta(hours=2)

# sensor_msgs/BatteryState.power_supply_status
POWER_SUPPLY_STATUS_CHARGING = 1
POWER_SUPPLY_STATUS_KNOWN = frozenset({1, 2, 3, 4})  # charging, discharging, not charging, full


class RosbridgeWriteRefused(RuntimeError):
    """Something tried to send a rosbridge op that is not a subscription."""

    def __init__(self, op: object) -> None:
        super().__init__(f"rosbridge is read-only here; refused op {op!r}")


def _op_of(payload: bytes | str) -> object:
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    return data.get("op") if isinstance(data, dict) else None


def guard_protocol(proto: Any) -> Any:
    """Wrap a roslibpy protocol's raw `send_message`: only subscribe/unsubscribe ops pass."""
    if getattr(proto, "_savona_read_only", False):
        return proto
    send = proto.send_message

    def guarded_send(payload: bytes) -> Any:
        op = _op_of(payload)
        if op not in ALLOWED_OPS:
            logger.error("rosbridge: refused to send op %r (subscribe only)", op)
            raise RosbridgeWriteRefused(op)
        return send(payload)

    proto.send_message = guarded_send
    proto._savona_read_only = True
    return proto


def _read_only_ros_class() -> type:
    """Built lazily: importing roslibpy's transport binds Twisted for the whole process, so only
    the worker (which uses rosbridge) pays for it, never the API."""
    import roslibpy

    class ReadOnlyRos(roslibpy.Ros):  # type: ignore[misc]
        def connect(self) -> None:
            # Guard every protocol before anything can be sent on it (registered before the
            # first connection, and before any subscription's once("ready") callback).
            if not getattr(self, "_guard_installed", False):
                self.factory.on("ready", guard_protocol)
                self._guard_installed = True
            super().connect()

        def send_on_ready(self, message: Any) -> None:
            op = message.get("op") if hasattr(message, "get") else None
            if op not in ALLOWED_OPS:
                raise RosbridgeWriteRefused(op)
            super().send_on_ready(message)

        def _refuse(self, *_: Any, **__: Any) -> Any:
            raise RosbridgeWriteRefused("service/action/param")

        call_sync_service = _refuse
        call_async_service = _refuse
        call_async_action = _refuse
        get_service_request_callback = _refuse
        set_status_level = _refuse

    return ReadOnlyRos


@dataclass(frozen=True)
class RosReading:
    """One robot's rosbridge evidence at a moment. Stale values are None."""

    connected: bool
    charging: bool | None = None  # battery_state.power_supply_status, fresh only
    battery_pct: float | None = None  # battery_state.percentage (0..1 → %), fresh only
    speed_mps: float | None = None  # |odom twist.linear|, fresh only
    taps: tuple[datetime, ...] = ()  # input_at_waypoint/input arrivals (our clock)


class RosbridgeLink:
    """One robot's subscriptions. roslibpy callbacks run in the reactor thread; readers take a
    snapshot under a lock."""

    def __init__(
        self,
        name: str,
        url: str,
        namespace: str,
        *,
        now: Callable[[], datetime],
        stale_s: float,
        tap_grace_s: float = 5.0,
        ros_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self.name = name
        self._url = url
        self._namespace = namespace.strip("/")
        self._now = now
        self._stale = timedelta(seconds=stale_s)
        self._tap_grace = timedelta(seconds=tap_grace_s)
        self._ready_at: datetime | None = None  # last (re)connect
        self._ros_factory = ros_factory
        self._lock = threading.Lock()
        self._battery: tuple[datetime, bool | None, float | None] | None = None
        self._odom: tuple[datetime, float] | None = None
        self._taps: deque[datetime] = deque(maxlen=MAX_TAPS)
        self._ros: Any = None
        self._topics: list[Any] = []
        self._was_connected = False

    def topic(self, relative: str) -> str:
        return f"/{self._namespace}/{relative}"

    def start(self) -> None:
        import roslibpy

        if self._ros_factory is not None:
            self._ros = self._ros_factory(self._url)
        else:
            # Twisted, whatever ROSLIBPY_TRANSPORT says: stop() and the reactor thread need it.
            self._ros = _read_only_ros_class()(host=self._url, transport="twisted")
        self._ros.factory.on("ready", self._on_ready)
        handlers: dict[str, Callable[[dict[str, Any]], None]] = {
            "battery_state": self.on_battery,
            "odom": self.on_odom,
            "input_at_waypoint/input": self.on_input,
        }
        for relative, msg_type in TOPICS.items():
            topic = roslibpy.Topic(self._ros, self.topic(relative), msg_type, throttle_rate=200)
            topic.subscribe(_safe(handlers[relative], self.name, relative))
            self._topics.append(topic)
        # Start the shared reactor thread (non-blocking; no wait for the connection: polling
        # carries on and roslibpy keeps retrying).
        self._ros.factory.manager.run()

    def stop(self) -> None:
        ros, self._ros = self._ros, None
        if ros is None:
            return
        try:
            from twisted.internet import reactor

            # No more reconnects; close the socket now or as soon as a pending connection opens.
            # Never blocks the caller (the worker's event loop).
            reactor.callFromThread(ros.factory.stopTrying)
            ros.factory.on_ready(_close_protocol)
        except Exception as exc:  # shutting down: never let this crash the worker
            logger.debug("rosbridge %s: close failed (%s)", self.name, type(exc).__name__)

    @property
    def connected(self) -> bool:
        return bool(self._ros is not None and self._ros.is_connected)

    # ---------- message handlers (reactor thread) ----------

    def _on_ready(self, proto: Any) -> Any:
        with self._lock:
            self._ready_at = self._now()
        return proto

    def on_battery(self, msg: dict[str, Any]) -> None:
        status = msg.get("power_supply_status")
        charging = (
            status == POWER_SUPPLY_STATUS_CHARGING
            if isinstance(status, int) and status in POWER_SUPPLY_STATUS_KNOWN
            else None
        )
        pct = _percentage(msg.get("percentage"))
        with self._lock:
            self._battery = (self._now(), charging, pct)

    def on_odom(self, msg: dict[str, Any]) -> None:
        linear = ((msg.get("twist") or {}).get("twist") or {}).get("linear") or {}
        x, y = linear.get("x"), linear.get("y")
        if not all(isinstance(v, int | float) and math.isfinite(v) for v in (x, y)):
            return
        with self._lock:
            self._odom = (self._now(), math.hypot(float(x), float(y)))  # type: ignore[arg-type]

    def on_input(self, _msg: dict[str, Any]) -> None:
        """A tap. Ignored right after a (re)connect: a latched (transient_local) publisher
        would replay the last tap of an earlier stop to every new subscription (B8)."""
        now = self._now()
        with self._lock:
            if self._ready_at is not None and now - self._ready_at < self._tap_grace:
                logger.info("rosbridge %s: tap right after connecting ignored", self.name)
                return
            # Field test of B8 (docs/field-test-checklist.md): does it fire on a tap only?
            logger.info("rosbridge %s: tap seen on input_at_waypoint/input", self.name)
            self._taps.append(now)

    # ---------- reading (telemetry task) ----------

    def reading(self, at: datetime) -> RosReading:
        connected = self.connected
        if connected != self._was_connected:
            self._was_connected = connected
            if connected:
                logger.info("rosbridge %s: subscribed", self.name)
            else:
                logger.warning("rosbridge %s: not connected; polling only", self.name)
        fresh_after = at - self._stale
        with self._lock:
            while self._taps and self._taps[0] < at - TAPS_KEPT:
                self._taps.popleft()
            taps = tuple(self._taps)
            battery = self._battery if self._battery and self._battery[0] >= fresh_after else None
            odom = self._odom if self._odom and self._odom[0] >= fresh_after else None
        # A silent socket is no evidence: the values above are already stale-filtered, and
        # nothing from before a disconnect is used once it is stale.
        return RosReading(
            connected=connected,
            charging=battery[1] if battery else None,
            battery_pct=battery[2] if battery else None,
            speed_mps=round(odom[1], 2) if odom else None,
            taps=taps,
        )


def _close_protocol(proto: Any) -> Any:
    proto.send_close()
    return proto


def _percentage(value: object) -> float | None:
    """ROS 2 BatteryState.percentage is 0..1 (NaN when unknown)."""
    if not isinstance(value, int | float) or not math.isfinite(value) or not 0 <= value <= 1:
        return None
    return round(float(value) * 100, 2)


def _safe(
    handler: Callable[[dict[str, Any]], None], name: str, topic: str
) -> Callable[[Any], None]:
    def call(msg: Any) -> None:
        try:
            handler(msg if isinstance(msg, dict) else {})
        except Exception as exc:  # a malformed message must not kill the subscription
            logger.warning("rosbridge %s %s: bad message (%s)", name, topic, type(exc).__name__)

    return call


class RosbridgeHub:
    """The links of the whole fleet, created on first use per robot (worker only)."""

    def __init__(
        self,
        settings: Settings,
        *,
        now: Callable[[], datetime],
        link_factory: Callable[..., RosbridgeLink] = RosbridgeLink,
    ) -> None:
        self._settings = settings
        self._now = now
        self._link_factory = link_factory
        self._links: dict[uuid.UUID, tuple[str, RosbridgeLink]] = {}
        self._refused: set[uuid.UUID] = set()
        _configure_roslibpy(settings)

    @staticmethod
    def enabled_for(settings: Settings) -> bool:
        return settings.rosbridge_enabled and settings.robot_mode in ("lan", "fake")

    def url_for(self, robot: RobotRef) -> str | None:
        """ws URL of the robot's rosbridge, or None when it must not be used."""
        if not self.enabled_for(self._settings) or not robot.base_url:
            return None
        if not robot.namespace or not _NAMESPACE.fullmatch(robot.namespace.strip("/")):
            return None
        parts = urlsplit(robot.base_url)
        host = parts.hostname
        if not host:
            return None
        if self._settings.robot_mode == "fake":
            if host.lower() not in self._settings.fake_robot_host_set:
                return None  # fail closed, like the REST gateway
            # The fake robot serves its rosbridge simulation on its API port.
            return f"ws://{parts.netloc}"
        host = f"[{host}]" if ":" in host else host
        return f"ws://{host}:{self._settings.rosbridge_port}"

    def reading(self, robot: RobotRef, at: datetime) -> RosReading | None:
        """None: rosbridge is not used for this robot (polling only)."""
        url = self.url_for(robot)
        if url is None:
            if robot.id not in self._refused and self.enabled_for(self._settings):
                self._refused.add(robot.id)
                logger.info("rosbridge %s: not used (no LAN address or namespace)", robot.name)
            self._drop(robot.id)
            return None
        self._refused.discard(robot.id)
        key = f"{url}|{robot.namespace}"
        known = self._links.get(robot.id)
        if known is not None and known[0] != key:  # address or namespace changed
            self._drop(robot.id)
            known = None
        if known is None:
            link = self._link_factory(
                robot.name,
                url,
                robot.namespace or "",
                now=self._now,
                stale_s=self._settings.rosbridge_stale_seconds,
                tap_grace_s=self._settings.rosbridge_tap_grace_seconds,
            )
            try:
                link.start()
            except Exception as exc:
                logger.warning("rosbridge %s: could not start (%s)", robot.name, type(exc).__name__)
                return RosReading(connected=False)
            known = (key, link)
            self._links[robot.id] = known
        return known[1].reading(at)

    def _drop(self, robot_id: uuid.UUID) -> None:
        known = self._links.pop(robot_id, None)
        if known is not None:
            known[1].stop()

    def close(self) -> None:
        for robot_id in list(self._links):
            self._drop(robot_id)


_configured = False


def _configure_roslibpy(settings: Settings) -> None:
    """Reconnect quickly (Twisted's default backoff grows to an hour) and keep the transport's
    own logging quiet: it could print the robot's address (B7)."""
    global _configured
    if _configured or not RosbridgeHub.enabled_for(settings):
        return
    from roslibpy.comm import select_factory

    factory = select_factory()
    factory.set_initial_delay(1.0)
    factory.set_max_delay(settings.rosbridge_reconnect_max_seconds)
    logging.getLogger("roslibpy").setLevel(logging.WARNING)
    logging.getLogger("twisted").setLevel(logging.ERROR)
    _configured = True
