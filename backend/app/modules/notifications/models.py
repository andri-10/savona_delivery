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
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, TimestampMixin, UUIDPrimaryKeyMixin, str_enum
from app.modules.notifications.schemas import AlertCode, AlertState, NotificationType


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


class Alert(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An admin alert. At most one unresolved alert per (code, subject): raising it again only
    bumps `count` and `last_at` (flapping robots, repeated refusals), until an admin resolves
    it. `subject` is "parcel:<id>", "robot:<id>", "event:<id>" or "global"."""

    __tablename__ = "alerts"
    __table_args__ = (
        Index(
            "uq_alerts_one_unresolved",
            "code",
            "subject",
            unique=True,
            postgresql_where=text("state <> 'resolved'"),
        ),
        Index("ix_alerts_state_last_at", "state", "last_at"),
    )

    code: Mapped[AlertCode] = mapped_column(str_enum(AlertCode, "alert_code", 30))
    severity: Mapped[str] = mapped_column(String(10))
    subject: Mapped[str] = mapped_column(String(60))
    robot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("robots.id", ondelete="SET NULL"), index=True
    )
    parcel_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("parcels.id", ondelete="SET NULL"), index=True
    )
    mission_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("missions.id", ondelete="SET NULL")
    )
    event_id: Mapped[int | None] = mapped_column(BigInteger)  # outbox event (handler failures)
    state: Mapped[AlertState] = mapped_column(str_enum(AlertState, "alert_state", 15))
    count: Mapped[int] = mapped_column(default=1)
    first_at: Mapped[datetime]
    last_at: Mapped[datetime]
    acknowledged_at: Mapped[datetime | None]
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    resolved_at: Mapped[datetime | None]
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
