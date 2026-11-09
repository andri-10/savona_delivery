import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, UUIDPrimaryKeyMixin, str_enum
from app.modules.notifications.schemas import NotificationType


class Notification(UUIDPrimaryKeyMixin, Base):
    """In-app inbox entry. Created by event handlers; `dedupe_key` makes a redelivered event
    (or two events describing the same fact) create it once."""

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("user_id", "dedupe_key"),
        Index("ix_notifications_user_seq", "user_id", "seq"),
    )

    seq: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)  # newest-first order
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    type: Mapped[NotificationType] = mapped_column(
        str_enum(NotificationType, "notification_type", 30)
    )
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(String(1000))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    dedupe_key: Mapped[str] = mapped_column(String(120))
    read_at: Mapped[datetime | None]
    created_at: Mapped[datetime]


class StreamEntry(Base):
    """An outbox event published to the SSE streams. `seq` is the SSE `id` (Last-Event-ID).

    Only the worker's dispatcher writes this table, one event at a time, so `seq` order is
    commit order and a reader that has seen `seq = n` has seen every entry below n."""

    __tablename__ = "stream_entries"
    __table_args__ = (Index("ix_stream_entries_user_ids", "user_ids", postgresql_using="gin"),)

    seq: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    event_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("outbox_events.id", ondelete="CASCADE"), unique=True
    )
    admin: Mapped[bool]  # visible on the admin stream
    user_ids: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid))  # customer stream audience
    created_at: Mapped[datetime] = mapped_column(index=True)
