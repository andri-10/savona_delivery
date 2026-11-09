"""Transactional outbox (D3): events are rows written in the same transaction as the state
change. The worker's dispatcher (`app/workers/dispatcher.py`) delivers them to the handlers
registered in `app/core/events.py`."""

import dataclasses
import uuid
from datetime import date, datetime
from enum import Enum
from typing import Any

from sqlalchemy import BigInteger, ForeignKey, Identity, Index, String, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core.clock import clock
from app.core.db import Base

# Postgres channel the dispatcher listens on; NOTIFY is delivered only when the transaction
# that wrote the outbox rows commits.
OUTBOX_CHANNEL = "outbox_new"

_PENDING = text("dispatched_at IS NULL AND failed_at IS NULL")


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_outbox_events_pending", "id", postgresql_where=_PENDING),
        Index(
            "ix_outbox_events_pending_aggregate", "aggregate_key", "id", postgresql_where=_PENDING
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)  # dispatch order
    type: Mapped[str] = mapped_column(String(64), index=True)
    # Events of one aggregate ("parcel:<id>") are handled strictly in id order.
    aggregate_key: Mapped[str | None] = mapped_column(String(80))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime]
    dispatched_at: Mapped[datetime | None]
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(500))
    failed_at: Mapped[datetime | None]


class HandlerRun(Base):
    """One row per (event, handler) that completed, written in the handler's own transaction.
    A redelivered event (crash before it was marked dispatched) skips handlers already run."""

    __tablename__ = "outbox_handler_runs"

    event_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("outbox_events.id", ondelete="CASCADE"), primary_key=True
    )
    handler: Mapped[str] = mapped_column(String(120), primary_key=True)
    handled_at: Mapped[datetime]


def _jsonable(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return value


def aggregate_key_of(event: Any) -> str | None:
    key = getattr(event, "aggregate_key", None)
    return key() if callable(key) else None


def add(session: AsyncSession, event: Any) -> OutboxEvent:
    """Queue a domain event (a frozen dataclass named in the past tense) in the current
    transaction. It is only ever dispatched if that transaction commits."""
    if not dataclasses.is_dataclass(event) or isinstance(event, type):
        raise TypeError("events are dataclass instances")
    row = OutboxEvent(
        type=type(event).__name__,
        aggregate_key=aggregate_key_of(event),
        payload=_jsonable(dataclasses.asdict(event)),
        created_at=clock.now(),
    )
    session.add(row)
    return row


@event.listens_for(Session, "after_flush")
def _wake_dispatcher(session: Session, _flush_context: Any) -> None:
    # Wakes the worker right after commit instead of at its next poll. Postgres folds
    # identical notifications of one transaction into one.
    if any(isinstance(obj, OutboxEvent) for obj in session.new):
        session.connection().execute(text(f"NOTIFY {OUTBOX_CHANNEL}"))
