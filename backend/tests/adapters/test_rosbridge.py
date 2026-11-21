"""rosbridge telemetry add-on: subscribe only, reconnects, stale topics give no evidence.

A small rosbridge v2 server runs in the test's event loop; the roslibpy client runs in its own
(Twisted reactor) thread, as in the worker.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import SecretStr
from websockets.asyncio.server import Server, ServerConnection, serve

from app.adapters.robots.base import RobotRef
from app.adapters.robots.tactile_rosbridge import (
    ALLOWED_OPS,
    RosbridgeHub,
    RosbridgeLink,
    RosbridgeWriteRefused,
    _read_only_ros_class,
    guard_protocol,
)
from app.core.config import Settings

NS = "tr3_1"


class FakeRosbridge:
    """Records every op a client sends; publishes only to subscribers."""

    def __init__(self) -> None:
        self.ops: list[dict[str, Any]] = []
        self.conns: dict[ServerConnection, set[str]] = {}
        self.server: Server | None = None
        self.port = 0

    async def start(self, port: int = 0) -> None:
        self.server = await serve(self._handle, "127.0.0.1", port)
        self.port = port or self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()
        self.conns.clear()

    async def _handle(self, conn: ServerConnection) -> None:
        self.conns[conn] = set()
        try:
            async for raw in conn:
                msg = json.loads(raw)
                self.ops.append(msg)
                if msg.get("op") == "subscribe":
                    self.conns[conn].add(msg["topic"])
        finally:
            self.conns.pop(conn, None)

    def subscribed(self) -> set[str]:
        return {t for topics in self.conns.values() for t in topics}

    async def publish(self, relative: str, msg: dict[str, Any]) -> None:
        topic = f"/{NS}/{relative}"
        for conn, topics in list(self.conns.items()):
            if topic in topics:
                await conn.send(json.dumps({"op": "publish", "topic": topic, "msg": msg}))


class Clock:
    def __init__(self) -> None:
        self.t = datetime(2026, 11, 21, 10, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.t


async def eventually(check: Any, within_s: float = 10) -> None:
    deadline = asyncio.get_running_loop().time() + within_s
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "condition not met in time"
        await asyncio.sleep(0.05)


@pytest.fixture(scope="module", autouse=True)
def fast_reconnect() -> None:
    from roslibpy.comm import select_factory

    factory = select_factory()
    factory.set_initial_delay(0.2)
    factory.set_max_delay(1.0)


@pytest.fixture
async def bridge() -> AsyncIterator[FakeRosbridge]:
    server = FakeRosbridge()
    await server.start()
    yield server
    if server.server is not None:
        server.server.close()


@pytest.fixture
async def link(bridge: FakeRosbridge) -> AsyncIterator[tuple[RosbridgeLink, Clock]]:
    clock = Clock()
    lk = RosbridgeLink("tr3-1", f"ws://127.0.0.1:{bridge.port}", NS, now=clock.now, stale_s=10)
    lk.start()
    yield lk, clock
    lk.stop()


async def test_it_only_subscribes_and_reads_the_three_topics(
    bridge: FakeRosbridge, link: tuple[RosbridgeLink, Clock]
) -> None:
    lk, clock = link
    topics = {f"/{NS}/battery_state", f"/{NS}/odom", f"/{NS}/input_at_waypoint/input"}
    await eventually(lambda: bridge.subscribed() == topics)
    clock.t += timedelta(seconds=6)  # past the tap grace after connecting

    await bridge.publish("battery_state", {"percentage": 0.42, "power_supply_status": 1})
    await bridge.publish("odom", {"twist": {"twist": {"linear": {"x": 0.6, "y": 0.8}}}})
    await bridge.publish("input_at_waypoint/input", {})
    await eventually(lambda: lk.reading(clock.now()).taps != ())

    reading = lk.reading(clock.now())
    assert reading.connected is True
    assert (reading.charging, reading.battery_pct, reading.speed_mps) == (True, 42.0, 1.0)
    assert reading.taps == (clock.now(),)
    assert {op["op"] for op in bridge.ops} <= ALLOWED_OPS


async def test_a_silent_topic_goes_stale_and_gives_no_evidence(
    bridge: FakeRosbridge, link: tuple[RosbridgeLink, Clock]
) -> None:
    lk, clock = link
    await eventually(lambda: len(bridge.subscribed()) == 3)
    await bridge.publish("battery_state", {"percentage": 0.5, "power_supply_status": 2})
    await eventually(lambda: lk.reading(clock.now()).charging is False)

    clock.t += timedelta(seconds=11)

    reading = lk.reading(clock.now())
    assert reading.connected is True  # the socket is fine, the topic is silent
    assert (reading.charging, reading.battery_pct, reading.speed_mps) == (None, None, None)


async def test_it_reconnects_and_subscribes_again_after_the_socket_drops(
    bridge: FakeRosbridge, link: tuple[RosbridgeLink, Clock]
) -> None:
    lk, clock = link
    await eventually(lambda: len(bridge.subscribed()) == 3)
    port = bridge.port

    await bridge.stop()
    await eventually(lambda: not lk.reading(clock.now()).connected)
    clock.t += timedelta(seconds=11)
    assert lk.reading(clock.now()).charging is None  # down: polling decides alone

    await bridge.start(port)
    await eventually(lambda: len(bridge.subscribed()) == 3, within_s=15)
    await bridge.publish("battery_state", {"percentage": 0.9, "power_supply_status": 4})
    await eventually(lambda: lk.reading(clock.now()).battery_pct == 90.0)
    assert lk.reading(clock.now()).connected is True
    assert {op["op"] for op in bridge.ops} == {"subscribe"}


async def test_malformed_messages_are_ignored(
    bridge: FakeRosbridge, link: tuple[RosbridgeLink, Clock]
) -> None:
    lk, clock = link
    await eventually(lambda: len(bridge.subscribed()) == 3)
    clock.t += timedelta(seconds=6)
    await bridge.publish("battery_state", {"percentage": float("nan"), "power_supply_status": 9})
    await bridge.publish("odom", {"twist": "nonsense"})
    await bridge.publish("battery_state", {"percentage": 1.7, "power_supply_status": 0})
    await bridge.publish("input_at_waypoint/input", {})  # still subscribed afterwards
    await eventually(lambda: lk.reading(clock.now()).taps != ())

    reading = lk.reading(clock.now())
    assert (reading.charging, reading.battery_pct, reading.speed_mps) == (None, None, None)


async def test_a_tap_replayed_right_after_a_reconnect_is_ignored_b8(
    bridge: FakeRosbridge, link: tuple[RosbridgeLink, Clock], caplog: pytest.LogCaptureFixture
) -> None:
    """A latched publisher would hand every new subscription the last (old) tap. Kept taps are
    logged (the B8 field test reads them)."""
    caplog.set_level(logging.INFO, logger="app.robots.rosbridge")
    lk, clock = link
    await eventually(lambda: len(bridge.subscribed()) == 3)
    await bridge.publish("input_at_waypoint/input", {})  # replayed on subscribe
    await bridge.publish("battery_state", {"percentage": 0.5, "power_supply_status": 2})
    await eventually(lambda: lk.reading(clock.now()).charging is False)
    assert lk.reading(clock.now()).taps == ()

    port = bridge.port
    await bridge.stop()
    await eventually(lambda: not lk.reading(clock.now()).connected)
    clock.t += timedelta(seconds=60)
    await bridge.start(port)
    await eventually(lambda: len(bridge.subscribed()) == 3, within_s=15)
    await bridge.publish("input_at_waypoint/input", {})  # replayed again after the reconnect
    await bridge.publish("battery_state", {"percentage": 0.6, "power_supply_status": 2})
    await eventually(lambda: lk.reading(clock.now()).battery_pct == 60.0)  # in order: handled
    assert lk.reading(clock.now()).taps == ()
    clock.t += timedelta(seconds=6)
    await bridge.publish("input_at_waypoint/input", {})  # a real tap later
    await eventually(lambda: lk.reading(clock.now()).taps != ())
    assert lk.reading(clock.now()).taps == (clock.now(),)
    seen = [r.getMessage() for r in caplog.records if "tap seen" in r.getMessage()]
    assert len(seen) == 1


# ---------- never anything but a subscription ----------


async def test_nothing_that_writes_can_be_sent(
    bridge: FakeRosbridge, link: tuple[RosbridgeLink, Clock]
) -> None:
    import roslibpy

    lk, _ = link
    await eventually(lambda: len(bridge.subscribed()) == 3)
    ros = lk._ros
    attempts = [
        lambda: roslibpy.Topic(ros, f"/{NS}/cmd_vel", "geometry_msgs/Twist").publish(
            roslibpy.Message({"linear": {"x": 1.0}})
        ),
        lambda: roslibpy.Topic(ros, f"/{NS}/goal_pose", "geometry_msgs/PoseStamped").advertise(),
        lambda: roslibpy.Topic(ros, f"/{NS}/input_at_waypoint/input", "std_msgs/Empty").publish(
            roslibpy.Message({})
        ),
        lambda: roslibpy.Service(ros, "/rosapi/topics", "rosapi/Topics").call(
            roslibpy.ServiceRequest(), callback=lambda _: None
        ),
        lambda: ros.get_topics(callback=lambda _: None),
        lambda: ros.set_status_level("info", 1),
    ]
    for attempt in attempts:
        with pytest.raises(RosbridgeWriteRefused):
            attempt()

    await asyncio.sleep(0.5)
    assert {op["op"] for op in bridge.ops} == {"subscribe"}


@pytest.mark.parametrize(
    "op", ["publish", "advertise", "call_service", "send_action_goal", "set_level", None]
)
def test_the_protocol_guard_refuses_every_op_but_subscriptions(op: str | None) -> None:
    sent: list[bytes] = []

    class Proto:
        def send_message(self, payload: bytes) -> None:
            sent.append(payload)

    proto = guard_protocol(Proto())
    proto.send_message(json.dumps({"op": "subscribe", "topic": "/x/odom"}).encode())
    proto.send_message(json.dumps({"op": "unsubscribe", "topic": "/x/odom"}).encode())
    with pytest.raises(RosbridgeWriteRefused):
        proto.send_message(json.dumps({"op": op, "topic": "/x/cmd_vel"}).encode())
    with pytest.raises(RosbridgeWriteRefused):
        proto.send_message(b"not json")
    assert len(sent) == 2
    assert guard_protocol(proto) is proto  # never wrapped twice


def test_read_only_ros_is_a_roslibpy_ros() -> None:
    import roslibpy

    assert issubclass(_read_only_ros_class(), roslibpy.Ros)


# ---------- which robots use it ----------


def ref(base_url: str | None, namespace: str | None = NS) -> RobotRef:
    return RobotRef(
        id=uuid.uuid4(),
        name="tr3-1",
        model="TR3",
        namespace=namespace,
        base_url=base_url,
        cloud_token=SecretStr("t"),
        charging_destination=None,
    )


@pytest.mark.parametrize(
    ("mode", "enabled", "base_url", "namespace", "expected"),
    [
        ("lan", True, "http://192.168.1.20:18080", NS, "ws://192.168.1.20:9090"),
        ("lan", True, "http://[fd00::5]:18080", NS, "ws://[fd00::5]:9090"),
        ("lan", False, "http://192.168.1.20:18080", NS, None),
        ("cloud", True, "http://192.168.1.20:18080", NS, None),
        ("fake", True, "http://fake-robot-1:18080", NS, "ws://fake-robot-1:18080"),
        ("fake", True, "http://192.168.1.20:18080", NS, None),  # never a real robot
        ("lan", True, None, NS, None),
        ("lan", True, "http://192.168.1.20:18080", None, None),
        ("lan", True, "http://192.168.1.20:18080", "tr3_1/../x", None),
        ("lan", True, "http://192.168.1.20:18080", "/tr3_1/", "ws://192.168.1.20:9090"),
    ],
)
def test_rosbridge_only_on_lan_and_fake_robots(
    mode: str, enabled: bool, base_url: str | None, namespace: str | None, expected: str | None
) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        robot_mode=mode,
        rosbridge_enabled=enabled,
        jwt_secret=SecretStr("x" * 40),
        fernet_key=SecretStr("ZmDfcTF7_60GrrY167zsiPd67pEvs0aGOv2oasOM1Pg="),
    )
    hub = RosbridgeHub(settings, now=lambda: datetime.now(UTC))

    assert hub.url_for(ref(base_url, namespace)) == expected
    if expected is None:
        assert hub.reading(ref(base_url, namespace), datetime.now(UTC)) is None


def test_the_hub_keeps_one_link_per_robot_and_replaces_it_when_the_address_changes() -> None:
    started: list[str] = []
    stopped: list[str] = []

    class StubLink:
        def __init__(self, name: str, url: str, namespace: str, **_: Any) -> None:
            self.url = url

        def start(self) -> None:
            started.append(self.url)

        def stop(self) -> None:
            stopped.append(self.url)

        def reading(self, at: datetime) -> Any:
            return self.url

    settings = Settings(_env_file=None, robot_mode="fake", rosbridge_enabled=True)  # type: ignore[call-arg]
    hub = RosbridgeHub(settings, now=lambda: datetime.now(UTC), link_factory=StubLink)
    robot = ref("http://fake-robot-1:18080")
    now = datetime.now(UTC)

    assert hub.reading(robot, now) == "ws://fake-robot-1:18080"
    assert hub.reading(robot, now) == "ws://fake-robot-1:18080"
    moved = RobotRef(**{**robot.__dict__, "base_url": "http://fake-robot-2:18080"})
    assert hub.reading(moved, now) == "ws://fake-robot-2:18080"
    hub.close()

    assert started == ["ws://fake-robot-1:18080", "ws://fake-robot-2:18080"]
    assert stopped == ["ws://fake-robot-1:18080", "ws://fake-robot-2:18080"]


@pytest.mark.parametrize(
    ("mode", "setting", "expected"),
    [("fake", None, True), ("lan", None, False), ("lan", True, True), ("fake", False, False)],
)
def test_taps_confirm_stops_on_fake_robots_only_until_b8(
    mode: str, setting: bool | None, expected: bool
) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        robot_mode=mode,
        rosbridge_tap_confirms_stop=setting,
        jwt_secret=SecretStr("x" * 40),
        fernet_key=SecretStr("ZmDfcTF7_60GrrY167zsiPd67pEvs0aGOv2oasOM1Pg="),
    )
    assert settings.rosbridge_taps_confirm is expected
