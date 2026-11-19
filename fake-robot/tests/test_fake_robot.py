"""Fake robot: the manual's API shapes and the simulated behaviour."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Destination, Settings, load_destinations
from app.main import _simulate, create_app
from app.sim import FakeRobot

CAMPUS_MAP = Path(__file__).resolve().parents[2] / "backend/app/seed_data/campus_map.json"

# Keys of the GET /status example in the TR3 developer manual (docs/context/03-robots.md §4).
MANUAL_STATUS_KEYS = [
    "current_mission_destinations",
    "x",
    "y",
    "yaw",
    "battery_percentage",
    "current_destination_index",
    "wait_remaining_time",
    "loop_mission",
    "last_mission_type",
    "last_mission_aborted",
    "occupied",
    "paused",
    "localization_received",
    "odom_received",
    "localization_is_fine",
    "navigation_is_fine",
    "configuration_is_fine",
    "network_is_fine",
    "cameras_are_fine",
    "cloud_is_fine",
    "error_message",
]

MAP = {d["name"]: d for d in json.loads(CAMPUS_MAP.read_text())["destinations"]}


def dest(name: str) -> dict[str, Any]:
    d = MAP[name]
    return {"x": d["x"], "y": d["y"], "yaw": d["yaw"], "name": name}


def mission(*names: str, mission_type: str = "delivery", **extra: Any) -> dict[str, Any]:
    return {
        "destinations": [dest(n) for n in names],
        "mission_type": mission_type,
        "loop_mission": False,
        **extra,
    }


def settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "robot_id": "tr3-test",
        "robot_model": "TR3",
        "destinations_file": str(CAMPUS_MAP),
        "auto_tap_probability": 0.0,  # tests tap explicitly unless they say otherwise
        "seed": 7,
        "wait_timeout_s": 60,
    }
    return Settings(**(base | overrides))


@pytest.fixture
async def make_client() -> AsyncIterator[Any]:
    clients: list[AsyncClient] = []

    async def make(**overrides: Any) -> tuple[AsyncClient, FakeRobot]:
        app = create_app(settings(**overrides), simulate=False)
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://fake-robot.test")
        clients.append(client)
        return client, app.state.robot

    yield make
    for c in clients:
        await c.aclose()


@pytest.fixture
async def robot_api(make_client: Any) -> tuple[AsyncClient, FakeRobot]:
    result: tuple[AsyncClient, FakeRobot] = await make_client()
    return result


async def step(client: AsyncClient, seconds: float) -> dict[str, Any]:
    res = await client.post("/debug/step", params={"seconds": seconds})
    assert res.status_code == 200
    body: dict[str, Any] = res.json()
    return body


# ---------- the manual's shapes ----------


async def test_status_has_exactly_the_manual_keys_in_order(robot_api: Any) -> None:
    client, _ = robot_api
    body = (await client.get("/status")).json()

    assert list(body) == MANUAL_STATUS_KEYS
    assert body["last_mission_type"] == ""  # idle before any mission (B8 note)
    assert body["loop_mission"] is False


async def test_status_while_moving_keeps_the_manual_types(robot_api: Any) -> None:
    client, _ = robot_api
    await client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))
    body = await step(client, 5)

    assert list(body) == MANUAL_STATUS_KEYS
    assert body["occupied"] is True
    assert body["last_mission_type"] == "delivery"
    assert [d["name"] for d in body["current_mission_destinations"]] == ["B1_ENTRANCE", "DEPOT"]
    assert set(body["current_mission_destinations"][0]) == {"x", "y", "yaw", "name"}
    assert isinstance(body["current_destination_index"], int)


async def test_loop_mission_true_is_refused(robot_api: Any) -> None:
    client, robot = robot_api
    res = await client.post(
        "/execute_mission", json=mission("B1_ENTRANCE", "DEPOT") | {"loop_mission": True}
    )

    assert res.status_code == 400
    assert robot.missions_received == 0


async def test_requests_outside_the_manual_are_refused(robot_api: Any) -> None:
    client, robot = robot_api
    extra_field = mission("B1_ENTRANCE", "DEPOT", speed=2.0)
    unknown_type = mission("B1_ENTRANCE", "DEPOT", mission_type="charge")
    missing_loop = {k: v for k, v in mission("B1_ENTRANCE", "DEPOT").items() if k != "loop_mission"}

    for body in (extra_field, unknown_type, missing_loop):
        assert (await client.post("/execute_mission", json=body)).status_code == 400
    assert (await client.post("/cmd_vel", json={"linear": {"x": 1}})).status_code == 404
    assert (await client.post("/say", json={"message": "hi", "volume": 9})).status_code == 400
    assert robot.missions_received == 0


async def test_delivery_takes_at_most_three_stops_plus_return(robot_api: Any) -> None:
    client, _ = robot_api
    too_many = mission("B1_ENTRANCE", "B2_ENTRANCE", "B3_ENTRANCE", "B4_ENTRANCE", "DEPOT")

    assert (await client.post("/execute_mission", json=too_many)).status_code == 400
    clear = mission(
        "B1_ENTRANCE", "B2_ENTRANCE", "B3_ENTRANCE", "B4_ENTRANCE", "DEPOT", mission_type="clear"
    )
    assert (await client.post("/execute_mission", json=clear)).status_code == 200


async def test_unknown_destinations_are_refused(robot_api: Any) -> None:
    client, _ = robot_api
    body = mission("B1_ENTRANCE", "DEPOT")
    body["destinations"][0]["x"] += 5  # not where B1_ENTRANCE is

    assert (await client.post("/execute_mission", json=body)).status_code == 400


async def test_a_second_mission_while_busy_is_409(robot_api: Any) -> None:
    client, robot = robot_api
    assert (await client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))).is_success

    res = await client.post("/execute_mission", json=mission("B2_ENTRANCE", "DEPOT"))

    assert res.status_code == 409
    assert robot.missions_received == 1


async def test_access_codes_only_on_a_tr4_single_locked_stop(make_client: Any) -> None:
    tr3, _ = await make_client()
    tr4, _ = await make_client(robot_model="TR4", robot_id="tr4-test")
    one_stop = mission("B2_ENTRANCE", "DEPOT", access_code="123456")
    two_stops = mission("B1_ENTRANCE", "B2_ENTRANCE", "DEPOT", access_code="123456")

    assert (await tr3.post("/execute_mission", json=one_stop)).status_code == 400
    assert (await tr4.post("/execute_mission", json=two_stops)).status_code == 400
    assert (await tr4.post("/execute_mission", json=one_stop)).status_code == 200
    state = (await tr4.get("/debug/state")).json()
    assert state["access_code_set"] is True
    assert "123456" not in json.dumps(state)


# ---------- simulation ----------


async def test_a_delivery_visits_each_stop_in_order_and_ends_at_the_return_point(
    robot_api: Any,
) -> None:
    client, robot = robot_api
    await client.post("/execute_mission", json=mission("B1_ENTRANCE", "B2_ENTRANCE", "DEPOT"))
    indexes = []
    for _ in range(400):
        body = await step(client, 2)
        if body["wait_remaining_time"] > 0:
            await client.post("/debug/tap")
        indexes.append(body["current_destination_index"])
        if not body["occupied"]:
            break

    assert body["occupied"] is False
    assert body["last_mission_aborted"] is False
    assert (body["x"], body["y"]) == (MAP["DEPOT"]["x"], MAP["DEPOT"]["y"])
    assert sorted(set(indexes)) == [0, 1, 2]
    assert indexes == sorted(indexes)  # the index only moves forward
    assert [s.outcome for s in robot.stop_log] == ["tapped", "tapped"]


async def test_the_robot_waits_at_a_stop_and_leaves_on_a_tap(robot_api: Any) -> None:
    client, robot = robot_api
    await client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))
    body = await step(client, 60)  # B1 is ~39.6 m away: 49.5 s at 0.8 m/s

    assert body["current_destination_index"] == 0
    assert 0 < body["wait_remaining_time"] <= 60
    body = await step(client, 5)
    assert body["wait_remaining_time"] < 60
    assert (await client.post("/debug/tap")).json() == {"tapped": True}

    body = await step(client, 0.5)
    assert body["current_destination_index"] == 1
    assert body["wait_remaining_time"] == 0
    (log,) = robot.stop_log
    assert log.outcome == "tapped" and log.wait_left_s > 1


async def test_without_a_tap_the_robot_leaves_when_the_wait_times_out(robot_api: Any) -> None:
    client, robot = robot_api
    await client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))
    await step(client, 60)

    body = await step(client, 61)

    assert body["current_destination_index"] == 1
    assert [s.outcome for s in robot.stop_log] == ["timed_out"]


async def test_simulated_customers_tap_at_random_but_reproducibly(make_client: Any) -> None:
    outcomes = []
    for _ in range(2):
        client, robot = await make_client(auto_tap_probability=0.5, seed=42)
        await client.post(
            "/execute_mission", json=mission("B1_ENTRANCE", "B2_ENTRANCE", "B3_ENTRANCE", "DEPOT")
        )
        await step(client, 2000)
        outcomes.append([(s.outcome, s.wait_left_s) for s in robot.stop_log])

    assert outcomes[0] == outcomes[1]
    assert len(outcomes[0]) == 3


async def test_parking_missions_do_not_wait(robot_api: Any) -> None:
    client, robot = robot_api
    await client.post(
        "/execute_mission", json=mission("B5_SIDE_DOOR", "DEPOT", mission_type="parking")
    )

    body = await step(client, 200)

    assert body["occupied"] is False
    assert robot.stop_log == []


async def test_stop_mission_aborts_and_the_robot_stays_where_it_is(robot_api: Any) -> None:
    client, _ = robot_api
    await client.post("/execute_mission", json=mission("B2_ENTRANCE", "DEPOT"))
    moving = await step(client, 10)

    assert (await client.post("/stop_mission")).status_code == 200
    stopped = await step(client, 10)

    assert stopped["last_mission_aborted"] is True
    assert stopped["occupied"] is False
    assert (stopped["x"], stopped["y"]) == (moving["x"], moving["y"])
    # A new mission clears the flag.
    await client.post("/execute_mission", json=mission("DEPOT"))
    assert (await client.get("/status")).json()["last_mission_aborted"] is False


async def test_the_battery_drains_while_moving_and_waiting(robot_api: Any) -> None:
    client, _ = robot_api
    await client.post("/execute_mission", json=mission("B3_ENTRANCE", "DEPOT"))

    body = await step(client, 60)  # one minute of driving: 1.4 Wh of 576 Wh

    assert body["battery_percentage"] == pytest.approx(100 - 100 * 1.4 / 576, abs=0.01)


async def test_the_robot_charges_at_its_charging_destination(robot_api: Any) -> None:
    client, robot = robot_api
    await client.post("/debug/battery", params={"pct": 20})
    await client.post("/execute_mission", json=mission("CHARGER_1", mission_type="parking"))
    await step(client, 10)
    assert robot.charging is True
    before = (await client.get("/status")).json()["battery_percentage"]

    after = (await step(client, 600))["battery_percentage"]  # 10 min at 512 W ≈ 85 Wh

    assert after == pytest.approx(before + 100 * 512 / 6 / 576, abs=0.5)
    await step(client, 36000)
    assert (await client.get("/status")).json()["battery_percentage"] == 100
    assert robot.charging is False


async def test_an_empty_battery_stops_the_robot(robot_api: Any) -> None:
    client, _ = robot_api
    await client.post("/debug/battery", params={"pct": 0})
    await client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))

    body = await step(client, 30)

    assert (body["x"], body["y"]) == (0.0, 0.0)


async def test_the_background_loop_runs_time_scaled() -> None:
    known = load_destinations(str(CAMPUS_MAP))
    robot = FakeRobot.create(settings(time_scale=50, tick_s=0.02), known)
    robot.execute_mission(
        [Destination(**dest("B3_ENTRANCE")), Destination(**dest("DEPOT"))], "delivery", False, None
    )
    task = asyncio.create_task(_simulate(robot, robot.settings))
    await asyncio.sleep(0.4)  # ≈ 20 simulated seconds → ≈ 16 m at 0.8 m/s
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert 8 < robot.x < 30


# ---------- debug endpoints ----------


async def test_forced_error_shows_in_the_health_flags_and_blocks_missions(robot_api: Any) -> None:
    client, _ = robot_api
    await client.post("/debug/fail", params={"message": "Lidar blocked"})

    body = (await client.get("/status")).json()
    res = await client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))

    assert body["navigation_is_fine"] is False
    assert body["error_message"] == "Lidar blocked"
    assert res.status_code == 409
    await client.post("/debug/recover")
    assert (await client.get("/status")).json()["error_message"] == ""


async def test_an_offline_robot_does_not_answer_its_api(robot_api: Any) -> None:
    client, _ = robot_api
    await client.post("/debug/offline", params={"seconds": 60})

    assert (await client.get("/status")).status_code == 503
    assert (await client.post("/stop_mission")).status_code == 503
    await client.post("/debug/online")
    assert (await client.get("/status")).status_code == 200


async def test_occupied_without_our_mission_refuses_new_missions(robot_api: Any) -> None:
    client, _ = robot_api
    await client.post("/debug/occupied", params={"value": True})

    assert (await client.get("/status")).json()["occupied"] is True
    res = await client.post("/execute_mission", json=mission("B1_ENTRANCE", "DEPOT"))
    assert res.status_code == 409


async def test_cloud_destination_listing_has_the_directus_shape(robot_api: Any) -> None:
    client, _ = robot_api
    body = (await client.get("/items/Destination")).json()

    assert set(body) == {"data"}
    assert {d["name"] for d in body["data"]} == set(MAP)
    assert set(body["data"][0]) == {"x", "y", "yaw", "name"}


async def test_say_is_accepted(robot_api: Any) -> None:
    client, _ = robot_api
    assert (await client.post("/say", json={"message": "ciao"})).status_code == 200


async def test_debug_endpoints_can_be_switched_off(make_client: Any) -> None:
    client, _ = await make_client(debug_endpoints=False)
    assert (await client.post("/debug/tap")).status_code == 404


async def test_wrong_json_types_are_refused_not_coerced(robot_api: Any) -> None:
    client, robot = robot_api
    as_strings = mission("B1_ENTRANCE", "DEPOT")
    as_strings["destinations"][0]["x"] = "38.2"
    loop_as_string = mission("B1_ENTRANCE", "DEPOT") | {"loop_mission": "false"}

    for body in (as_strings, loop_as_string):
        assert (await client.post("/execute_mission", json=body)).status_code == 400
    assert robot.missions_received == 0


async def test_the_background_clock_can_be_frozen_and_taps_switched(robot_api: Any) -> None:
    client, robot = robot_api
    assert (await client.post("/debug/time_scale", params={"value": 0})).json() == {"time_scale": 0}
    assert robot.time_scale == 0
    await client.post("/debug/auto_tap", params={"probability": 1})
    assert robot.auto_tap_probability == 1
    await client.post("/debug/reset")
    assert robot.time_scale == robot.settings.time_scale


async def test_the_tr4_keypad_opens_only_with_the_mission_code(make_client: Any) -> None:
    client, robot = await make_client(robot_model="TR4")
    destinations = [robot.known_destinations[1], robot.known_destinations[0]]
    body = {
        "destinations": [d.model_dump() for d in destinations],
        "mission_type": "delivery",
        "loop_mission": False,
        "access_code": "123456",
    }
    assert (await client.post("/execute_mission", json=body)).status_code == 200
    while robot.wait_remaining <= 0:
        robot.step(1.0)

    none = await client.post("/debug/tap")
    wrong = await client.post("/debug/tap", json={"code": "654321"})
    right = await client.post("/debug/tap", json={"code": "123456"})
    robot.step(0.5)

    assert [r.json()["tapped"] for r in (none, wrong, right)] == [False, False, True]
    state = (await client.get("/debug/state")).json()
    assert state["door_opened"] is True and state["wrong_codes"] == 2
    assert "123456" not in str(state)


async def test_a_no_show_makes_exactly_the_next_visit_time_out(make_client: Any) -> None:
    client, robot = await make_client(auto_tap_probability=1.0)
    stop = robot.known_destinations[1]
    await client.post("/debug/no_show", params={"destination": stop.name})
    body = {
        "destinations": [stop.model_dump(), robot.known_destinations[0].model_dump()],
        "mission_type": "delivery",
        "loop_mission": False,
    }

    outcomes = []
    for _ in range(2):
        assert (await client.post("/execute_mission", json=body)).status_code == 200
        while robot.occupied:
            robot.step(1.0)
        outcomes.append(robot.stop_log[-1].outcome)

    assert outcomes == ["timed_out", "tapped"]
    assert (await client.get("/debug/state")).json()["no_show"] == []


async def test_simulated_customers_can_take_a_fixed_time_to_tap(make_client: Any) -> None:
    client, robot = await make_client()
    await client.post("/debug/auto_tap", params={"probability": 1, "after_s": 20})
    body = {
        "destinations": [d.model_dump() for d in robot.known_destinations[1::-1]],
        "mission_type": "delivery",
        "loop_mission": False,
    }
    assert (await client.post("/execute_mission", json=body)).status_code == 200
    while robot.occupied:
        robot.step(0.5)

    (log,) = robot.stop_log
    assert log.outcome == "tapped" and log.wait_left_s == pytest.approx(60 - 20, abs=0.5)
