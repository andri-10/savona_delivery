"""Delivery notifications (EV-2, CU-3): on its way, robot at the stop, delivered, failed."""

import re
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import outbox
from app.modules.fleet.events import RobotArrivedAtStop, RobotLeftStop
from app.modules.identity.models import User
from app.modules.notifications.models import Notification
from app.workers.dispatcher import Dispatcher
from tests.conftest import RecordingNotifier
from tests.modules.notifications.helpers import drain, notifications_of
from tests.modules.parcels.test_access_codes import Delivery, _planned


async def _wants_email(session: AsyncSession, user: User) -> None:
    from sqlalchemy import inspect

    identity = inspect(user).identity
    assert identity is not None
    await session.execute(update(User).where(User.id == identity[0]).values(notify_email=True))
    await session.commit()


async def _dispatched(
    client: AsyncClient,
    session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
    *,
    locked: bool,
) -> Delivery:
    delivery = await _planned(client, session, monkeypatch, locked=locked)
    await _wants_email(session, delivery.owner)
    await drain(dispatcher)
    return delivery


async def _of_type(session: AsyncSession, user: User, type_: str) -> list[Notification]:
    return [n for n in await notifications_of(session, user) if n.type == type_]


def _no_code(text: str, code: str | None) -> None:
    if code is not None:
        assert re.search(rf"(?<!\d){code}(?!\d)", text) is None


async def test_tr4_on_its_way_points_to_the_code_but_never_contains_it(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
    mail: RecordingNotifier,
) -> None:
    d = await _dispatched(client, db_session, dispatcher, monkeypatch, locked=True)

    (note,) = await _of_type(db_session, d.owner, "parcel_on_its_way")

    assert "door code" in note.body and "locked compartment" in note.body
    assert note.payload == {
        "parcel_id": d.parcel_id,
        "robot_id": str(d.robot_id),
        "mission_id": str(d.mission_id),
        "access_code_url": f"/api/v1/customer/parcels/{d.parcel_id}/access-code",
    }
    (email,) = [m for m in mail.sent if m.subject == note.title]
    for text in (note.title, note.body, str(note.payload), email.subject, email.body):
        _no_code(text, d.sent_code)


async def test_open_shelf_on_its_way_names_the_shelf(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = await _dispatched(client, db_session, dispatcher, monkeypatch, locked=False)

    (note,) = await _of_type(db_session, d.owner, "parcel_on_its_way")

    assert "top shelf" in note.body
    assert note.payload["access_code_url"] is None


async def test_robot_at_stop_then_delivered(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d = await _dispatched(client, db_session, dispatcher, monkeypatch, locked=True)
    parcels = [uuid.UUID(d.parcel_id)]
    arrived = RobotArrivedAtStop(
        robot_id=d.robot_id, mission_id=d.mission_id, stop_seq=1, parcel_ids=parcels
    )
    outbox.add(db_session, arrived)
    outbox.add(db_session, arrived)  # redelivered / duplicated: still one notification
    await db_session.commit()
    await drain(dispatcher)
    outbox.add(
        db_session,
        RobotLeftStop(
            robot_id=d.robot_id,
            mission_id=d.mission_id,
            stop_seq=1,
            outcome="CONFIRMED",
            parcel_ids=parcels,
        ),
    )
    await db_session.commit()
    await drain(dispatcher)

    notes = await notifications_of(db_session, d.owner)

    assert [n.type for n in notes] == [
        "parcel_at_depot",
        "parcel_on_its_way",
        "robot_at_stop",
        "parcel_delivered",
    ]
    at_stop = notes[2]
    assert "keypad" in at_stop.body
    assert at_stop.payload["access_code_url"].endswith("/access-code")
    for n in notes:
        _no_code(f"{n.title} {n.body} {n.payload}", d.sent_code)


async def test_a_timed_out_stop_fails_the_parcel_and_says_so(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.fleet.events import MissionFinished

    d = await _dispatched(client, db_session, dispatcher, monkeypatch, locked=False)
    parcels = [uuid.UUID(d.parcel_id)]
    outbox.add(
        db_session,
        RobotLeftStop(
            robot_id=d.robot_id,
            mission_id=d.mission_id,
            stop_seq=1,
            outcome="TIMED_OUT",
            parcel_ids=parcels,
        ),
    )
    outbox.add(
        db_session,
        MissionFinished(robot_id=d.robot_id, mission_id=d.mission_id, parcel_ids=parcels),
    )
    await db_session.commit()
    await drain(dispatcher)

    types = [n.type for n in await notifications_of(db_session, d.owner)]

    assert types == ["parcel_at_depot", "parcel_on_its_way", "parcel_failed"]


async def test_no_robot_at_stop_notice_once_the_parcel_is_no_longer_on_board(
    client: AsyncClient,
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    delivery = await _planned(client, db_session, monkeypatch, locked=False)  # ASSIGNED only
    outbox.add(
        db_session,
        RobotArrivedAtStop(
            robot_id=delivery.robot_id,
            mission_id=delivery.mission_id,
            stop_seq=1,
            parcel_ids=[uuid.UUID(delivery.parcel_id)],
        ),
    )
    await db_session.commit()
    from app.modules.fleet import handlers as fleet_handlers

    # Only the notification handler matters here: keep the mission from being dispatched.
    monkeypatch.setattr(fleet_handlers.dispatch, "dispatch_mission", _never)
    await drain(dispatcher)

    types = [n.type for n in await notifications_of(db_session, delivery.owner)]
    assert "robot_at_stop" not in types


async def _never(*args: object, **kwargs: object) -> None:
    return None
