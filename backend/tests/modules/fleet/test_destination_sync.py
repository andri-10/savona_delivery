"""Destination sync from the Tactile cloud: read-only upstream (respx; never a real cloud)."""

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.robots.factory import get_robot_gateway
from app.adapters.robots.tactile_rest import TactileRestGateway
from app.core.config import get_settings
from app.modules.fleet import destination_sync
from app.modules.fleet import service as fleet_service
from app.modules.fleet.models import RobotDestination
from app.modules.identity.schemas import Role
from tests.factories import headers_for, make_building, make_destination, make_robot, make_user

SYNC = "/api/v1/admin/destinations/sync"
DESTINATIONS = "/api/v1/admin/destinations"
CLOUD_HOST = "tactile-cloud.invalid"  # tests/conftest.py: never the real cloud
TOKENS = {"tr3-1": "tok-one-secret", "tr3-2": "tok-two-secret"}


def item(name: str, x: float = 1.0, y: float = 2.0, yaw: float = 0.0, **extra: Any) -> Any:
    return {"id": abs(hash(name)) % 1000, "name": name, "x": x, "y": y, "yaw": yaw, **extra}


class Cloud:
    """The Tactile cloud's Directus: one listing per token. Every request is recorded."""

    def __init__(self, router: respx.MockRouter) -> None:
        self.listings: dict[str, Any] = {}
        self.calls: list[httpx.Request] = []
        router.route(host=CLOUD_HOST).mock(side_effect=self._answer)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.method != "GET" or request.url.path != "/items/Destination":
            return httpx.Response(500)  # the test fails on the method check anyway
        token = request.url.params.get("access_token", "")
        listing = self.listings.get(token)
        if isinstance(listing, Exception):
            raise listing
        if listing is None:
            return httpx.Response(401)
        return httpx.Response(200, json=listing)

    def set(self, robot: str, items: list[Any], *, bare: bool = False) -> None:
        self.listings[TOKENS[robot]] = items if bare else {"data": items}


@pytest.fixture
def cloud(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Iterator[Cloud]:
    settings = get_settings().model_copy(update={"robot_mode": "cloud"})
    monkeypatch.setattr(destination_sync, "get_settings", lambda: settings)
    monkeypatch.setattr(
        fleet_service,
        "cloud_token_for",
        lambda name: SecretStr(TOKENS[name]) if name in TOKENS else None,
    )
    with respx.mock(assert_all_called=False) as router:
        gateway = TactileRestGateway(settings, mode="cloud")
        app.dependency_overrides[get_robot_gateway] = lambda: gateway
        c = Cloud(router)
        yield c
        assert all(r.method == "GET" for r in c.calls), "the cloud is read-only"
        assert {r.url.path for r in c.calls} <= {"/items/Destination"}


@pytest.fixture
async def admin(client: AsyncClient, db_session: AsyncSession) -> dict[str, str]:
    return await headers_for(client, await make_user(db_session, Role.admin))


async def destination(session: AsyncSession, name: str) -> RobotDestination | None:
    session.expire_all()
    return await session.scalar(select(RobotDestination).where(RobotDestination.name == name))


async def test_new_moved_and_unchanged_destinations(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], cloud: Cloud
) -> None:
    await make_robot(db_session, name="tr3-1")
    await make_destination(db_session, "STAYS")  # x=1, y=2, yaw=0
    await make_destination(db_session, "MOVES")
    cloud.set("tr3-1", [item("STAYS"), item("MOVES", x=5.5), item("NEW_ONE", 3, 4, 1.57)])

    res = await client.post(SYNC, headers=admin)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "succeeded"
    assert (body["created"], body["updated"], body["unchanged"]) == (1, 1, 1)
    assert (body["sources_ok"], body["sources_failed"], body["error"]) == (1, 0, None)
    new = await destination(db_session, "NEW_ONE")
    assert new is not None and (new.x, new.y, new.yaw, new.kind.value) == (3, 4, 1.57, "delivery")
    assert new.synced_at is not None
    moved = await destination(db_session, "MOVES")
    assert moved is not None and moved.x == 5.5
    assert (await client.get(SYNC, headers=admin)).json()["id"] == body["id"]
    assert "tok-one-secret" not in res.text


async def test_a_destination_gone_from_the_cloud_is_kept_stale_while_used_else_deleted(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], cloud: Cloud
) -> None:
    robot = await make_robot(db_session, name="tr3-1")  # its depot and charger are in use
    mapped = await make_destination(db_session, "MAPPED")
    await make_building(db_session, destination=mapped)
    await make_destination(db_session, "UNUSED")
    cloud.set("tr3-1", [], bare=True)  # a bare list is accepted too

    body = (await client.post(SYNC, headers=admin)).json()

    assert (body["stale"], body["deleted"]) == (3, 1)
    assert await destination(db_session, "UNUSED") is None
    mapped_row = await destination(db_session, "MAPPED")
    assert mapped_row is not None and mapped_row.stale is True
    listed = (await client.get(DESTINATIONS, headers=admin, params={"size": 100})).json()
    assert {d["name"]: d["stale"] for d in listed["items"]}["MAPPED"] is True
    await db_session.refresh(robot)
    assert robot.return_destination_id is not None  # never cut from under a robot

    # It comes back upstream: no longer stale.
    cloud.set("tr3-1", [item("MAPPED")])
    body = (await client.post(SYNC, headers=admin)).json()
    assert body["updated"] == 1
    mapped_row = await destination(db_session, "MAPPED")
    assert mapped_row is not None and mapped_row.stale is False


async def test_a_destination_used_by_a_past_mission_is_never_deleted(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], cloud: Cloud
) -> None:
    from tests.modules.fleet.test_dispatch import delivery_mission

    await make_robot(db_session, name="tr3-1")
    _, _, stop_name = await delivery_mission(client, db_session)
    cloud.set("tr3-1", [])

    await client.post(SYNC, headers=admin)

    row = await destination(db_session, stop_name)
    assert row is not None and row.stale is True


async def test_a_partial_listing_marks_and_deletes_nothing(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], cloud: Cloud
) -> None:
    await make_robot(db_session, name="tr3-1")
    await make_robot(db_session, name="tr3-2")
    await make_destination(db_session, "ONLY_HERE")
    cloud.set("tr3-1", [item("NEW_ONE")])
    cloud.listings[TOKENS["tr3-2"]] = httpx.ConnectError("down")

    body = (await client.post(SYNC, headers=admin)).json()

    assert body["status"] == "partial"
    assert (body["sources_ok"], body["sources_failed"]) == (1, 1)
    assert (body["created"], body["stale"], body["deleted"]) == (1, 0, 0)
    row = await destination(db_session, "ONLY_HERE")
    assert row is not None and row.stale is False


async def test_two_robots_disagreeing_on_a_pose_leave_it_alone(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], cloud: Cloud
) -> None:
    await make_robot(db_session, name="tr3-1")
    await make_robot(db_session, name="tr3-2")
    await make_destination(db_session, "DISPUTED")
    cloud.set("tr3-1", [item("DISPUTED", x=9.0), item("AGREED"), item("")])
    cloud.set("tr3-2", [item("DISPUTED", x=1.0), item("AGREED"), item("N" * 101)])

    body = (await client.post(SYNC, headers=admin)).json()

    assert body["conflicts"] == ["DISPUTED"]
    # the robots' own depots and chargers are not listed: kept (in use), stale
    assert (body["created"], body["invalid"], body["stale"], body["deleted"]) == (1, 2, 4, 0)
    row = await destination(db_session, "DISPUTED")
    assert row is not None and (row.x, row.stale) == (1.0, False)


async def test_an_unreadable_cloud_is_a_502_and_is_recorded(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], cloud: Cloud
) -> None:
    await make_robot(db_session, name="tr3-1")
    await make_destination(db_session, "KEPT")
    cloud.listings[TOKENS["tr3-1"]] = {"data": [{"name": "no pose"}]}

    res = await client.post(SYNC, headers=admin)

    assert res.status_code == 502 and res.json()["code"] == "cloud_unavailable"
    last = (await client.get(SYNC, headers=admin)).json()
    assert (last["status"], last["sources_failed"]) == ("failed", 1)
    assert await destination(db_session, "KEPT") is not None


async def test_without_a_cloud_token_nothing_is_called(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], cloud: Cloud
) -> None:
    await make_robot(db_session, name="no-token-robot")

    res = await client.post(SYNC, headers=admin)

    assert res.status_code == 409 and res.json()["code"] == "no_cloud_source"
    assert cloud.calls == []


async def test_before_any_sync_the_result_is_404(
    client: AsyncClient, admin: dict[str, str]
) -> None:
    res = await client.get(SYNC, headers=admin)
    assert res.status_code == 404 and res.json()["code"] == "no_sync_yet"


@pytest.mark.parametrize("role", [Role.customer, Role.courier])
async def test_only_admins_sync(
    client: AsyncClient, db_session: AsyncSession, role: Role, cloud: Cloud
) -> None:
    headers = await headers_for(client, await make_user(db_session, role))
    assert (await client.post(SYNC, headers=headers)).status_code == 403
    assert (await client.get(SYNC, headers=headers)).status_code == 403
    assert (await client.post(SYNC)).status_code == 401
    assert cloud.calls == []


async def test_a_building_cannot_be_mapped_to_a_stale_destination(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str]
) -> None:
    gone = await make_destination(db_session, "GONE")
    gone.stale = True
    await db_session.commit()
    building = await make_building(db_session)

    res = await client.patch(
        f"/api/v1/admin/buildings/{building.id}",
        headers=admin,
        json={"destination_id": str(gone.id)},
    )

    assert res.status_code == 422 and res.json()["code"] == "destination_stale"


async def test_fake_mode_reads_the_fake_robots_listing(
    client: AsyncClient, db_session: AsyncSession, admin: dict[str, str], app: FastAPI
) -> None:
    await make_robot(db_session, name="tr3-1", base_url="http://fake-robot-1:18080")
    with respx.mock() as router:
        route = router.get("http://fake-robot-1:18080/items/Destination").respond(
            json={"data": [item("FROM_FAKE")]}
        )
        gateway = TactileRestGateway(get_settings(), mode="fake")
        app.dependency_overrides[get_robot_gateway] = lambda: gateway
        res = await client.post(SYNC, headers=admin)

    assert res.status_code == 200 and res.json()["created"] == 1
    assert route.call_count == 1
