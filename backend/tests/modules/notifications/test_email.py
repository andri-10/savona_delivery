"""Optional email (P6B): which notifications are emailed, admin alert emails, never a door code."""

import uuid
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import FixedClock
from app.modules.identity.schemas import Role
from app.modules.notifications import service
from app.modules.notifications.handlers import EMAILED_TYPES, IN_APP_ONLY
from app.modules.notifications.models import Alert
from app.modules.notifications.schemas import AlertCode, NotificationType
from app.workers.dispatcher import Dispatcher
from tests.conftest import RecordingNotifier
from tests.factories import make_robot, make_user
from tests.modules.notifications.helpers import drain, parcel_at_depot


def test_every_notification_type_is_either_emailed_or_in_app_only() -> None:
    assert EMAILED_TYPES.isdisjoint(IN_APP_ONLY)
    assert set(NotificationType) == EMAILED_TYPES | IN_APP_ONLY


async def _admin(
    session: AsyncSession, *, wants_email: bool, verified: bool = True
) -> tuple[str, uuid.UUID]:
    admin = await make_user(session, Role.admin, verified=verified)
    admin.notify_email = wants_email
    email, admin_id = admin.email, admin.id
    await session.commit()
    return email, admin_id


async def test_admins_who_want_email_get_new_alerts_by_email(
    db_session: AsyncSession, dispatcher: Dispatcher, mail: RecordingNotifier
) -> None:
    wants, _ = await _admin(db_session, wants_email=True)
    await _admin(db_session, wants_email=False)
    await _admin(db_session, wants_email=True, verified=False)
    robot = await make_robot(db_session, name="tr3-mail")

    await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot.id)
    await db_session.commit()
    await drain(dispatcher)

    (email,) = mail.sent
    assert email.to == wants
    assert email.subject.startswith("[critical] ")
    assert service.ALERT_TEXT[AlertCode.robot_offline] in email.subject
    assert "Robot: tr3-mail" in email.body
    assert "email notifications are on in your profile" in email.body


async def test_a_repeat_of_an_open_alert_is_not_emailed_but_a_reopened_one_is(
    db_session: AsyncSession, dispatcher: Dispatcher, mail: RecordingNotifier, clock: FixedClock
) -> None:
    _, admin_id = await _admin(db_session, wants_email=True)
    robot = await make_robot(db_session)
    robot_id = robot.id

    await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot_id)
    await db_session.commit()
    await drain(dispatcher)
    clock.advance(timedelta(minutes=1))
    await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot_id)
    await db_session.commit()
    await drain(dispatcher)
    assert len(mail.sent) == 1

    alert_id = await db_session.scalar(select(Alert.id).where(Alert.robot_id == robot_id))
    assert alert_id is not None
    await service.acknowledge_alert(db_session, alert_id, admin_id)
    await db_session.commit()
    clock.advance(timedelta(minutes=1))
    await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot_id)
    await db_session.commit()
    await drain(dispatcher)

    assert len(mail.sent) == 2
    assert "Raised 3 times since" in mail.sent[-1].body


async def test_parcel_alerts_name_the_parcel_and_resolved_ones_are_not_emailed(
    client: AsyncClient, db_session: AsyncSession, dispatcher: Dispatcher, mail: RecordingNotifier
) -> None:
    await _admin(db_session, wants_email=True)
    await parcel_at_depot(client, db_session, "nobody-here@example.org", "MAIL-NONE")
    await drain(dispatcher)

    (email,) = mail.sent
    assert "Parcel: MAIL-NONE" in email.body

    robot = await make_robot(db_session)
    await service.raise_alert(db_session, AlertCode.robot_error, robot_id=robot.id)
    await service.resolve_for_robot(db_session, robot.id, [AlertCode.robot_error])
    await db_session.commit()
    await drain(dispatcher)
    assert len(mail.sent) == 1


async def test_a_slow_mail_server_does_not_hold_up_the_dispatcher(
    db_session: AsyncSession,
    dispatcher: Dispatcher,
    mail: RecordingNotifier,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from app.modules.notifications import handlers

    await _admin(db_session, wants_email=True)
    robot = await make_robot(db_session)

    async def hangs(message: object) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(mail, "send_email", hangs)
    monkeypatch.setattr(handlers, "ALERT_EMAIL_TIMEOUT_S", 0.05)
    await service.raise_alert(db_session, AlertCode.robot_offline, robot_id=robot.id)
    await db_session.commit()

    await asyncio.wait_for(drain(dispatcher), timeout=5)  # done, not retried
