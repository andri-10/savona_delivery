"""In-app inbox (EV-2, CU-3) and admin alerts. Notifications are created by the event handlers
in `handlers.py`; each one emits `NotificationCreated` (stream + optional email)."""

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import outbox
from app.core.clock import clock
from app.core.errors import AppError
from app.core.pagination import Page, PageParams
from app.modules.notifications import repository as repo
from app.modules.notifications.events import AdminAlertRaised, AlertUpdated, NotificationCreated
from app.modules.notifications.models import Alert, Notification
from app.modules.notifications.schemas import (
    AlertCode,
    AlertOut,
    AlertState,
    NotificationOut,
    NotificationPayload,
    NotificationType,
)


def to_out(n: Notification) -> NotificationOut:
    return NotificationOut(
        id=n.id,
        type=n.type,
        title=n.title,
        body=n.body,
        payload=NotificationPayload.model_validate(n.payload),
        read_at=n.read_at,
        created_at=n.created_at,
    )


async def create(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    type_: NotificationType,
    title: str,
    body: str,
    dedupe_key: str,
    payload: NotificationPayload | None = None,
) -> uuid.UUID | None:
    """Create once per (user, dedupe_key); returns None if it already existed."""
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "user_id": user_id,
        "type": type_,
        "title": title,
        "body": body,
        "payload": (payload or NotificationPayload()).model_dump(mode="json"),
        "dedupe_key": dedupe_key,
        "created_at": clock.now(),
    }
    notification_id = await repo.insert_notification(session, values)
    if notification_id is not None:
        outbox.add(session, NotificationCreated(notification_id=notification_id, user_id=user_id))
    return notification_id


async def get_for_user(
    session: AsyncSession, user_id: uuid.UUID, notification_id: uuid.UUID
) -> NotificationOut | None:
    n = await repo.get_notification(session, notification_id, user_id)
    return to_out(n) if n else None


async def list_for_user(
    session: AsyncSession, user_id: uuid.UUID, params: PageParams, unread_only: bool
) -> Page[NotificationOut]:
    rows, total = await repo.page_for_user(session, user_id, params, unread_only)
    return Page(items=[to_out(n) for n in rows], total=total, page=params.page, size=params.size)


async def mark_read(session: AsyncSession, user_id: uuid.UUID, notification_id: uuid.UUID) -> None:
    if not await repo.mark_read(session, notification_id, user_id, clock.now()):
        # Someone else's notification gets the same answer: no existence leak.
        raise AppError("not_found", "Notification not found", 404)


ALERT_SEVERITY = {
    AlertCode.robot_offline: "critical",
    AlertCode.robot_error: "critical",
    AlertCode.battery_low: "warning",
    AlertCode.dispatch_failed: "critical",
    AlertCode.plan_rejected: "warning",
    AlertCode.unmatched_recipient: "warning",
    AlertCode.retry_limit_reached: "warning",
    AlertCode.event_handler_failed: "critical",
    AlertCode.mission_aborted: "warning",
    AlertCode.planner_failed: "critical",
    AlertCode.mission_stuck: "critical",
}

ALERT_TEXT = {
    AlertCode.robot_offline: "A robot stopped sending telemetry.",
    AlertCode.robot_error: "A robot reports an error.",
    AlertCode.battery_low: "A robot's battery is low.",
    AlertCode.dispatch_failed: "A mission could not be sent to a robot.",
    AlertCode.plan_rejected: "A delivery plan was rejected by validation.",
    AlertCode.unmatched_recipient: "A parcel was entered for an email without a verified "
    "customer; it will not be delivered until that customer signs up and verifies.",
    AlertCode.retry_limit_reached: "A parcel reached the delivery retry limit. It stays at the "
    "depot on hold: release it for another attempt or close it.",
    AlertCode.event_handler_failed: "A background step failed repeatedly and was given up; "
    "see the worker log.",
    AlertCode.planner_failed: "The planner failed or timed out; nothing was planned. The next "
    "trigger tries again.",
    AlertCode.mission_aborted: "A mission was stopped or given up. Parcels on board stay FAILED "
    "until the robot is back at its depot; check where the robot and its load are.",
    AlertCode.mission_stuck: "A mission has made no progress for a long time. Check the robot; "
    "stop it, or resolve the mission if the robot does not answer.",
}


def _subject(parcel_id: uuid.UUID | None, robot_id: uuid.UUID | None, event_id: int | None) -> str:
    if parcel_id is not None:
        return f"parcel:{parcel_id}"
    if robot_id is not None:
        return f"robot:{robot_id}"
    if event_id is not None:
        return f"event:{event_id}"
    return "global"


async def raise_alert(
    session: AsyncSession,
    code: AlertCode,
    *,
    parcel_id: uuid.UUID | None = None,
    robot_id: uuid.UUID | None = None,
    mission_id: uuid.UUID | None = None,
    event_id: int | None = None,
) -> bool:
    """Store the alert, or count a repeat on the unresolved one for the same code and subject
    (parcel, else robot, else event). A repeat of an open alert about the same mission only
    counts (no stream message: flapping robots); a repeat of an *acknowledged* alert, or one
    about another mission, reopens it and is pushed again, so news is never swallowed by an
    older alert. Returns whether the admins were told (stream)."""
    now = clock.now()
    subject = _subject(parcel_id, robot_id, event_id)
    for _ in range(3):  # a concurrent first raise: count on its row instead
        alert = await repo.lock_unresolved_alert(session, code, subject)
        if alert is not None:
            news = alert.state is AlertState.acknowledged or (
                mission_id is not None and mission_id != alert.mission_id
            )
            alert.count += 1
            alert.last_at = now
            alert.mission_id = mission_id or alert.mission_id
            if alert.state is AlertState.acknowledged:
                alert.state = AlertState.open
                alert.acknowledged_at, alert.acknowledged_by = None, None
            if news:
                _announce(session, alert.id, code, now, parcel_id, robot_id, mission_id, event_id)
            return news
        alert_id = await repo.insert_alert(
            session,
            code=code,
            severity=ALERT_SEVERITY[code],
            subject=subject,
            robot_id=robot_id,
            parcel_id=parcel_id,
            mission_id=mission_id,
            event_id=event_id,
            at=now,
        )
        if alert_id is not None:
            _announce(session, alert_id, code, now, parcel_id, robot_id, mission_id, event_id)
            return True
    raise RuntimeError("alert upsert did not settle")


def _announce(
    session: AsyncSession,
    alert_id: uuid.UUID,
    code: AlertCode,
    at: datetime,
    parcel_id: uuid.UUID | None,
    robot_id: uuid.UUID | None,
    mission_id: uuid.UUID | None,
    event_id: int | None,
) -> None:
    outbox.add(
        session,
        AdminAlertRaised(
            code=code.value,
            severity=ALERT_SEVERITY[code],
            at=at,
            parcel_id=parcel_id,
            robot_id=robot_id,
            event_id=event_id,
            alert_id=alert_id,
            mission_id=mission_id,
        ),
    )


def alert_out(a: Alert) -> AlertOut:
    return AlertOut(
        id=a.id,
        severity=a.severity,  # one of ALERT_SEVERITY's values
        code=a.code,
        message=ALERT_TEXT[a.code],
        robot_id=a.robot_id,
        parcel_id=a.parcel_id,
        mission_id=a.mission_id,
        state=a.state,
        count=a.count,
        at=a.first_at,
        last_at=a.last_at,
        acknowledged_at=a.acknowledged_at,
        resolved_at=a.resolved_at,
        resolved_by=None
        if a.state is not AlertState.resolved
        else ("admin" if a.resolved_by is not None else "system"),
    )


async def get_alert(session: AsyncSession, alert_id: uuid.UUID) -> AlertOut | None:
    a = await repo.get_alert(session, alert_id)
    return alert_out(a) if a else None


async def list_alerts(
    session: AsyncSession,
    params: PageParams,
    *,
    states: Sequence[AlertState],
    code: AlertCode | None = None,
    robot_id: uuid.UUID | None = None,
    parcel_id: uuid.UUID | None = None,
) -> Page[AlertOut]:
    rows, total = await repo.page_alerts(
        session, params, states=states, code=code, robot_id=robot_id, parcel_id=parcel_id
    )
    return Page(items=[alert_out(a) for a in rows], total=total, page=params.page, size=params.size)


def _alert_not_found() -> AppError:
    return AppError("not_found", "Alert not found", 404)


async def acknowledge_alert(
    session: AsyncSession, alert_id: uuid.UUID, admin_id: uuid.UUID
) -> AlertOut:
    """Seen by an admin; repeats are still counted on it until it is resolved. Idempotent."""
    a = await repo.lock_alert(session, alert_id)
    if a is None:
        raise _alert_not_found()
    if a.state is AlertState.resolved:
        raise AppError("alert_resolved", "The alert is already resolved", 409)
    if a.state is AlertState.open:
        a.state = AlertState.acknowledged
        a.acknowledged_at, a.acknowledged_by = clock.now(), admin_id
        outbox.add(session, AlertUpdated(alert_id=a.id))
    return alert_out(a)


async def resolve_alert(
    session: AsyncSession, alert_id: uuid.UUID, admin_id: uuid.UUID
) -> AlertOut:
    """Done: the next occurrence opens a new alert. Idempotent. Changes no robot, mission or
    parcel (the admin actions on those do that)."""
    a = await repo.lock_alert(session, alert_id)
    if a is None:
        raise _alert_not_found()
    if a.state is not AlertState.resolved:
        now = clock.now()
        if a.acknowledged_at is None:
            a.acknowledged_at, a.acknowledged_by = now, admin_id
        a.state = AlertState.resolved
        a.resolved_at, a.resolved_by = now, admin_id
        outbox.add(session, AlertUpdated(alert_id=a.id))
    return alert_out(a)


async def resolve_for_parcel(
    session: AsyncSession, parcel_id: uuid.UUID, codes: Sequence[AlertCode] | None = None
) -> int:
    """The parcel's situation was dealt with (released, closed): its unresolved alerts (of
    `codes`, default all) are resolved by the system."""
    return await _resolve(
        session, await repo.unresolved_alerts(session, codes, parcel_id=parcel_id)
    )


async def resolve_for_robot(
    session: AsyncSession, robot_id: uuid.UUID, codes: Sequence[AlertCode]
) -> int:
    """E.g. an admin resolved the robot's stuck mission: its `mission_stuck` alert is done."""
    return await _resolve(session, await repo.unresolved_alerts(session, codes, robot_id=robot_id))


async def _resolve(session: AsyncSession, alerts: Sequence[Alert]) -> int:
    for a in alerts:
        a.state = AlertState.resolved
        a.resolved_at = clock.now()
        outbox.add(session, AlertUpdated(alert_id=a.id))
    return len(alerts)
