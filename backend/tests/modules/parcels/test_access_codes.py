"""TR4 access codes for customers (CU-4, D13) and the robot/stop/ETA in the parcel views."""

import uuid
from dataclasses import dataclass
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.core.outbox import OutboxEvent
from app.modules.fleet import handlers as fleet_handlers
from app.modules.fleet import service as fleet_service
from app.modules.fleet.models import AccessCode, Mission, MissionStop, Robot
from app.modules.fleet.schemas import MissionState, MissionType, Shelf
from app.modules.fleet.service import PlannedStop
from app.modules.identity.models import User
from app.modules.identity.schemas import Role
from app.modules.notifications.models import Notification
from app.modules.parcels.models import Parcel
from app.workers.dispatcher import Dispatcher
from tests.conftest import RecordingNotifier
from tests.factories import headers_for, make_building, make_destination, make_robot, make_user
from tests.modules.fleet.test_dispatch import FakeGateway
from tests.modules.notifications.helpers import drain, open_stream, parcel_at_depot

MINE = "/api/v1/customer/parcels"


@dataclass
class Delivery:
    parcel_id: str
    mission_id: uuid.UUID
    robot_id: uuid.UUID
    owner: User
    headers: dict[str, str]
    gateway: FakeGateway

    @property
    def sent_code(self) -> str | None:
        ((_, _, _, code),) = self.gateway.sent
        return code


async def _planned(
    client: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    locked: bool = True,
) -> Delivery:
    robot = await make_robot(session, "TR4" if locked else "TR3")
    robot_id = robot.id
    destination = await make_destination(session)
    building = await make_building(session, destination=destination)
    owner = await make_user(session, building=building)
    parcel_id, _, _ = await parcel_at_depot(
        client, session, owner, code=f"AC-{uuid.uuid4().hex[:6]}"
    )
    if locked:
        await session.execute(
            update(Parcel).where(Parcel.id == uuid.UUID(parcel_id)).values(requires_locked=True)
        )
    mission = await fleet_service.plan_mission(
        session,
        robot,
        MissionType.delivery,
        [
            PlannedStop(
                destination.id, Shelf.locked if locked else Shelf.top, [uuid.UUID(parcel_id)]
            )
        ],
    )
    mission_id = mission.id
    # The robot is 100 m from the stop (a straight line) for the ETA.
    await session.execute(update(Robot).where(Robot.id == robot_id).values(x=-99.0, y=2.0))
    await session.commit()
    gateway = FakeGateway()
    monkeypatch.setattr(fleet_handlers, "gateway_provider", lambda: gateway)
    return Delivery(
        parcel_id, mission_id, robot_id, owner, await headers_for(client, owner), gateway
    )


@pytest.fixture
async def on_its_way(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> Delivery:
    delivery = await _planned(client, db_session, monkeypatch)
    await drain(dispatcher)  # MissionPlanned → dispatch → MissionDispatched → OUT_FOR_DELIVERY
    return delivery


async def test_the_owner_gets_the_code_the_robot_got_and_it_is_never_cached(
    client: AsyncClient, on_its_way: Delivery
) -> None:
    res = await client.get(f"{MINE}/{on_its_way.parcel_id}/access-code", headers=on_its_way.headers)

    assert res.status_code == 200
    assert res.json() == {
        "parcel_id": on_its_way.parcel_id,
        "code": on_its_way.sent_code,
        "expires_at": None,
    }
    assert res.headers["cache-control"] == "no-store"


async def test_the_detail_shows_robot_stop_shelf_and_eta(
    client: AsyncClient, on_its_way: Delivery, clock: FixedClock
) -> None:
    detail = (await client.get(f"{MINE}/{on_its_way.parcel_id}", headers=on_its_way.headers)).json()

    assert detail["state"] == "OUT_FOR_DELIVERY" and detail["access_code_available"] is True
    robot = detail["robot"]
    assert (robot["id"], robot["model"], robot["stop_seq"], robot["shelf"]) == (
        str(on_its_way.robot_id),
        "TR4",
        1,
        "locked",
    )
    assert (robot["x"], robot["y"]) == (-99.0, 2.0)
    # 100 m x route factor 1.3 / 0.8 m/s = 162.5 s, no stop before this one.
    expected = clock.now() + timedelta(seconds=162)
    assert robot["eta"] == detail["eta"]
    assert abs(_ts(robot["eta"]) - expected.timestamp()) <= 1
    listed = (await client.get(MINE, headers=on_its_way.headers)).json()["items"][0]
    assert listed["eta"] == detail["eta"]


def _ts(value: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(value).timestamp()


async def test_nobody_else_gets_the_code(
    client: AsyncClient, db_session: AsyncSession, on_its_way: Delivery
) -> None:
    other = await headers_for(client, await make_user(db_session))
    admin = await headers_for(client, await make_user(db_session, Role.admin))
    url = f"{MINE}/{on_its_way.parcel_id}/access-code"

    assert (await client.get(url, headers=other)).status_code == 404
    assert (await client.get(url, headers=admin)).status_code == 403
    assert (
        await client.get(f"{MINE}/{uuid.uuid4()}/access-code", headers=other)
    ).status_code == 404


async def test_no_code_before_the_robot_departed(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery = await _planned(client, db_session, monkeypatch)  # PLANNED, not dispatched yet

    res = await client.get(f"{MINE}/{delivery.parcel_id}/access-code", headers=delivery.headers)
    detail = (await client.get(f"{MINE}/{delivery.parcel_id}", headers=delivery.headers)).json()

    assert res.status_code == 404 and res.json()["code"] == "not_found"
    assert detail["state"] == "ASSIGNED" and detail["access_code_available"] is False
    # Assigned: the robot and shelf are known, its position and ETA only once it carries it.
    assert detail["robot"]["shelf"] == "locked"
    assert (detail["robot"]["x"], detail["robot"]["eta"], detail["eta"]) == (None, None, None)


async def test_no_code_for_open_shelf_parcels(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = await _planned(client, db_session, monkeypatch, locked=False)
    await drain(dispatcher)

    res = await client.get(f"{MINE}/{delivery.parcel_id}/access-code", headers=delivery.headers)

    assert delivery.sent_code is None
    assert res.status_code == 404


async def test_the_code_expires_when_the_robot_leaves_the_stop(
    client: AsyncClient, db_session: AsyncSession, on_its_way: Delivery, clock: FixedClock
) -> None:
    url = f"{MINE}/{on_its_way.parcel_id}/access-code"
    # Telemetry saw the robot leave the stop; the endpoint refuses at once, before any handler.
    await db_session.execute(
        update(MissionStop)
        .where(MissionStop.mission_id == on_its_way.mission_id, MissionStop.seq == 1)
        .values(arrived_at=clock.now(), left_at=clock.now())
    )
    await db_session.commit()

    assert (await client.get(url, headers=on_its_way.headers)).status_code == 404


async def test_the_code_is_wiped_when_its_stop_or_mission_ends(
    db_session: AsyncSession, dispatcher: Dispatcher, on_its_way: Delivery
) -> None:
    from app.core import outbox
    from app.modules.fleet.events import RobotLeftStop

    outbox.add(
        db_session,
        RobotLeftStop(
            robot_id=on_its_way.robot_id,
            mission_id=on_its_way.mission_id,
            stop_seq=1,
            outcome="TIMED_OUT",
            parcel_ids=[uuid.UUID(on_its_way.parcel_id)],
        ),
    )
    await db_session.commit()
    await drain(dispatcher)

    db_session.expire_all()
    (row,) = (await db_session.scalars(select(AccessCode))).all()
    assert row.code_encrypted is None and row.expires_at is not None
    assert row.code_hash  # kept for audit


async def test_a_finished_mission_hides_the_code(
    client: AsyncClient, db_session: AsyncSession, on_its_way: Delivery
) -> None:
    await db_session.execute(
        update(Mission)
        .where(Mission.id == on_its_way.mission_id)
        .values(state=MissionState.ABORTED)
    )
    await db_session.commit()

    res = await client.get(f"{MINE}/{on_its_way.parcel_id}/access-code", headers=on_its_way.headers)

    assert res.status_code == 404


async def test_the_code_never_leaves_through_events_streams_inbox_or_email(
    client: AsyncClient,
    db_session: AsyncSession,
    on_its_way: Delivery,
    mail: RecordingNotifier,
) -> None:
    code = on_its_way.sent_code
    assert code is not None
    admin = await make_user(db_session, Role.admin)

    payloads = [str(e.payload) for e in await db_session.scalars(select(OutboxEvent))]
    notes = [
        f"{n.title} {n.body} {n.payload}" for n in await db_session.scalars(select(Notification))
    ]
    streams = [str(e) for e in await open_stream(client, on_its_way.owner, last_event_id=0)]
    streams += [str(e) for e in await open_stream(client, admin, last_event_id=0)]
    admin_view = await client.get(
        f"/api/v1/admin/parcels/{on_its_way.parcel_id}", headers=await headers_for(client, admin)
    )

    for text in [*payloads, *notes, *streams, admin_view.text, *(str(m) for m in mail.sent)]:
        assert code not in text


async def test_admins_see_and_filter_parcels_by_robot(
    client: AsyncClient, db_session: AsyncSession, on_its_way: Delivery
) -> None:
    admin = await headers_for(client, await make_user(db_session, Role.admin))

    mine = await client.get(
        "/api/v1/admin/parcels", headers=admin, params={"robot_id": str(on_its_way.robot_id)}
    )
    other = await client.get(
        "/api/v1/admin/parcels", headers=admin, params={"robot_id": str(uuid.uuid4())}
    )
    detail = (
        await client.get(f"/api/v1/admin/parcels/{on_its_way.parcel_id}", headers=admin)
    ).json()

    (item,) = mine.json()["items"]
    assert (item["id"], item["robot_id"], item["mission_id"]) == (
        on_its_way.parcel_id,
        str(on_its_way.robot_id),
        str(on_its_way.mission_id),
    )
    assert other.json()["total"] == 0
    assert (detail["shelf"], detail["stop_seq"]) == ("locked", 1)


async def test_the_code_is_masked_in_every_log_line_even_after_a_restart(
    client: AsyncClient, on_its_way: Delivery, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P6C: the code exists in clear only around crypto.encrypt/decrypt, which register it for
    log redaction. A bug that logs it (here on purpose) shows `***`."""
    import io
    import logging
    from collections import OrderedDict

    from app.core import logging as app_logging
    from app.core.config import get_settings

    code = on_its_way.sent_code
    assert code is not None and code in app_logging.registered_secrets()  # since encrypt
    monkeypatch.setattr(app_logging, "_registered", OrderedDict())  # a restarted API process
    monkeypatch.setattr(app_logging, "_by_length", ())
    out = io.StringIO()
    handler = logging.StreamHandler(out)
    handler.setFormatter(
        app_logging.RedactingFormatter("%(message)s", get_settings().secret_values())
    )
    root = logging.getLogger()
    root.addHandler(handler)
    old_level = root.level
    root.setLevel(logging.DEBUG)
    try:
        res = await client.get(
            f"{MINE}/{on_its_way.parcel_id}/access-code", headers=on_its_way.headers
        )
        assert res.json()["code"] == code  # decrypted again → registered again
        logging.getLogger("app.test").error("door code is %s", code)
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)

    text = out.getvalue()
    assert code not in text
    assert "door code is ***" in text
