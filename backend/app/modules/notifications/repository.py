import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Row, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.outbox import OutboxEvent
from app.core.pagination import PageParams
from app.modules.notifications.models import Notification, StreamEntry


async def insert_notification(session: AsyncSession, values: dict[str, Any]) -> uuid.UUID | None:
    """Insert unless (user_id, dedupe_key) exists; returns the new id or None."""
    return await session.scalar(
        insert(Notification)
        .values(**values)
        .on_conflict_do_nothing(index_elements=["user_id", "dedupe_key"])
        .returning(Notification.id)
    )


async def get_notification(
    session: AsyncSession, notification_id: uuid.UUID, user_id: uuid.UUID
) -> Notification | None:
    return await session.scalar(
        select(Notification).where(
            Notification.id == notification_id, Notification.user_id == user_id
        )
    )


async def page_for_user(
    session: AsyncSession, user_id: uuid.UUID, params: PageParams, unread_only: bool
) -> tuple[list[Notification], int]:
    query = select(Notification).where(Notification.user_id == user_id)
    if unread_only:
        query = query.where(Notification.read_at.is_(None))
    total = await session.scalar(select(func.count()).select_from(query.subquery()))
    rows = await session.scalars(
        query.order_by(Notification.seq.desc()).offset(params.offset).limit(params.size)
    )
    return list(rows), int(total or 0)


async def mark_read(
    session: AsyncSession, notification_id: uuid.UUID, user_id: uuid.UUID, at: datetime
) -> bool:
    """True if the notification exists for this user (already read ones keep their time)."""
    found = await session.scalar(
        select(Notification.id).where(
            Notification.id == notification_id, Notification.user_id == user_id
        )
    )
    if found is None:
        return False
    await session.execute(
        update(Notification)
        .where(Notification.id == notification_id, Notification.read_at.is_(None))
        .values(read_at=at)
    )
    return True


# ---------- stream entries ----------


async def insert_stream_entry(
    session: AsyncSession, *, event_id: int, admin: bool, user_ids: list[uuid.UUID], at: datetime
) -> int | None:
    return await session.scalar(
        insert(StreamEntry)
        .values(event_id=event_id, admin=admin, user_ids=user_ids, created_at=at)
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(StreamEntry.seq)
    )


async def last_stream_seq(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.coalesce(func.max(StreamEntry.seq), 0))) or 0)


async def stream_entries_after(
    session: AsyncSession,
    after: int,
    *,
    since: datetime,
    limit: int,
    user_id: uuid.UUID | None,
) -> list[Row[tuple[int, str, dict[str, Any]]]]:
    """Entries after `after` for one customer (`user_id`) or for admins (`user_id=None`)."""
    query = (
        select(StreamEntry.seq, OutboxEvent.type, OutboxEvent.payload)
        .join(OutboxEvent, OutboxEvent.id == StreamEntry.event_id)
        .where(StreamEntry.seq > after, StreamEntry.created_at >= since)
        .order_by(StreamEntry.seq)
        .limit(limit)
    )
    if user_id is None:
        query = query.where(StreamEntry.admin.is_(True))
    else:
        query = query.where(StreamEntry.user_ids.contains([user_id]))
    return list((await session.execute(query)).all())
