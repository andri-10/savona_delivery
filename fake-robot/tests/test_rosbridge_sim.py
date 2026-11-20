"""The fake robot's rosbridge simulation: read-only topics, forbidden ops recorded, debug modes."""

import json
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.main import create_app
from tests.test_fake_robot import mission, settings


@pytest.fixture
def client() -> Any:
    app = create_app(settings(robot_id="tr3-9"), simulate=False)
    with TestClient(app) as c:
        yield c


def subscribe(ws: Any, *relative: str) -> None:
    for r in relative:
        ws.send_text(
            json.dumps({"op": "subscribe", "id": f"s:{r}", "topic": f"/tr3_9/{r}", "type": "x"})
        )


def next_on(ws: Any, topic: str, limit: int = 50) -> dict[str, Any]:
    for _ in range(limit):
        msg: dict[str, Any] = ws.receive_json()
        assert msg["op"] == "publish"
        if msg["topic"] == topic:
            return msg["msg"]  # type: ignore[no-any-return]
    raise AssertionError(f"nothing on {topic}")


def rosbridge_state(client: TestClient) -> dict[str, Any]:
    state: dict[str, Any] = client.get("/debug/state").json()["rosbridge"]
    return state


def test_battery_and_odom_are_published_to_subscribers(client: TestClient) -> None:
    with client.websocket_connect("/") as ws:
        subscribe(ws, "battery_state", "odom")
        battery = next_on(ws, "/tr3_9/battery_state")
        odom = next_on(ws, "/tr3_9/odom")

    assert battery["percentage"] == 1.0  # ROS 2: 0..1
    assert battery["power_supply_status"] in (2, 4)  # not charging (at the start pose)
    assert odom["twist"]["twist"]["linear"] == {"x": 0.0, "y": 0.0, "z": 0.0}


def test_a_customer_tap_is_published_on_input_at_waypoint(client: TestClient) -> None:
    client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))
    for _ in range(600):  # drive until it waits at the stop
        if client.post("/debug/step", params={"seconds": 1}).json()["wait_remaining_time"] > 0:
            break
    with client.websocket_connect("/") as ws:
        subscribe(ws, "input_at_waypoint/input")
        time.sleep(0.2)
        assert client.post("/debug/tap").json() == {"tapped": True}
        client.post("/debug/step", params={"seconds": 1})  # leaves the stop

        assert next_on(ws, "/tr3_9/input_at_waypoint/input") == {}

    assert rosbridge_state(client)["published"]["input_at_waypoint/input"] == 1


@pytest.mark.parametrize(
    "op",
    [
        {"op": "publish", "topic": "/tr3_9/cmd_vel", "msg": {"linear": {"x": 1.0}}},
        {"op": "advertise", "topic": "/tr3_9/goal_pose", "type": "geometry_msgs/PoseStamped"},
        {"op": "publish", "topic": "/tr3_9/input_at_waypoint/input", "msg": {}},
        {"op": "call_service", "service": "/rosapi/topics"},
        {"op": "send_action_goal", "action": "/tr3_9/navigate_to_pose"},
    ],
)
def test_anything_but_a_subscription_is_refused_and_recorded(
    client: TestClient, op: dict[str, Any]
) -> None:
    before = client.get("/status").json()
    with client.websocket_connect("/") as ws:
        ws.send_text(json.dumps(op))
        time.sleep(0.1)

    state = rosbridge_state(client)
    assert state["forbidden_total"] == 1
    assert state["forbidden"][0]["op"] == op["op"]
    assert client.get("/status").json() == before  # nothing happened to the robot
    client.post("/debug/reset")
    assert rosbridge_state(client)["forbidden_total"] == 1  # the record survives a reset


def test_silent_mode_keeps_the_socket_but_publishes_nothing(client: TestClient) -> None:
    with client.websocket_connect("/") as ws:
        subscribe(ws, "battery_state")
        next_on(ws, "/tr3_9/battery_state")
        client.post("/debug/rosbridge", params={"mode": "silent"})
        before = rosbridge_state(client)["published"]["battery_state"]
        time.sleep(1.3)
        state = rosbridge_state(client)

    assert state["clients"] == 1
    assert state["published"]["battery_state"] == before


def test_down_mode_closes_and_refuses_connections(client: TestClient) -> None:
    with client.websocket_connect("/") as ws:
        subscribe(ws, "battery_state")
        next_on(ws, "/tr3_9/battery_state")
        client.post("/debug/rosbridge", params={"mode": "down"})
        with pytest.raises(WebSocketDisconnect):
            for _ in range(50):
                ws.receive_json()

    with pytest.raises(WebSocketDisconnect), client.websocket_connect("/") as ws:
        ws.receive_json()
    client.post("/debug/rosbridge", params={"mode": "up"})
    with client.websocket_connect("/") as ws:
        subscribe(ws, "battery_state")
        assert next_on(ws, "/tr3_9/battery_state")["present"] is True


def test_charging_at_the_charger_is_reported(client: TestClient) -> None:
    client.post("/debug/battery", params={"pct": 40})
    client.post("/execute_mission", json=mission("CHARGER_1", mission_type="parking"))
    client.post("/debug/step", params={"seconds": 600})
    with client.websocket_connect("/") as ws:
        subscribe(ws, "battery_state")
        battery = next_on(ws, "/tr3_9/battery_state")

    assert battery["power_supply_status"] == 1  # CHARGING


def test_replay_mode_hands_each_new_subscription_an_old_tap(client: TestClient) -> None:
    client.post("/debug/rosbridge", params={"mode": "up", "replay_tap": True})
    with client.websocket_connect("/") as ws:
        subscribe(ws, "input_at_waypoint/input")
        assert next_on(ws, "/tr3_9/input_at_waypoint/input") == {}
    client.post("/debug/reset")
    assert rosbridge_state(client)["replay_tap"] is False
