"""Tactile robot REST API (manual §4) for all three modes, one implementation:

| mode  | robot endpoint                         | auth                      |
|-------|----------------------------------------|---------------------------|
| fake  | `<base_url>/<endpoint>` (fake robots)  | none                      |
| lan   | `http://<ip>:18080/<endpoint>`         | none                      |
| cloud | `<TACTILE_CLOUD_URL>/robot/<endpoint>` | `Authorization: Bearer`   |

Safety (docs/context/03-robots.md §6, D12): only `execute_mission`, `stop_mission`, `say` have
side effects; `loop_mission` is always false; nothing is published on rosbridge; only read-only
calls (`status`, destination listing) are retried. Missions (charging included, as `parking`)
are sent only by `fleet/dispatch.py`, after `validate_mission()`. In `fake` mode only hosts
listed in `FAKE_ROBOT_HOSTS` are reachable, so a database or config left with real robot
addresses after a field test cannot make a fake-mode stack drive a real robot.
"""

import logging
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from app.adapters.robots.base import (
    Destination,
    MissionInvalid,
    MissionKind,
    NotSupported,
    RobotRef,
    RobotRejected,
    RobotStatus,
    RobotUnavailable,
)
from app.core.config import Settings

logger = logging.getLogger("app.robots")

Mode = Literal["fake", "lan", "cloud"]
READ_RETRIES = 2  # status and destination listing only
# Answers that mean "refused, not executed". Any other non-2xx counts as "maybe executed".
DEFINITE_REFUSALS = frozenset({400, 401, 403, 404, 405, 409, 415, 422})
FAKE_ACCESS_CODE_FIELD = "access_code"  # what the fake robot accepts (TODO(B1) for real ones)


class TactileRestGateway:
    def __init__(
        self,
        settings: Settings,
        *,
        mode: Mode | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._mode: Mode = mode or settings.robot_mode
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.robot_http_timeout_s, connect=2.0),
            transport=transport,
            follow_redirects=False,
        )

    @property
    def mode(self) -> Mode:
        return self._mode

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---------- side effects (never retried) ----------

    async def execute_mission(
        self,
        robot: RobotRef,
        destinations: list[Destination],
        mission_type: MissionKind,
        access_code: str | None = None,
    ) -> None:
        if not destinations:
            raise MissionInvalid("a mission needs at least one destination")
        body: dict[str, Any] = {
            "destinations": [d.model_dump() for d in destinations],
            "mission_type": mission_type,
            "loop_mission": False,  # never true (manual: repeat forever)
        }
        if access_code is not None:
            body[self._access_code_field(robot)] = access_code
        summary = f"{mission_type}: {' → '.join(d.name for d in destinations)}"
        await self._send(robot, "POST", "execute_mission", json=body, summary=summary)

    async def go_charge(self, robot: RobotRef) -> None:
        """TODO(B3): the API has no charge mission; a `parking` mission to the charging base is
        the hypothesis (the robot docks on its AprilTag). Refused on real robots until
        TACTILE_CHARGE_VIA_PARKING confirms it, before anything is sent."""
        if self._mode != "fake" and not self._settings.tactile_charge_via_parking:
            raise NotSupported("B3", "charging real robots by a parking mission is unconfirmed")
        if robot.charging_destination is None:
            raise MissionInvalid("the robot has no charging destination")
        await self.execute_mission(robot, [robot.charging_destination], "parking")

    async def stop_mission(self, robot: RobotRef) -> None:
        await self._send(robot, "POST", "stop_mission", summary="stop")

    async def say(self, robot: RobotRef, message: str) -> None:
        await self._send(robot, "POST", "say", json={"message": message}, summary="say")

    # ---------- read-only (retried) ----------

    async def get_status(self, robot: RobotRef) -> RobotStatus:
        data = await self._read(robot, self._robot_url(robot, "status"), self._auth(robot))
        try:
            return RobotStatus.model_validate(data)
        except ValueError as exc:
            raise RobotUnavailable("unreadable status", maybe_sent=False) from exc

    async def list_destinations(self, robot: RobotRef) -> list[Destination]:
        """Read-only listing (fake robot, or the Tactile cloud's Directus). Never written."""
        if self._mode == "fake":
            url, params = self._robot_url(robot, "items/Destination"), None
        else:
            if robot.cloud_token is None:
                raise NotSupported("B7", "no cloud token configured for this robot")
            url = f"{self._settings.tactile_cloud_url.rstrip('/')}/items/Destination"
            params = {"access_token": robot.cloud_token.get_secret_value()}
        data = await self._read(robot, url, {}, params=params)
        items = data.get("data", []) if isinstance(data, dict) else data
        try:
            return [Destination.model_validate(i) for i in items]
        except (TypeError, ValueError) as exc:
            raise RobotUnavailable("unreadable destination list", maybe_sent=False) from exc

    # ---------- plumbing ----------

    def _access_code_field(self, robot: RobotRef) -> str:
        if robot.model != "TR4":
            raise NotSupported("B1", "only a TR4 has a locked compartment")
        if self._mode == "fake":
            return FAKE_ACCESS_CODE_FIELD
        field = self._settings.tactile_access_code_field  # TODO(B1): unknown until the manual
        if not field:
            raise NotSupported("B1", "the TR4 access-code field is not configured")
        return field

    def _robot_url(self, robot: RobotRef, endpoint: str) -> str:
        if self._mode == "cloud":
            return f"{self._settings.tactile_cloud_url.rstrip('/')}/robot/{endpoint}"
        if not robot.base_url:
            raise NotSupported("B7", "no address configured for this robot")
        if self._mode == "fake":
            host = urlsplit(robot.base_url).hostname or ""
            if host not in self._settings.fake_robot_host_set:
                # Fail closed: in fake mode never reach anything that is not a fake robot.
                raise NotSupported("B7", "fake mode only reaches FAKE_ROBOT_HOSTS")
        return f"{robot.base_url.rstrip('/')}/{endpoint}"

    def _auth(self, robot: RobotRef) -> dict[str, str]:
        if self._mode != "cloud":
            return {}
        if robot.cloud_token is None:
            raise NotSupported("B7", "no cloud token configured for this robot")
        return {"Authorization": f"Bearer {robot.cloud_token.get_secret_value()}"}

    async def _send(
        self,
        robot: RobotRef,
        method: str,
        endpoint: str,
        *,
        summary: str,
        json: dict[str, Any] | None = None,
    ) -> None:
        url, headers = self._robot_url(robot, endpoint), self._auth(robot)
        try:
            res = await self._client.request(method, url, json=json, headers=headers)
        except (httpx.InvalidURL, httpx.UnsupportedProtocol) as exc:
            raise MissionInvalid("bad robot address") from exc  # nothing left
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            logger.warning("%s %s: not reachable", endpoint, robot.name)
            raise RobotUnavailable("robot not reachable", maybe_sent=False) from exc
        except httpx.HTTPError as exc:
            # Timed out or dropped after the request left: it may have been executed.
            logger.warning("%s %s: no answer (%s)", endpoint, robot.name, type(exc).__name__)
            raise RobotUnavailable("no answer from the robot", maybe_sent=True) from exc
        logger.info("%s %s [%s] → %s", endpoint, robot.name, summary, res.status_code)
        self._check(res)

    async def _read(
        self,
        robot: RobotRef,
        url: str,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
    ) -> Any:
        last: Exception | None = None
        for _ in range(1 + READ_RETRIES):
            try:
                res = await self._client.get(url, headers=headers, params=params)
                self._check(res)
                return res.json()
            except RobotRejected:
                raise
            except (httpx.HTTPError, RobotUnavailable, ValueError) as exc:
                last = exc
        logger.warning("read %s: failed (%s)", robot.name, type(last).__name__)
        raise RobotUnavailable("robot not reachable", maybe_sent=False) from last

    @staticmethod
    def _check(res: httpx.Response) -> None:
        if res.is_success:
            return
        if res.status_code in DEFINITE_REFUSALS:
            raise RobotRejected(res.status_code)
        # 5xx, and 4xx like 408/429/499 from a proxy: the command may have been forwarded.
        raise RobotUnavailable(f"robot error ({res.status_code})", maybe_sent=True)
