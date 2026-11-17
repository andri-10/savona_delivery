"""In-app inbox (EV-2, CU-3) and admin alerts. Notifications are created by the event handlers
in `handlers.py`; each one emits `NotificationCreated` (stream + optional email)."""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import outbox
from app.core.clock import clock
from app.core.errors import AppError
from app.core.pagination import Page, PageParams
from app.modules.notifications import repository as repo
from app.modules.notifications.events import AdminAlertRaised, NotificationCreated
from app.modules.notifications.models import Notification
from app.modules.notifications.schemas import (
    AlertCode,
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
}


def raise_alert(
    session: AsyncSession,
    code: AlertCode,
    *,
    parcel_id: uuid.UUID | None = None,
    robot_id: uuid.UUID | None = None,
    event_id: int | None = None,
) -> None:
    outbox.add(
        session,
        AdminAlertRaised(
            code=code.value,
            severity=ALERT_SEVERITY[code],
            at=clock.now(),
            parcel_id=parcel_id,
            robot_id=robot_id,
            event_id=event_id,
        ),
    )
