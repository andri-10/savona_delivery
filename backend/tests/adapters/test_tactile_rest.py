"""Robot gateway against mocked transports (no robot, no cloud, no real addresses)."""

import json
import logging
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.adapters.robots import tactile_rest
from app.adapters.robots.base import (
    Destination,
    MissionInvalid,
    NotSupported,
    RobotRef,
    RobotRejected,
    RobotStatus,
    RobotUnavailable,
)
from app.adapters.robots.tactile_rest import TactileRestGateway
from app.core.config import Settings

CLOUD = "https://tactile-cloud.test"
STOP_A = Destination(x=38.2, y=10.4, yaw=1.57, name="B1_ENTRANCE")
DEPOT = Destination(x=0.0, y=0.0, yaw=0.0, name="DEPOT")
CHARGER = Destination(x=-2.5, y=1.2, yaw=3.14, name="CHARGER_1")
TOKEN = "cloud-token-abcdef123456"

STATUS = {
    "current_mission_destinations": [],
    "x": 1.0,
    "y": 2.0,
    "yaw": 0.5,
    "battery_percentage": 87.5,
    "current_destination_index": 0,
    "wait_remaining_time": 0,
    "loop_mission": False,
    "last_mission_type": "",
    "last_mission_aborted": False,
    "occupied": False,
    "paused": False,
    "localization_received": True,
    "odom_received": True,
    "localization_is_fine": True,
    "navigation_is_fine": True,
    "configuration_is_fine": True,
    "network_is_fine": True,
    "cameras_are_fine": True,
    "cloud_is_fine": True,
    "error_message": "",
}


def robot(
    model: str = "TR3", base_url: str | None = "http://fake-robot-1:18080", token: str | None = None
) -> RobotRef:
    return RobotRef(
        id=uuid.uuid4(),
        name=f"{model.lower()}-1",
        model=model,  # type: ignore[arg-type]
        namespace="ns1",
        base_url=base_url,
        cloud_token=SecretStr(token) if token else None,
        charging_destination=CHARGER,
    )


class Recorder:
    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond or (lambda r: httpx.Response(200, json={"result": "ok"}))

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._respond(request)

    def body(self, i: int = -1) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(self.requests[i].content)
        return result


def gateway(mode: str, rec: Recorder, **settings: Any) -> TactileRestGateway:
    s = Settings(_env_file=None, tactile_cloud_url=CLOUD, **settings)  # type: ignore[call-arg]
    return TactileRestGateway(s, mode=mode, transport=httpx.MockTransport(rec))  # type: ignore[arg-type]


def raising(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def respond(request: httpx.Request) -> httpx.Response:
        raise exc

    return respond


# ---------- execute_mission ----------


@pytest.mark.parametrize("mission_type", ["delivery", "clear", "parking"])
async def test_mission_body_has_the_manual_shape_and_loop_mission_false(mission_type: str) -> None:
    rec = Recorder()
    await gateway("fake", rec).execute_mission(robot(), [STOP_A, DEPOT], mission_type)  # type: ignore[arg-type]

    (request,) = rec.requests
    assert request.method == "POST"
    assert str(request.url) == "http://fake-robot-1:18080/execute_mission"
    assert rec.body() == {
        "destinations": [
            {"x": 38.2, "y": 10.4, "yaw": 1.57, "name": "B1_ENTRANCE"},
            {"x": 0.0, "y": 0.0, "yaw": 0.0, "name": "DEPOT"},
        ],
        "mission_type": mission_type,
        "loop_mission": False,
    }


async def test_cloud_mode_goes_through_the_cloud_proxy_with_a_bearer_token() -> None:
    rec = Recorder()
    await gateway("cloud", rec).execute_mission(robot(token=TOKEN), [STOP_A, DEPOT], "delivery")

    (request,) = rec.requests
    assert str(request.url) == f"{CLOUD}/robot/execute_mission"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"


async def test_cloud_mode_without_a_token_sends_nothing() -> None:
    rec = Recorder()
    with pytest.raises(NotSupported):
        await gateway("cloud", rec).execute_mission(robot(), [STOP_A, DEPOT], "delivery")
    assert rec.requests == []


async def test_lan_mode_talks_to_the_robot_address_without_auth() -> None:
    rec = Recorder()
    await gateway("lan", rec).execute_mission(
        robot(base_url="http://robot-lan.test:18080"), [STOP_A, DEPOT], "delivery"
    )

    (request,) = rec.requests
    assert str(request.url) == "http://robot-lan.test:18080/execute_mission"
    assert "Authorization" not in request.headers


async def test_fake_mode_never_reaches_a_host_that_is_not_a_fake_robot() -> None:
    rec = Recorder()
    gw = gateway("fake", rec)
    real = robot(base_url="http://robot-lan.test:18080")

    with pytest.raises(NotSupported):
        await gw.execute_mission(real, [STOP_A, DEPOT], "delivery")
    with pytest.raises(NotSupported):
        await gw.get_status(real)
    assert rec.requests == []


async def test_access_code_goes_in_the_fake_field_for_a_tr4() -> None:
    rec = Recorder()
    await gateway("fake", rec).execute_mission(robot("TR4"), [STOP_A, DEPOT], "delivery", "482913")

    assert rec.body()["access_code"] == "482913"


async def test_access_code_on_a_tr3_is_refused_before_sending() -> None:
    rec = Recorder()
    with pytest.raises(NotSupported):
        await gateway("fake", rec).execute_mission(robot(), [STOP_A, DEPOT], "delivery", "482913")
    assert rec.requests == []


async def test_real_robots_need_the_b1_access_code_field_configured() -> None:
    rec = Recorder()
    tr4 = robot("TR4", base_url="http://robot-lan.test:18080")

    with pytest.raises(NotSupported) as err:
        await gateway("lan", rec).execute_mission(tr4, [STOP_A, DEPOT], "delivery", "482913")
    assert err.value.blocker == "B1"
    assert rec.requests == []

    await gateway("lan", rec, tactile_access_code_field="door_pin").execute_mission(
        tr4, [STOP_A, DEPOT], "delivery", "482913"
    )
    assert rec.body()["door_pin"] == "482913"


async def test_execute_mission_is_never_retried_after_a_timeout() -> None:
    rec = Recorder(raising(httpx.ReadTimeout("slow")))

    with pytest.raises(RobotUnavailable) as err:
        await gateway("fake", rec).execute_mission(robot(), [STOP_A, DEPOT], "delivery")

    assert len(rec.requests) == 1
    assert err.value.maybe_sent is True  # the robot may be driving: the caller must not resend


async def test_a_refused_connection_means_nothing_was_sent() -> None:
    rec = Recorder(raising(httpx.ConnectError("refused")))

    with pytest.raises(RobotUnavailable) as err:
        await gateway("fake", rec).execute_mission(robot(), [STOP_A, DEPOT], "delivery")

    assert len(rec.requests) == 1
    assert err.value.maybe_sent is False


async def test_4xx_is_a_rejection_and_5xx_an_unknown_outcome() -> None:
    rejected = Recorder(lambda r: httpx.Response(409, json={"detail": "busy"}))
    broken = Recorder(lambda r: httpx.Response(502))

    with pytest.raises(RobotRejected) as err:
        await gateway("fake", rejected).execute_mission(robot(), [STOP_A, DEPOT], "delivery")
    assert err.value.status_code == 409
    with pytest.raises(RobotUnavailable) as unavailable:
        await gateway("fake", broken).execute_mission(robot(), [STOP_A, DEPOT], "delivery")
    assert unavailable.value.maybe_sent is True
    assert len(rejected.requests) == len(broken.requests) == 1


async def test_stop_and_say_are_never_retried() -> None:
    rec = Recorder(raising(httpx.ReadTimeout("slow")))
    gw = gateway("fake", rec)

    with pytest.raises(RobotUnavailable):
        await gw.stop_mission(robot())
    with pytest.raises(RobotUnavailable):
        await gw.say(robot(), "ciao")

    assert [r.url.path for r in rec.requests] == ["/stop_mission", "/say"]
    assert json.loads(rec.requests[1].content) == {"message": "ciao"}


@pytest.mark.parametrize("code", [408, 429, 499])
async def test_ambiguous_4xx_answers_count_as_maybe_sent(code: int) -> None:
    """A proxy may answer these after forwarding the command (cloud mode)."""
    rec = Recorder(lambda r: httpx.Response(code))
    with pytest.raises(RobotUnavailable) as err:
        await gateway("cloud", rec).execute_mission(robot(token=TOKEN), [STOP_A, DEPOT], "delivery")
    assert err.value.maybe_sent is True


async def test_an_empty_mission_is_refused_before_sending() -> None:
    rec = Recorder()
    with pytest.raises(MissionInvalid):
        await gateway("fake", rec).execute_mission(robot(), [], "delivery")
    assert rec.requests == []


def test_only_dispatch_sends_a_robot_to_charge() -> None:
    """Charging is a parking mission sent by fleet/dispatch.py (validated, B3-gated)."""
    app_dir = Path(tactile_rest.__file__).resolve().parents[2]
    callers = sorted(
        str(f.relative_to(app_dir))
        for f in app_dir.rglob("*.py")
        if ".go_charge(" in f.read_text(encoding="utf-8")
    )
    assert callers == ["modules/fleet/dispatch.py"]


async def test_go_charge_is_one_parking_mission_to_the_charger() -> None:
    rec = Recorder()

    await gateway("fake", rec).go_charge(robot())

    (request,) = rec.requests
    assert request.url.path == "/execute_mission"
    assert rec.body() == {
        "destinations": [CHARGER.model_dump()],
        "mission_type": "parking",
        "loop_mission": False,
    }


@pytest.mark.parametrize("mode", ["lan", "cloud"])
async def test_go_charge_on_real_robots_waits_for_b3(mode: str) -> None:
    rec = Recorder()
    ref = robot(base_url="http://10.0.0.5:18080", token=TOKEN)

    with pytest.raises(NotSupported) as err:
        await gateway(mode, rec).go_charge(ref)

    assert err.value.blocker == "B3" and rec.requests == []
    await gateway(mode, rec, tactile_charge_via_parking=True).go_charge(ref)
    assert len(rec.requests) == 1


async def test_go_charge_without_a_charger_or_with_no_answer_is_never_retried() -> None:
    rec = Recorder()
    no_charger = RobotRef(**{**robot().__dict__, "charging_destination": None})
    with pytest.raises(MissionInvalid):
        await gateway("fake", rec).go_charge(no_charger)
    assert rec.requests == []

    slow = Recorder(raising(httpx.ReadTimeout("slow")))
    with pytest.raises(RobotUnavailable) as err:
        await gateway("fake", slow).go_charge(robot())
    assert len(slow.requests) == 1 and err.value.maybe_sent is True


# ---------- status (read-only, retried) ----------


async def test_status_is_parsed_with_extra_fields_kept() -> None:
    rec = Recorder(lambda r: httpx.Response(200, json=STATUS | {"firmware": "3.2.1"}))

    status = await gateway("fake", rec).get_status(robot())

    assert status.battery_percentage == 87.5
    assert status.healthy is True
    assert status.model_extra == {"firmware": "3.2.1"}
    assert rec.requests[0].url.path == "/status"


@pytest.mark.parametrize("value", ["", "   ", None])
def test_an_empty_last_mission_type_means_none(value: str | None) -> None:
    assert (
        RobotStatus.model_validate(STATUS | {"last_mission_type": value}).last_mission_type is None
    )


def test_an_unknown_last_mission_type_is_kept_as_is() -> None:
    status = RobotStatus.model_validate(STATUS | {"last_mission_type": "recharge"})
    assert status.last_mission_type == "recharge"


@pytest.mark.parametrize(
    "flag",
    [
        "localization_received",
        "odom_received",
        "localization_is_fine",
        "navigation_is_fine",
        "configuration_is_fine",
        "network_is_fine",
        "cameras_are_fine",
        "cloud_is_fine",
    ],
)
def test_any_false_health_flag_makes_the_robot_unhealthy(flag: str) -> None:
    assert RobotStatus.model_validate(STATUS | {flag: False}).healthy is False


def test_an_error_message_makes_the_robot_unhealthy() -> None:
    assert RobotStatus.model_validate(STATUS | {"error_message": "Lidar"}).healthy is False


async def test_status_reads_are_retried_twice() -> None:
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ReadTimeout("slow")
        return httpx.Response(200, json=STATUS)

    rec = Recorder(flaky)
    assert (await gateway("fake", rec).get_status(robot())).x == 1.0
    assert len(rec.requests) == 3

    dead = Recorder(lambda r: httpx.Response(503))
    with pytest.raises(RobotUnavailable):
        await gateway("fake", dead).get_status(robot())
    assert len(dead.requests) == 3


async def test_garbage_status_is_unavailable_not_a_crash() -> None:
    rec = Recorder(lambda r: httpx.Response(200, json={"hello": "world"}))
    with pytest.raises(RobotUnavailable):
        await gateway("fake", rec).get_status(robot())


# ---------- destinations (read-only) ----------


@pytest.mark.parametrize("wrapped", [True, False])
async def test_cloud_destination_listing_accepts_directus_and_bare_lists(wrapped: bool) -> None:
    items = [{"x": 1, "y": 2, "yaw": 0, "name": "A", "id": 7}]
    rec = Recorder(lambda r: httpx.Response(200, json={"data": items} if wrapped else items))

    result = await gateway("cloud", rec).list_destinations(robot(token=TOKEN))

    assert result == [Destination(x=1, y=2, yaw=0, name="A")]
    (request,) = rec.requests
    assert request.method == "GET"
    assert request.url.path == "/items/Destination"
    assert request.url.params["access_token"] == TOKEN


# ---------- logs ----------


async def test_logs_never_contain_tokens_addresses_or_access_codes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    rec = Recorder()
    lan_tr4 = robot("TR4", base_url="http://robot-lan.test:18080", token=TOKEN)

    await gateway("lan", rec, tactile_access_code_field="door_pin").execute_mission(
        lan_tr4, [STOP_A, DEPOT], "delivery", "482913"
    )
    status_rec = Recorder(lambda r: httpx.Response(200, json=STATUS))
    await gateway("cloud", status_rec).get_status(lan_tr4)
    failing = Recorder(raising(httpx.ConnectError("refused http://robot-lan.test:18080")))
    with pytest.raises(RobotUnavailable):
        await gateway("lan", failing).stop_mission(lan_tr4)

    text = caplog.text
    assert TOKEN not in text
    assert "robot-lan.test" not in text
    assert "482913" not in text
    assert "B1_ENTRANCE" in text  # the mission summary is logged


def test_the_gateway_has_no_rosbridge_or_publishing_code() -> None:
    source = Path(tactile_rest.__file__).read_text(encoding="utf-8")
    for forbidden in ("roslibpy", "cmd_vel", "goal_pose", "initialpose", "Topic(", "publish("):
        assert forbidden not in source
